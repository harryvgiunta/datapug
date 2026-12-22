"""Real terminal interactions with the Runs sidebar, without invoking a dbt process."""
from __future__ import annotations

import asyncio
import gc
from dataclasses import replace
from pathlib import Path

from textual.app import App, ComposeResult
from textual.widgets import Button, Input, OptionList, Select, Static

from datapug_dbt import dbt_run
from datapug_dbt.run_history import RunNode, RunRecord
from datapug_dbt.tui.runs import RunsPanel
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_dbt_run import _artifacts, _event


class _Capabilities:
    available = True
    busy = False

    def can_cancel(self, key):
        return self.busy and key == 'live'

    def can_repeat(self, key):
        return key == 'live' and not self.busy

    def can_investigate(self, key, node_id):
        return key == 'live' and node_id == 'test.shop.orders_key.123456789a' and not self.busy


class _Host(App):
    CSS_PATH = [
        Path(__file__).resolve().parents[1] / 'datapug' / 'tui' / 'app.tcss',
        Path(__file__).resolve().parents[1] / 'packages' / 'datapug-dbt' / 'datapug_dbt' / 'tui' / 'dbt.tcss',
    ]

    def __init__(self):
        super().__init__()
        self.runs = _Capabilities()
        self.opened = []
        self.commands = []

    def compose(self) -> ComposeResult:
        yield RunsPanel(self)

    def _open_run_node(self, record, node):
        self.opened.append((record.id, node))

    def action_cancel_dbt_run(self):
        self.commands.append('cancel')

    def _rerun_dbt(self, key):
        self.commands.append(('rerun', key))

    def _investigate_run_node(self, key, node_id):
        self.commands.append(('investigate', key, node_id))

    def _fix_run_node(self, key, node_id):
        self.commands.append(('fix', key, node_id))

    def _fix_run_failures(self, key):
        self.commands.append(('fix-all', key))

    def action_dbt_selection(self):
        self.commands.append('custom')


def _record(key, *nodes):
    return RunRecord(key, 'workspace', 'project', 'Build & test', 'local / dev', 1700000000,
                     nodes={n.unique_id: n for n in nodes}, file='models/orders.sql')


def _cell(app, listing, node):
    """Hit the actual last screen line of a row, not its index as a y coordinate."""
    index = listing.get_option_index(node.unique_id)
    x = listing.content_region.x + listing.content_region.width // 2
    for y in range(listing.content_region.bottom - 1, listing.content_region.y - 1, -1):
        if app.screen.get_style_at(x, y).meta.get('option') == index:
            return x - listing.region.x, y - listing.region.y
    raise AssertionError(f'Expected {node.unique_id} on screen')


def test_click_selects_ctrl_click_opens_hit_row_and_enter_opens_selection():
    async def scenario():
        app = _Host()
        model = RunNode('model.shop.orders', 'success', path='models/orders.sql', row=0, revision='a' * 64)
        test = RunNode('test.shop.orders_key.123456789a', 'fail', 'Check [bold]the key[/] and its upstream model.',
                       'models/schema.yml', 12, 'b' * 64)
        unlinked = RunNode('test.shop.other', 'fail', 'models/other.sql:88')
        record = _record('live', model, test, unlinked)
        record.messages.append('models/other.sql:88')
        async with app.run_test(size=(40, 25)) as pilot:
            app.query_one(RunsPanel).show_runs([record])
            await pilot.pause()
            listing = app.query_one('#runs-nodes', OptionList)
            hit = _cell(app, listing, test)
            assert await pilot.click(listing, offset=hit)
            assert listing.highlighted_option.id == test.unique_id and not app.opened
            painted = '\n'.join(strip.text for strip in app.screen._compositor.render_strips())
            assert painted.count('orders_key') == painted.count('models/schema.yml:13') == 1
            assert painted.count('[bold]the key[/]') == 1
            assert 'Investigate failing keys' in painted and 'No database read yet' in painted
            assert await pilot.click('#runs-investigate')
            assert app.commands == [('investigate', record.id, test.unique_id)]
            assert await pilot.click(listing, offset=_cell(app, listing, model), control=True)
            assert app.opened == [('live', model)]
            await pilot.press('down', 'enter')
            assert app.opened == [('live', model), ('live', test)]
            await pilot.hover(listing, offset=hit)
            await pilot.pause()
            details = str(listing.tooltip)
            assert test.unique_id in details and 'models/schema.yml:13' in details
            assert '[bold]the key[/]' in details
            assert await pilot.click(listing, offset=_cell(app, listing, unlinked), control=True)
            await pilot.press('enter')
            assert await pilot.click('#runs-message-text', offset=(2, 0), control=True)
            assert app.opened == [('live', model), ('live', test)]

    asyncio.run(scenario())


