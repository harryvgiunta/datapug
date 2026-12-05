"""Offline Textual key-to-render benchmark for generated native and dbt documents."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import perf_counter_ns

from datapug.engine import DataSource
from datapug.tui.app import DataPugApp
from datapug.tui.dbt_authoring import DbtProblems
from datapug.tui.session import HistoryEntry, Session


@asynccontextmanager
async def occupied(session):
    """Hold the real source lock on another thread, with a bounded deadlock guard."""
    stop = Event()
    loop = asyncio.get_running_loop()
    ready = loop.create_future()

    def hold():
        with session.source._lock:
            loop.call_soon_threadsafe(ready.set_result, None)
            if not stop.wait(10):
                raise TimeoutError('typing stalled while the source lock was held')

    task = asyncio.create_task(asyncio.to_thread(hold))
    try:
        await ready
        session.busy = 'Query running'
        yield
    finally:
        session.busy = ''
        stop.set()
        await task


@dataclass
class Samples:
    popup: list[float] = field(default_factory=list)
    diagnostic: list[float] = field(default_factory=list)
    wrong_top: int = 0
    false_red: int = 0
    missed_popup: int = 0
    missed_diagnostic: int = 0


async def timed_key(app, pilot, key, document, top='', bad_ref=''):
    """Observe only the rendered response to this exact document revision."""
    editor, palette, problems = app.editor, app.palette, app.query_one(DbtProblems)
    show_popup, show_problems = palette._show, problems.show
    loop = asyncio.get_running_loop()
    correct, checked = loop.create_future(), loop.create_future()
    first_top = None

    def shown_popup(view):
        show_popup(view)

        def rendered():
            nonlocal first_top
            if (editor.text != document or palette.view is not view or not palette.suggestions_visible
                    or not view.entries or not top):
                return
            entry = view.entries[0]
            matches = top in {entry.label, entry.table}
            if first_top is None:
                first_top = matches
            if matches and not correct.done():
                correct.set_result((perf_counter_ns() - start) / 1e6)

        app.call_after_refresh(rendered)

    def shown_problems(site, feedback):
        show_problems(site, feedback)
        if site.text != document:
            return

        def rendered():
            if checked.done() or editor.text != document or not app.dbt_authoring.current:
                return
            errors = sum(kind == 'error' for marks in editor._dbt_marks.values() for _, _, kind in marks)
            # The bad ref is the only expected diagnostic. Its visible mark
            # must cover the typed character, not just exist in Problems.
            found = False
            if bad_ref:
                offset = document.index(bad_ref) + len(bad_ref) - 1
                row, col = editor.document.get_location_from_index(offset)
                marked = any(left <= col < right for left, right, _ in editor._dbt_marks.get(row, ()))
                found = marked and any(d.start <= offset < d.end and d.source == 'dbt' for d in problems.diagnostics)
            checked.set_result(((perf_counter_ns() - start) / 1e6 if found else None, errors))

        app.call_after_refresh(rendered)

    palette._show, problems.show = shown_popup, shown_problems
    try:
        start = perf_counter_ns()
        await pilot.press(key)
        if editor.text != document:
            raise RuntimeError('benchmark key did not edit the expected document')
        diagnostic, errors = await asyncio.wait_for(checked, 5)
        if top and not correct.done():
            await asyncio.wait({correct}, timeout=0.5)
        return (correct.result() if correct.done() else None, diagnostic, first_top is False, errors)
    finally:
        palette._show, problems.show = show_popup, show_problems


async def measure_authoring(schema, samples, model_lines, history_size, percentiles):
    source = DataSource('bench', 'Synthetic PostgreSQL', '', 'disconnected', 'postgres',
                        datasets={t.name: {'rows': None, 'columns': t.columns} for t in schema.tables},
                        default_schema=schema.default_schema, routines=schema.routines)
    with TemporaryDirectory() as data:
        root = Path(data) / 'project'
        models = root / 'models'
        models.mkdir(parents=True)
        (root / 'dbt_project.yml').write_text('name: bench\nversion: 1.0.0\n', encoding='utf-8')
        for name in ('orders', *(f'neighbor_{i}' for i in range(24))):
            (models / f'{name}.sql').write_text('select 1 as id\n', encoding='utf-8')
        long_head = 'select\n' + ',\n'.join(f'  {i} as metric_{i}' for i in range(model_lines))
        dbt_lead = long_head + "\nfrom {{ ref('order"
        tail = "') }} as o"
        (models / 'report.sql').write_text(dbt_lead + 's' + tail + '\n', encoding='utf-8')
        session = Session({source.id: source}, data_dir=Path(data) / 'workspace')
        session.history.extend(HistoryEntry('', source.id, 'postgres', 0, 0,
                                            f'SELECT amount FROM sales.orders WHERE id = {i}', session.source_key())
                               for i in range(history_size))
        print(f'Offline key-to-next-refresh (ms); {model_lines} model projections, {history_size} history rows; '
              f'{samples} keys per metric/mode. Busy = source lock held by another thread.')
        print('Cold = fresh catalog immediately before each key; warm = same catalog. '
              'Popup latency requires the expected top entry. Diagnostic latency requires the intended marked span.')
        print('Scenario             Snapshot   Popup p50/p95       Diagnostic p50/p95   WrongTop FalseRed MissPopup MissDiag')
        app = DataPugApp(session)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            for linked in (False, True):
                if linked:
                    if not app.set_dbt_enabled(True) or not app.set_dbt_project_dir(str(root)):
                        raise RuntimeError('could not link generated dbt project')
                    app.open_dbt_file(str(root), 'models/report.sql')
                    if not app._dbt_file or app._dbt_file['path'] != 'models/report.sql':
                        raise RuntimeError('generated model did not open')
                for cold in (False, True):
                    result = Samples()
                    for _ in range(samples):
                        lead = dbt_lead if linked else 'SELECT * FROM sales.order_ite'
                        suffix, key = (tail, 's') if linked else ('s', 'm')
                        before, valid = lead + suffix, lead + key + suffix
                        app.editor.load_text(before)
                        app.editor.move_cursor(app.editor.document.get_location_from_index(len(lead)))
                        app.focus_raw_editor()
                        await pilot.pause()
                        async with asyncio.timeout(5):
                            while not app.dbt_authoring.current:
                                await asyncio.sleep(.01)
                        if cold:
                            session.refresh_schema()
                        async with occupied(session):
                            elapsed, _, wrong, errors = await timed_key(app, pilot, key, valid,
                                                                        'orders' if linked else 'sales.order_items')
                            if elapsed is None:
                                result.missed_popup += 1
                            else:
                                result.popup.append(elapsed)
                            result.wrong_top += wrong
                            result.false_red += errors
                            if linked:
                                if cold:
                                    session.refresh_schema()
                                invalid = lead + key + 'x' + suffix
                                _, elapsed, _, _ = await timed_key(app, pilot, 'x', invalid, bad_ref='ordersx')
                                if elapsed is None:
                                    result.missed_diagnostic += 1
                                else:
                                    result.diagnostic.append(elapsed)
                    name = 'linked dbt, busy' if linked else 'SQL/history, busy'
                    stats = lambda times: percentiles(times) if times else '       -         -'
                    print(f'{name:21}{"cold" if cold else "warm":8}  {stats(result.popup)}  '
                          f'{stats(result.diagnostic)} {result.wrong_top:9} {result.false_red:8} '
                          f'{result.missed_popup:9} {result.missed_diagnostic:8}', flush=True)
