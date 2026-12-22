"""A dbt file check can arrive during screen pruning or return after its view has closed."""
import asyncio
from dataclasses import replace
from threading import Event

import pytest
from textual.widgets import Static

from datapug_dbt.dbt_run import dbt_artifact_current, dbt_artifact_revision
from datapug.tui.app import DataPugApp, _CompiledDbt
from datapug.tui.session import Session
from tests.test_dbt_investigation import MODEL, report
from tests.test_native_tui import async_test


@pytest.mark.parametrize('destination', ['teardown', 'modal', 'closed'])
@async_test
async def test_inflight_artifact_check_cannot_publish_after_view_exits(tmp_path, monkeypatch, destination):
    run, result, _, _ = report(tmp_path)
    revision = dbt_artifact_revision(run)
    assert revision
    session = Session(dbt_root=run.root, data_dir=tmp_path / 'workspace')
    app = DataPugApp(session)
    set_interval = app.set_interval

    def controlled_interval(interval, callback=None, **kwargs):
        if callback == app._check_dbt_compile_view:
            kwargs['pause'] = True  # Deliver this tick at a precise lifecycle boundary.
        return set_interval(interval, callback, **kwargs)

    monkeypatch.setattr(app, 'set_interval', controlled_interval)
    entered, release = Event(), Event()
    reads = []

    def delayed_read(plan, stamp):
        entered.set()
        assert release.wait(10), 'The test did not release the artifact read'
        current = dbt_artifact_current(plan, stamp)
        reads.append(current)
        return current

    monkeypatch.setattr('datapug.tui.app.dbt_artifact_current', delayed_read)
    try:
        async with app.run_test(size=(140, 50)) as pilot:
            settings = session.dbt_target_settings(str(run.root))
            app.open_dbt_file(str(run.root), run.model_path)
            await app.workers.wait_for_complete()
            snapshot = _CompiledDbt(session.source_key(), run.model_path, run.source_revision, settings,
                                    session.dbt_runtime_path, run, replace(result, compiled_sql=MODEL, artifact_revision=revision))
            app._set_compiled_dbt(snapshot)
            await pilot.pause()
            assert app.query_one('#dbt-compiled-pane').is_on_screen
            check = asyncio.create_task(app._check_dbt_compile_view())
            assert await asyncio.to_thread(entered.wait, 5)
            (run.artifact_dir / 'manifest.json').unlink()
            if destination == 'teardown':
                # run_test's _shutdown stops the pump, prunes the real widgets, THEN dispatches App.Unmount.
                # Deliver both orderings before Unmount: a queued tick and a check started before shutdown.
                close_all = app._close_all

                async def drain():
                    await close_all()
                    try:
                        assert not await app._check_dbt_compile_view()
                    finally:
                        release.set()
                    assert not await check

                monkeypatch.setattr(app, '_close_all', drain)
            else:
                if destination == 'modal':
                    await pilot.press('ctrl+comma')
                    assert app.screen.query_one('#settings-sidebar').has_focus
                else:
                    assert await pilot.click('#dbt-close-compiled')
                    assert not app.query_one('#dbt-compiled-pane').display and app.editor.has_focus
                release.set()
                assert not await check and not await app._check_dbt_compile_view()
                if destination == 'modal':
                    await pilot.press('escape')
                    assert 'stale' not in str(app.query_one('#dbt-compiled-status', Static).content)
                    assert not await app._check_dbt_compile_view()
                    assert 'stale' in str(app.query_one('#dbt-compiled-status', Static).content)
    finally:
        release.set()
    assert reads == ([False, False] if destination == 'modal' else [False])
    assert (run.root / run.model_path).read_text() == MODEL and not session.history