def test_progress_preserves_live_selection_and_an_unrelated_historical_view():
    async def scenario():
        app = _Host()
        app.runs.busy = True
        nodes = [RunNode(f'model.shop.orders_{i}', 'running') for i in range(35)]
        live = _record('live', *nodes)
        old_node = RunNode('model.shop.previous', 'success', path='models/previous.sql', revision='c' * 64)
        old = replace(_record('old', old_node), status='success', messages=['Previous output.'])
        async with app.run_test(size=(38, 18)) as pilot:
            panel = app.query_one(RunsPanel)
            listing = app.query_one('#runs-nodes', OptionList)
            picker = app.query_one('#runs-history', Select)
            caption = picker.query_one('#runs-history-caption', Static)
            assert not caption.is_on_screen
            panel.show_runs([live, old])
            await pilot.pause()
            listing.focus()
            await pilot.press('end')
            await pilot.pause()
            picked = listing.highlighted_option
            before = listing.scroll_y
            passed = replace(nodes[0], status='pass')
            live.nodes[passed.unique_id] = passed
            panel.progress(live, node=passed)
            new = RunNode('test.shop.fresh', 'running')
            live.nodes[new.unique_id] = new
            panel.progress(live, node=new)
            await pilot.pause()
            assert listing.has_focus and listing.highlighted_option is picked
            assert before > 0 and listing.scroll_y == before
            assert [o.id for o in listing.options] == [n.unique_id for n in [*nodes, new]]
            assert 'Pass' in str(listing.get_option(passed.unique_id).prompt)

            assert await pilot.click(caption)
            assert picker.expanded
            await pilot.press('end', 'enter')
            assert picker.value == old.id
            await pilot.pause()
            listing.focus()
            old_row = listing.highlighted_option
            failed = replace(new, status='fail', reason='Check the test definition.')
            live.nodes[new.unique_id] = failed
            panel.progress(live, node=failed)
            live.messages.append('Live output.')
            panel.progress(live, message='Live output.')
            app.runs.busy = False
            live.status, live.finished, live.exit_code = 'failed', live.started + 7, 1
            panel.show_runs([live, old])
            await pilot.pause()
            assert picker.value == old.id and listing.has_focus and listing.highlighted_option is old_row
            assert [o.id for o in listing.options] == [old_node.unique_id]
            assert app.query_one('#runs-message-text', Static).content == 'Previous output.'
            await pilot.press('enter')
            assert app.opened == [(old.id, old_node)]

            picker.value = live.id
            await pilot.pause()
            assert [o.id for o in listing.options] == list(live.nodes)
            assert 'Fail' in str(listing.get_option(new.unique_id).prompt)
            assert app.query_one('#runs-message-text', Static).content == 'Live output.'
            assert await pilot.click('#runs-rerun')
            assert app.commands == [('rerun', live.id)]

    asyncio.run(scenario())


