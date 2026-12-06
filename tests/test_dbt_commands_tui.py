"""Reviewing a dbt selection and installing packages from the actual workspace."""
import asyncio
import json

from textual.widgets import Button, Input, OptionList, Select, Static, Switch, TextArea

from datapug import dbt_run
from datapug.tui.app import DataPugApp
from datapug.tui.dbt import DbtDepsScreen, DbtRunOptionsScreen, DbtRunScreen
from tests.test_dbt_exchange import project, put
from tests.test_dbt_run import _event
from tests.test_dbt_workspace import open_home, select, workspace
from tests.test_native_tui import async_test


@async_test
        port = app.screen.query_one("#dbt-docs-port", Input)
        port.value = "65536"
        port.focus()
        await pilot.press("enter")
        assert str(app.screen.query_one("#dbt-message", Static).content) == "Choose a port between 1 and 65535."
        assert app.screen.query_one("#dbt-docs-port") is port and port.value == "65536"
async def test_selection_preview_copy_approve_and_rerun(tmp_path, monkeypatch):
    root = project(tmp_path, extra={"profile": "demo"})
    put(root, "profiles.yml", "demo:\n  target: dev\n  outputs:\n    dev: {type: postgres, dbname: analytics, schema: stage}\n")
    monkeypatch.setenv("DBT_PROFILES_DIR", str(root))
    put(root, "selectors.yml", "selectors:\n  - name: nightly\n    definition: tag:daily\n")
    put(root, "snapshot/manifest.json", json.dumps({"metadata": {"dbt_schema_version": "https://schemas.getdbt.com/dbt/manifest/v12.json"}, "nodes": {}}))
    calls = []

    async def execute(run, args, events):
        calls.append((events.verb, args))
        _event(events, "MainReportVersion", "A001")
        if events.verb == "list":
            _event(events, "PrintEvent", "Z052", msg=json.dumps({"unique_id": "model.demo.sales"}))
        return 0

    monkeypatch.setattr(dbt_run, "_execute", execute)
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(134, 54)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("action", "selection"))
        screen = app.screen
        assert isinstance(screen, DbtRunOptionsScreen) and not calls
        screen.query_one("#dbt-run-options-select", Input).value = "tag:daily --full-refresh"
        assert await pilot.click("#dbt-run-options-preview")
        await app.workers.wait_for_complete()
        assert "selection tokens" in str(screen.query_one("#dbt-message", Static).content) and not calls
        screen.query_one("#dbt-run-options-select", Input).value = "state:modified+ tag:daily"
        screen.query_one("#dbt-run-options-exclude", Input).value = "tag:slow"
        screen.query_one("#dbt-run-options-state", Input).value = "snapshot"
        screen.query_one("#dbt-run-options-defer", Switch).value = True
        screen.query_one(TextArea).load_text("{private: dont-copy-me}")
        assert await pilot.click("#dbt-run-options-preview")
        await app.workers.wait_for_complete()
        assert [verb for verb, _ in calls] == ["list"], str(screen.query_one("#dbt-message", Static).content)
        assert screen.query_one("#dbt-run-options-nodes", OptionList).option_count == 1
        summary = str(screen.query_one("#dbt-run-options-summary", Static).content)
        assert "state:modified+ tag:daily" in summary and "schema stage" in summary
        assert await pilot.click("#dbt-run-options-copy")
        assert "--defer" in app.clipboard and "tag:slow" in app.clipboard and "dont-copy-me" not in app.clipboard
        assert "omitted" in str(screen.query_one("#dbt-message", Static).content)
        assert await pilot.click("#dbt-run-options-run")
        async with asyncio.timeout(5):
            while not isinstance(app.screen, DbtRunScreen) or not app.screen.query_one("#dbt-run-rerun", Button).display:
                await pilot.pause()
        assert [verb for verb, _ in calls] == ["list", "build"]
        await pilot.press("ctrl+r")
        async with asyncio.timeout(5):
            while (len(calls) < 3 or not isinstance(app.screen, DbtRunScreen) or
                   not app.screen.query_one("#dbt-run-rerun", Button).display):
                await pilot.pause()
        assert calls[1] == calls[2]
        await pilot.press("escape")
        await select(tree, pilot, ("action", "selection"))
        screen = app.screen
        named = screen.query_one("#dbt-run-options-selector", Input)
        assert named.value == "" and not named.disabled
        assert await pilot.click(named)
        await pilot.press(*"nightly")
        assert "dbt build --selector nightly" in str(screen.query_one("#dbt-run-options-plan", Static).content)
        assert await pilot.click("#dbt-run-options-preview")
        await app.workers.wait_for_complete()
        args = calls[-1][1]
        assert args[args.index("--selector") + 1] == "nightly" and "--select" not in args and calls[-1][0] == "list"
        assert await pilot.click("#dbt-run-options-edit")
        assert screen.reviewed is None and not screen.query_one("#dbt-run-options-run", Button).display
        named.value = ""
        screen.query_one("#dbt-run-options-select", Input).value = "+tag:daily"
        await pilot.pause()
        assert "dbt build --select +tag:daily" in str(screen.query_one("#dbt-run-options-plan", Static).content)
        assert await pilot.click("#dbt-run-options-preview")
        await app.workers.wait_for_complete()
        args = calls[-1][1]
        assert args[args.index("--select") + 1] == "+tag:daily" and "--selector" not in args
        await pilot.press("escape")
        assert len(calls) == 5 and not app.session.history


@async_test
async def test_deps_confirmation_and_cancel_without_profiles(tmp_path, monkeypatch):
    root = project(tmp_path)
    calls = []

    async def execute(run, args, events):
        calls.append(args)
        await asyncio.Event().wait()

    monkeypatch.setattr(dbt_run, "_execute", execute)
    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(120, 48)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("action", "deps"))
        assert isinstance(app.screen, DbtDepsScreen) and not calls
        assert await pilot.click("#dbt-close")
        assert not calls and not (root / "dbt_packages").exists()
        app._dispatch_command("dbt-deps")
        await pilot.pause()
        assert isinstance(app.screen, DbtDepsScreen) and not calls
        assert await pilot.click("#dbt-deps-install")
        async with asyncio.timeout(5):
            while not calls:
                await pilot.pause()
        assert "deps" in calls[0] and "--profile" not in calls[0]
        await pilot.press("f8")
        async with asyncio.timeout(5):
            while "cancelled" not in str(app.screen.query_one("#dbt-message", Static).content):
                await pilot.pause()
        assert len(calls) == 1 and not app.session.history
