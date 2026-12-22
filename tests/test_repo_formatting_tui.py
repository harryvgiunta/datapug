"""TUI integration tests for repo-aware SQL formatting, autosave deferral, trust, and inline Git diffs."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import shutil
import subprocess

import pytest
from textual.widgets import Button, Input, Select

from datapug_dbt import project_tools as tools
from datapug import repo_formatting as rf
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt_maintenance import ProjectMaintenanceScreen
from datapug_dbt.tui.project_tools import ProjectToolsScreen, RepoFormatterTrustScreen
from datapug.tui.settings import SettingsScreen
from tests.test_dbt_exchange import project, put
from tests.test_dbt_workspace import open_home, select, workspace
from tests.test_native_tui import async_test
from tests.toolbar_support import choose_action


def _fake_exe(directory: Path, tool: str) -> Path:
    name = f"{tool}.exe" if os.name == "nt" else tool
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"fake-binary")
    return path


def _init_git(root: Path) -> bool:
    git = shutil.which("git")
    if not git:
        return False
    subprocess.run([git, "init", "--quiet", str(root)], check=True)
    subprocess.run([git, "-C", str(root), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run([git, "-C", str(root), "config", "user.name", "Dev"], check=True)
    return True


def _git_commit_all(root: Path, message: str = "init") -> None:
    git = shutil.which("git")
    assert git
    subprocess.run([git, "-C", str(root), "add", "-A"], check=True)
    subprocess.run([git, "-C", str(root), "commit", "--quiet", "-m", message], check=True)


@async_test
async def test_sqlfluff_matches_indent_builtin_format_and_intellisense_without_cli(tmp_path, monkeypatch):
    # Ensure no real sqlfluff binary is picked up from PATH.
    monkeypatch.setattr(rf, "find_formatter_executable", lambda *a, **k: (None, ""))
    root = project(tmp_path)
    (root / ".git").mkdir()
    put(root, ".sqlfluff", (
        "[sqlfluff]\n"
        "dialect = postgres\n"
        "[sqlfluff:indentation]\n"
        "tab_space_size = 2\n"
        "[sqlfluff:rules:capitalisation.keywords]\n"
        "capitalisation_policy = lower\n"
    ))
    path = "models/orders.sql"
    put(root, path, "SELECT 1\n")

    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(120, 38)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", path))
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert app._editor_formatting_profile(app.editor.dialect).indent_size == 2
        assert app._completion_style().keyword_case == "lower"

        # Tab indents by 2 spaces matching .sqlfluff.
        app.editor.move_cursor((0, 0))
        app.action_indent_sql()
        await pilot.pause()
        assert app.editor.text.startswith("  SELECT 1")

        # Ctrl+Shift+F formats offline using matched .sqlfluff rules (lowercase keywords).
        app.action_format_sql()
        await pilot.pause()
        assert "select 1" in app.editor.text


@async_test
async def test_sqlfmt_trust_ctrl_s_undo_idle_autosave_and_inline_git_diff(tmp_path, monkeypatch):
    root = project(tmp_path)
    has_git = _init_git(root)
    if not has_git:
        (root / ".git").mkdir()
    put(root, "pyproject.toml", "[tool.sqlfmt]\nline_length = 88\n")
    path = "models/orders.sql"
    sql_file = put(root, path, "select\n    1 as id\n")
    if has_git:
        _git_commit_all(root)
    exe = _fake_exe(root / ".venv" / ("Scripts" if os.name == "nt" else "bin"), "sqlfmt")

    monkeypatch.setattr(rf, "_native_dbt", lambda p: p.is_file())
    monkeypatch.setattr(tools, "_native_dbt", lambda p: p.is_file())

    calls: list[tuple] = []

    async def fake_invoke(executable, cwd, args, data=b""):
        calls.append((executable, cwd, args, data))
        # Deterministic sqlfmt-like transform: lowercase keywords, 4-space indent.
        text = data.decode("utf-8")
        formatted = text.replace("SELECT", "select").replace("AS", "as")
        return 0, formatted

    monkeypatch.setattr(tools, "_invoke", fake_invoke)

    app = DataPugApp(workspace(tmp_path))
    app._REPO_FORMAT_IDLE_DELAY = 0.05
    async with app.run_test(size=(120, 38)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", path))
        await app.workers.wait_for_complete()
        await pilot.pause()

        # Enable inline Git diff when git is available.
        if has_git:
            app.action_inline_git_diff()
            await app.workers.wait_for_complete()
            await pilot.pause()

        # No CLI invoked automatically on open or before trust.
        assert not calls

        # Edit the model to have uppercase keywords (would create noisy git diff).
        app.editor.load_text("SELECT\n    1 AS id\n")
        await pilot.pause()

        # Ctrl+S saves raw text and opens one-time trust prompt.
        app.action_save_file()
        await pilot.pause()
        assert isinstance(app.screen, RepoFormatterTrustScreen)
        assert not calls
        assert sql_file.read_text(encoding="utf-8") == "SELECT\n    1 AS id\n"

        # Approve workspace trust -> formats immediately in 1 undo step and saves clean file.
        assert await pilot.click("#fmt-trust-workspace")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(calls) == 1
        assert app.editor.text == "select\n    1 as id\n"
        assert sql_file.read_text(encoding="utf-8") == "select\n    1 as id\n"

        # Inline git diff against HEAD is clean again (zero leftover formatting diff!).
        if has_git:
            await asyncio.sleep(0.4)
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert app.editor._inline_diff is None

        # Single-step undo restores the pre-formatted text without triggering re-format.
        app.editor.action_undo()
        await asyncio.sleep(0.12)
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.editor.text == "SELECT\n    1 AS id\n"
        assert len(calls) == 1

        # Real keyboard edit triggers automatic debounced CLI format-on-autosave (no Ctrl+S!).
        app.editor.focus()
        app.editor.move_cursor((1, len("    1 AS id")))
        await pilot.press("space")
        await pilot.press("backspace")
        await asyncio.sleep(0.2)
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(calls) == 2
        assert app.editor.text == "select\n    1 as id\n"
        assert sql_file.read_text(encoding="utf-8") == "select\n    1 as id\n"

        # Editing pyproject.toml invalidates trust; next Ctrl+S re-prompts.
        put(root, "pyproject.toml", "[tool.sqlfmt]\nline_length = 100\n")
        app.editor.load_text("SELECT\n    2 AS id\n")
        app.action_save_file()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert isinstance(app.screen, RepoFormatterTrustScreen)
        assert len(calls) == 2  # Did not execute untrusted updated config.
        await pilot.press("escape")
        await pilot.pause()

        # Partial selection + Ctrl+Shift+F uses matched built-in formatter, not whole-file CLI.
        app.editor.load_text("SELECT 1\n")
        app.editor.selection = ((0, 0), (0, 6))
        app.action_format_sql()
        await pilot.pause()
        assert len(calls) == 2
        assert app.editor.text == "select 1\n"


@async_test
async def test_stale_cli_result_is_discarded_when_user_keeps_typing(tmp_path, monkeypatch):
    root = project(tmp_path)
    (root / ".git").mkdir()
    put(root, "pyproject.toml", "[tool.sqlfmt]\nline_length = 88\n")
    path = "models/orders.sql"
    put(root, path, "SELECT 1\n")
    _fake_exe(root / ".venv" / ("Scripts" if os.name == "nt" else "bin"), "sqlfmt")

    monkeypatch.setattr(rf, "_native_dbt", lambda p: p.is_file())
    monkeypatch.setattr(tools, "_native_dbt", lambda p: p.is_file())

    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_invoke(executable, cwd, args, data=b""):
        started.set()
        await release.wait()
        return 0, "select 1\n"

    monkeypatch.setattr(tools, "_invoke", slow_invoke)

    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(120, 38)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", path))
        await app.workers.wait_for_complete()
        await pilot.pause()

        cfg = app.session.cached_repo_formatting(str(root), file_path=path)
        assert cfg is not None and cfg.trust_fingerprint
        app.session.trust_formatter(cfg.trust_fingerprint)

        app.action_save_file()
        await asyncio.wait_for(started.wait(), timeout=2.0)

        # User edits the buffer while sqlfmt is still running.
        app.editor.load_text("SELECT 999\n")
        release.set()
        await app.workers.wait_for_complete()
        await pilot.pause()

        # Newer text MUST survive untouched.
        assert app.editor.text == "SELECT 999\n"


@async_test
async def test_sqlfluff_dbt_templater_never_runs_on_idle_autosave(tmp_path, monkeypatch):
    root = project(tmp_path)
    (root / ".git").mkdir()
    put(root, ".sqlfluff", "[sqlfluff]\ndialect = postgres\ntemplater = dbt\n")
    path = "models/orders.sql"
    put(root, path, "SELECT 1\n")
    _fake_exe(root / ".venv" / ("Scripts" if os.name == "nt" else "bin"), "sqlfluff")

    monkeypatch.setattr(rf, "_native_dbt", lambda p: p.is_file())
    monkeypatch.setattr(tools, "_native_dbt", lambda p: p.is_file())

    calls = []

    async def fake_invoke(executable, cwd, args, data=b""):
        calls.append(args)
        return 0, "[]"

    monkeypatch.setattr(tools, "_invoke", fake_invoke)

    app = DataPugApp(workspace(tmp_path))
    app._REPO_FORMAT_IDLE_DELAY = 0.05
    async with app.run_test(size=(120, 38)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", path))
        await app.workers.wait_for_complete()
        await pilot.pause()

        cfg = app.session.cached_repo_formatting(str(root), file_path=path)
        assert cfg is not None and cfg.uses_dbt_templater is True
        app.session.trust_formatter(cfg.trust_fingerprint)

        # Typing and waiting past idle delay must NEVER invoke dbt-templater sqlfluff.
        app.editor.focus()
        await pilot.press("end")
        await pilot.press("space")
        await asyncio.sleep(0.2)
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert not calls

        # Explicit Ctrl+Shift+F DOES invoke trusted sqlfluff.
        app.action_format_sql()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(calls) == 1


@async_test
async def test_format_project_project_tools_prepopulate_and_settings_override(tmp_path, monkeypatch):
    root = project(tmp_path)
    (root / ".git").mkdir()
    put(root, "pyproject.toml", "[tool.sqlfmt]\nline_length = 88\n")
    path = "models/orders.sql"
    sql_file = put(root, path, "SELECT 1\n")
    exe = _fake_exe(root / ".venv" / ("Scripts" if os.name == "nt" else "bin"), "sqlfmt")

    monkeypatch.setattr(rf, "_native_dbt", lambda p: p.is_file())
    monkeypatch.setattr(tools, "_native_dbt", lambda p: p.is_file())

    async def fake_invoke(executable, cwd, args, data=b""):
        if "--check" in args:
            return 1, ""
        return 0, data.decode("utf-8").lower()

    monkeypatch.setattr(tools, "_invoke", fake_invoke)

    app = DataPugApp(workspace(tmp_path))
    async with app.run_test(size=(120, 38)) as pilot:
        tree = await open_home(app, pilot, root)
        await select(tree, pilot, ("file", path))
        await app.workers.wait_for_complete()
        await pilot.pause()

        # ProjectToolsScreen pre-selects sqlfmt and pre-fills discovered executable.
        await choose_action(app, pilot, "dbt-project-tools")
        assert isinstance(app.screen, ProjectToolsScreen)
        assert app.screen.query_one("#tool-choice", Select).value == "sqlfmt"
        assert app.screen.query_one("#tool-executable", Input).value == str(exe)
        await pilot.press("escape")
        await pilot.pause()

        # Trust sqlfmt and run Format Project -> defers to sqlfmt CLI and applies cleanly.
        cfg = app.session.cached_repo_formatting(str(root))
        assert cfg is not None
        app.session.trust_formatter(cfg.trust_fingerprint)

        app.push_screen(ProjectMaintenanceScreen(app, str(root), document=False))
        await app.workers.wait_for_complete()
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, ProjectMaintenanceScreen)
        assert "sqlfmt" in screen._format_title()
        assert not screen.query_one("#maintenance-apply", Button).disabled
        assert await pilot.click("#maintenance-apply")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert sql_file.read_text(encoding="utf-8") == "select 1\n"

        # Settings -> Code Formatting lets user switch to native-only and revoke trust.
        app.push_screen(SettingsScreen(app, menu="formatting"))
        await pilot.pause()
        assert isinstance(app.screen, SettingsScreen)
        mode_select = app.screen.query_one("#repo-format-mode", Select)
        mode_select.value = "native"
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.session.repo_formatter_mode == "native"
        assert await pilot.click("#repo-format-revoke")
        await pilot.pause()
        assert not app.session.trusted_formatter_fingerprints()