def test_active_cancel_and_replacing_or_closing_inline_configuration():
    async def scenario():
        app = _Host()
        async with app.run_test(size=(34, 18)) as pilot:
            panel = app.query_one(RunsPanel)
            assert await pilot.click('#runs-selection')
            assert app.commands == ['custom']
            panel.configure(Input(id='selector', value='first'))
            await pilot.pause()
            panel.configure(Input(id='selector', value='second'))
            panel.configure(Input(id='selector', value='last'))
            await pilot.pause()
            field = app.query_one('#selector', Input)
            assert field.value == 'last' and len(app.query('#selector')) == 1
            field.focus()
            await pilot.press('escape')
            assert not app.query('#selector') and app.query_one('#runs-selection', Button).has_focus
            app.runs.busy = True
            panel.show_runs([_record('live')])
            await pilot.pause()
            assert app.query_one('#runs-selection', Button).disabled
            assert await pilot.click('#runs-cancel')
            assert app.commands == ['custom', 'cancel']

    asyncio.run(scenario())


def test_explicit_history_actions_leave_custom_selection(tmp_path):
    from tests.test_integration_command_effects import command
    from tests.toolbar_support import choose_action

    app = DataPugApp(Session(dbt_root=project(tmp_path)))

    async def scenario():
        async with app.run_test(size=(160, 52)) as pilot:
            await pilot.pause()
            for route in ('alt+3', 'menu', 'dbt-report', 'dbt-results'):
                app.action_dbt_selection()
                await pilot.pause()
                assert app.query_one('#runs-config').display and not app.query_one('#runs-view').display
                if route == 'alt+3':
                    await pilot.press(route)
                elif route == 'menu':
                    await choose_action(app, pilot, 'dbt-report')
                else:
                    await command(app, pilot, route)
                await pilot.pause()
                assert app.query_one('#runs-view').is_on_screen and not app.query_one('#runs-config').display
            assert not app.runs.records

    asyncio.run(scenario())


def test_startup_stays_above_scrolling_output_and_verified_metrics_survive_restart(tmp_path, parquet_source, monkeypatch):
    root = project(tmp_path, extra={'profile': 'demo'})
    put(root, 'profiles.yml', 'demo: {target: dev, outputs: {dev: {type: postgres, schema: scratch}}}')
    put(root, 'models/report.sql', 'select 1\n')
    monkeypatch.setenv('DBT_PROFILES_DIR', str(root))
    monkeypatch.setattr('datapug_dbt.tui.workspace_runs.MAX_NODES', 1)
    now = 1700000000.0
    monkeypatch.setattr('datapug_dbt.tui.workspace_runs.time', lambda: now)
    monkeypatch.setattr('datapug_dbt.tui.runs.time', lambda: now)

    async def scenario():
        nonlocal now
        setup, send_node, streamed, finish = (asyncio.Event() for _ in range(4))
        uid = 'model.demo.report'

        async def execute(plan, args, events):
            _event(events, 'MainReportVersion', 'A001')
            _event(events, 'AdapterRegistered', 'E034')
            setup.set()
            await send_node.wait()
            _event(events, 'LogModelResult', 'Q012', node_info={'unique_id': uid, 'node_status': 'success'}, execution_time=0.125)
            _event(events, 'NodeFinished', 'Q025', node_info={'unique_id': uid},
                   run_result={'status': 'success', 'adapter_response': {'rows_affected': 0}})
            for i in range(1, 41):
                events.progress(f'Processing node {i} of 40…')
            streamed.set()
            await finish.wait()
            _artifacts(plan, model_result={'adapter_response': {'rows_affected': 1230}, 'execution_time': 1.25}, extra=[
                ({'unique_id': 'model.demo.other', 'resource_type': 'model'},
                 {'status': 'success', 'adapter_response': {'rows_affected': 4}, 'execution_time': 0.5})])
            return 0

        monkeypatch.setattr(dbt_run, '_execute', execute)
        app = DataPugApp(Session({parquet_source.id: parquet_source}))

        def frame():
            region = app.runs_panel.region
            return [strip.crop(region.x, region.right).text.strip() for strip in
                    app.screen._compositor.render_strips()[region.y:region.bottom]]

        async with app.run_test(size=(148, 42)) as pilot:
            assert app.set_dbt_enabled(True) and app.set_dbt_project_dir(str(root))
            await app.workers.wait_for_complete()
            settings = app.session.dbt_target_settings(str(root))
            app.runs.start(lambda _: dbt_run.prepare_dbt_run(str(root), '', '', settings, 'build', select='*'),
                           label='Build selection', vars_override='', file_guard=None, expected=None)
            try:
                await asyncio.wait_for(setup.wait(), 5)
                await pilot.pause()
                lines = frame()
                header = lines.index('dbt Core started.')
                assert lines[header - 1] == 'Elapsed: 0 ms · Rows reported: —'
                assert lines[header + 1] == 'Database adapter loaded.'
                now += 61
                await pilot.pause(1.1)
                assert frame()[header - 1] == 'Elapsed: 1m 01s · Rows reported: —'
                send_node.set()
                await asyncio.wait_for(streamed.wait(), 5)
                await pilot.pause()
                log = app.runs_panel.query_one('#runs-messages')
                log.scroll_end(animate=False)
                await pilot.pause()
                lines = frame()
                assert log.scroll_y > 0 and 'Processing node 40 of 40…' in lines
                assert lines[header:header + 2] == ['dbt Core started.', 'Database adapter loaded.']
                assert lines[header - 1].endswith('Rows reported: 0')
                assert 'Success report · 0 rows · 125 ms' in lines
                listing = app.runs_panel.query_one('#runs-nodes', OptionList)
                assert listing.virtual_size.height == listing.option_count == 1
            finally:
                send_node.set()
                finish.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            lines = frame()
            assert lines[header:header + 2] == ['dbt Core started.', 'Database adapter loaded.']
            assert lines[header - 1] == 'Elapsed: 1m 01s · Rows reported: 1,234'
            assert 'Success report · 1,230 rows · 1.25 s' in lines
            listing = app.runs_panel.query_one('#runs-nodes', OptionList)
            assert listing.virtual_size.height == listing.option_count == 1
            record, = app.runs.records
            saved, = app.runs.store.load(record.workspace, str(root))
            assert saved == record and list(saved.nodes) == [uid] and saved.reported_rows == 1234

    asyncio.run(scenario())


def test_superseded_history_loads_and_shutdown_do_not_leak_coroutines(tmp_path, parquet_source, recwarn):
    async def scenario():
        app = DataPugApp(Session({parquet_source.id: parquet_source}))
        roots = []
        for name in ('first', 'latest'):
            folder = tmp_path / name
            folder.mkdir()
            home = project(folder)
            roots.append(str(home))
            app.runs.store.save(RunRecord(name, app.session.source_key(), str(home), 'Build & test',
                                          'dev', 1.0, status='success', finished=2.0, exit_code=0))
        async with app.run_test() as pilot:
            assert app.set_dbt_enabled(True)
            # No await between switches: the first history task cannot have started.
            assert app.set_dbt_project_dir(roots[0])
            assert app.set_dbt_project_dir(roots[1])
            await pilot.press('alt+3')
            await app.workers.wait_for_complete()
            picker = app.runs_panel.query_one('#runs-history', Select)
            assert picker.is_on_screen and picker.value == 'latest'
            assert [record.id for record in app.runs.records] == ['latest']
            assert app.set_dbt_project_dir(roots[0])
            assert app.set_dbt_project_dir(roots[1])
            app.exit()

    asyncio.run(scenario())
    gc.collect()  # Release any references retained by the closed Textual message pumps.
    assert not [w.message for w in recwarn if issubclass(w.category, RuntimeWarning)
                and 'WorkspaceRuns.sync' in str(w.message) and 'was never awaited' in str(w.message)]


def test_runs_panel_per_failure_fix_and_fix_all_failures_controls():
    class _FixCapabilities(_Capabilities):
        def __init__(self, records):
            self._records = records

        def can_fix(self, key, node_id):
            record = self._records.get(key)
            if self.busy or record is None or record.status == 'running':
                return False
            node = record.nodes.get(node_id)
            return bool(node and node.status.casefold() in {'fail', 'failed', 'error', 'runtime error'})

        def can_fix_all(self, key):
            record = self._records.get(key)
            if self.busy or record is None or record.status == 'running':
                return False
            return record.status == 'failed' or any(
                n.status.casefold() in {'fail', 'failed', 'error', 'runtime error'} for n in record.nodes.values()
            )

    async def scenario():
        app = _Host()
        passed = RunNode('model.shop.ok', 'success', path='models/ok.sql', row=0, revision='a' * 64)
        failed_model = RunNode('model.shop.orders', 'error', 'Column not found.', 'models/orders.sql', 2, 'b' * 64)
        failed_test = RunNode('test.shop.orders_key.123456789a', 'fail', '1 failure reported.', 'models/schema.yml', 5, 'c' * 64)
        skipped = RunNode('model.shop.downstream', 'skipped', 'Not executed.', 'models/downstream.sql', 0, 'd' * 64)
        live = replace(_record('live', passed, failed_model, failed_test, skipped), status='running', finished=None)
        clean = replace(_record('clean', passed), status='success', finished=1700000005, exit_code=0)
        run_err = replace(RunRecord('parse', 'workspace', 'project', 'Build selection', 'local / dev', 1700000010,
                                    status='failed', finished=1700000012, exit_code=2,
                                    messages=['Invalid YAML structure.']), file='')
        records = {'live': live, 'clean': clean, 'parse': run_err}
        app.runs = _FixCapabilities(records)
        app.runs.busy = True

        async with app.run_test(size=(42, 26)) as pilot:
            panel = app.query_one(RunsPanel)
            listing = app.query_one('#runs-nodes', OptionList)
            fix_all = app.query_one('#runs-fix-all', Button)
            ask = app.query_one('#runs-ask', Button)

            # AI controls are unavailable until the invocation has finished.
            panel.show_runs([live, clean, run_err])
            await pilot.pause()
            assert not fix_all.display and not ask.display and not app.query_one('#runs-more').display
            assert '[FIX]' not in str(listing.get_option(failed_model.unique_id).prompt)

            # Lead with the failed test, without automatically requesting a fix.
            app.runs.busy = False
            live.status, live.finished, live.exit_code = 'failed', 1700000008, 1
            panel.show_runs([live, clean, run_err])
            await pilot.pause()
            assert listing.highlighted_option.id == failed_test.unique_id and not app.commands
            assert not fix_all.display and ask.is_on_screen and app.query_one('#runs-investigate').is_on_screen
            assert '[FIX]' not in str(listing.get_option(passed.unique_id).prompt)
            assert '[FIX]' not in str(listing.get_option(skipped.unique_id).prompt)
            assert '[FIX]' not in str(listing.get_option(failed_model.unique_id).prompt)
            assert '[FIX]' not in str(listing.get_option(failed_test.unique_id).prompt)

            # Selecting another failure retargets the action, not the editor.
            assert await pilot.click(listing, offset=_cell(app, listing, failed_model))
            assert listing.highlighted_option.id == failed_model.unique_id
            assert not app.commands and not app.opened

            assert not app.query_one('#runs-investigate').display
            assert await pilot.click(ask)
            assert app.commands == [('fix', 'live', failed_model.unique_id)] and not app.opened

            # Shift+F on a failed row triggers fix; Shift+F on a passing row does nothing.
            listing.focus()
            listing.highlighted = listing.get_option_index(passed.unique_id)
            await pilot.press('shift+f')
            assert len(app.commands) == 1
            assert not ask.display and not app.query_one('#runs-error-detail').display
            listing.highlighted = listing.get_option_index(failed_test.unique_id)
            await pilot.press('shift+f')
            assert app.commands == [('fix', 'live', failed_model.unique_id), ('fix', 'live', failed_test.unique_id)]

            # Narrow panels still expose readable actions; bulk sends require an explicit expansion.
            await pilot.resize_terminal(25, 26)
            await pilot.pause()
            assert ask.region.width >= len(str(ask.label))
            assert not fix_all.display
            assert await pilot.click('#runs-more')
            assert fix_all.is_on_screen and fix_all.region.width >= len(str(fix_all.label))
            assert await pilot.click('#runs-fix-all')
            assert app.commands[-1] == ('fix-all', 'live')

            await pilot.resize_terminal(42, 26)
            await pilot.pause()
            await pilot.hover(listing, offset=_cell(app, listing, failed_model))
            await pilot.pause()
            assert 'Shift+F' in str(listing.tooltip)

            # A different invocation never inherits the open bulk action.
            picker = app.query_one('#runs-history', Select)
            picker.value = 'clean'
            await pilot.pause()
            assert not fix_all.display

            # A run-level failure without any nodes is also available from More.
            picker.value = 'parse'
            await pilot.pause()
            assert not fix_all.display and not ask.display
            assert await pilot.click('#runs-more')
            assert await pilot.click('#runs-fix-all')
            assert app.commands[-1] == ('fix-all', 'parse')

    asyncio.run(scenario())


def test_runs_panel_nodes_render_single_line_across_widths_with_full_tooltip():
    async def scenario():
        app = _Host()
        short = RunNode('model.shop.orders', 'success', path='models/orders.sql', row=0, revision='a' * 64,
                        rows_affected=1230, execution_time=1.25)
        singular = RunNode('model.shop.one_row', 'success', path='models/one_row.sql', row=0, revision='a' * 64,
                           rows_affected=1, execution_time=0.05)
        long_model = RunNode('model.shop.very_long_mart_table_name_for_analytics_reporting', 'success',
                             path='models/marts/very_long.sql', row=0, revision='a' * 64,
                             rows_affected=98765, execution_time=12.4)
        test_pass = RunNode('test.shop.not_null_orders_id.123456789a', 'pass',
                            path='models/schema.yml', row=4, revision='b' * 64, execution_time=0.05)
        skipped = RunNode('model.shop.downstream', 'skipped',
                          'Upstream model failed, skipping downstream build.',
                          path='models/downstream.sql', row=0, revision='c' * 64)
        failed = RunNode('test.shop.unique_orders_id.123456789a', 'fail', '1 failure reported.',
                         path='models/schema.yml', row=10, revision='d' * 64, execution_time=0.2)
        nodes = [short, singular, long_model, test_pass, skipped, failed]
        record = replace(_record('live', *nodes), status='failed', finished=1700000014, exit_code=1,
                         reported_rows=99996)

        async with app.run_test(size=(44, 28)) as pilot:
            app.query_one(RunsPanel).show_runs([record])
            await pilot.pause()
            listing = app.query_one('#runs-nodes', OptionList)
            assert listing.option_count == len(nodes)
            assert listing.virtual_size.height == len(nodes)
            assert listing.max_scroll_x == 0

            lines = [strip.text.strip() for strip in app.screen._compositor.render_strips()]
            assert 'Success orders · 1,230 rows · 1.25 s' in lines
            assert 'Success one_row · 1 row · 50 ms' in lines
            assert 'Pass not_null_orders_id · 50 ms' in lines
            assert not any('Rows:' in line for line in lines)

            # Hovering a truncated single-line row still exposes full stats and details.
            await pilot.hover(listing, offset=_cell(app, listing, long_model))
            await pilot.pause()
            tip = str(listing.tooltip)
            assert long_model.unique_id in tip and 'Rows: 98,765 · Time: 12.40 s' in tip

            # Narrower sidebar still keeps strictly 1 line per node with no wrapping or horizontal scroll.
            await pilot.resize_terminal(28, 28)
            await pilot.pause()
            assert listing.virtual_size.height == len(nodes)
            assert listing.max_scroll_x == 0
            assert app.query_one('#runs-metrics', Static).region.height == 1
            assert await pilot.click(listing, offset=_cell(app, listing, long_model), control=True)
            assert app.opened == [('live', long_model)]

    asyncio.run(scenario())
