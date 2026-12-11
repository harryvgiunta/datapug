"""Phase 2 tests: Project-Wide Search & Reviewed Replace + Companion File Editing & UI-vs-AI boundary."""
from __future__ import annotations

from pathlib import Path

import pytest
from textual.widgets import Button, Input, OptionList, Static, Switch, TextArea

from datapug.ai.dbt_run_fix import DbtRunFixContext, RunFixRequest
from datapug.ai.dbt_yaml import DbtYamlTools
from datapug.dbt import DbtError
from datapug.dbt_files import DbtFiles
from datapug.dbt_index import DbtIndex
from datapug.project_search import apply_project_replace, search_project
from datapug.tui.app import DataPugApp
from datapug.tui.editor_tools import FindBar, ProjectSearchScreen
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_native_tui import async_test


# ---------------------------------------------------------------------------
# Phase 2B: Companion Configuration Editing & UI-vs-AI Strict Separation
# ---------------------------------------------------------------------------

def test_companion_files_editable_in_ui_but_excluded_from_ai_and_secrets_blocked(tmp_path):
    root = project(tmp_path)
    allowed_companions = [
        ".sqlfluff",
        ".sqlfluffignore",
        "pyproject.toml",
        "requirements.txt",
        "requirements-dev.txt",
        "scripts/deploy.sh",
        "scripts/check.ps1",
        "config/lint.json",
        ".github/workflows/ci.yml",
        ".github/workflows/release.yaml",
    ]
    for rel in allowed_companions:
        put(root, rel, "# companion content\n" if not rel.endswith(".json") else '{"ok": true}\n')

    core_dbt = [
        "models/orders.sql",
        "models/schema.yml",
    ]
    put(root, "models/orders.sql", "select 1 as id\n")
    put(root, "models/schema.yml", "version: 2\nmodels:\n  - name: orders\n")

    blocked = [
        "profiles.yml",
        "profiles.yaml",
        ".env",
        ".env.local",
        ".npmrc",
        "certs/server.pem",
        "certs/private.key",
        "config/service-account.json",
        "config/db_credentials.json",
        "scripts/secret_tokens.sh",
        "target/compiled.sql",
        "dbt_packages/pkg/models/x.sql",
        "logs/dbt.log",
        ".github/CODEOWNERS",
        ".github/other/hidden.yml",
        ".ssh/config",
    ]
    for rel in blocked:
        put(root, rel, "do-not-expose\n")

    files = DbtFiles(root)
    listed = set(files.paths())
    ai_listed = set(files.ai_paths())

    for rel in allowed_companions:
        assert files.editable_path(rel).is_file(), rel
        assert rel in listed, rel
        assert files.is_companion_path(rel), rel
        assert not files.is_ai_readable(rel), rel
        assert rel not in ai_listed, rel

    for rel in core_dbt:
        assert rel in listed and rel in ai_listed
        assert files.is_ai_readable(rel) and not files.is_companion_path(rel)

    for rel in blocked:
        with pytest.raises(DbtError):
            files.editable_path(rel)
        assert rel not in listed and rel not in ai_listed

    # DbtIndex must not treat .github/workflows/ci.yml as dbt YAML.
    index = DbtIndex(files, {})
    assert ".github/workflows/ci.yml" not in index.properties_paths

    # DbtYamlTools must exclude .github/workflows/*.yml from listing and refuse reading it.
    yaml_tools = DbtYamlTools(str(root), lambda p, rel: p.read(rel, missing=True), (), None)
    yaml_list = yaml_tools.call("list_dbt_yaml", {})
    assert "models/schema.yml" in yaml_list["paths"]
    assert ".github/workflows/ci.yml" not in yaml_list["paths"]
    with pytest.raises(DbtError, match="Companion"):
        yaml_tools.call("read_dbt_yaml", {"path": ".github/workflows/ci.yml"})

    # DbtRunFixContext must exclude companion files from listing and reading.
    with pytest.raises(DbtError, match="Companion"):
        DbtRunFixContext._canonical_path(files, ".github/workflows/ci.yml")


def test_core_dbt_models_with_token_name_not_blocked(tmp_path):
    root = project(tmp_path)
    put(root, "models/auth_tokens.sql", "select 1 as token_id\n")
    files = DbtFiles(root)
    assert files.editable_path("models/auth_tokens.sql").is_file()
    assert files.is_ai_readable("models/auth_tokens.sql")


@async_test
async def test_tui_companion_file_opens_for_editing_but_refused_in_ai_context(tmp_path):
    root = project(tmp_path)
    put(root, ".sqlfluff", "[sqlfluff]\ndialect = postgres\n")
    put(root, ".github/workflows/ci.yml", "name: CI\non: [push]\n")
    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=root))
    async with app.run_test(size=(120, 38)) as pilot:
        app.open_dbt_file(str(root), ".sqlfluff")
        await app.workers.wait_for_complete()
        assert "[sqlfluff]" in app.editor.text
        target = app.ai_panel.snapshot()
        with pytest.raises(DbtError, match="excluded from AI context"):
            app.dbt_ai_context(target, ask_user=None, save_guard=None, user_request="edit this")


# ---------------------------------------------------------------------------
# Phase 2A: Project-Wide Search & Reviewed Cross-File Replace
# ---------------------------------------------------------------------------

def test_project_search_regex_glob_and_conflict_checked_replace(tmp_path):
    root = project(tmp_path)
    f1 = put(root, "models/a.sql", "select old_col_1, OLD_COL_2 from t\n")
    f2 = put(root, "models/b.sql", "select old_col_9 from t\n")
    f3 = put(root, ".sqlfluff", "# old_col_3 comment\n")
    put(root, ".dbtignore", "models/ignored.sql\n")
    put(root, "models/ignored.sql", "select old_col_99\n")

    # Regex case-insensitive search across dbt + companion files, respecting .dbtignore.
    plan = search_project(root, r"old_col_(\d+)", replacement=r"new_col_\1", regex=True, case_sensitive=False)
    paths = [entry.path for entry in plan.files]
    assert paths == [".sqlfluff", "models/a.sql", "models/b.sql"]
    assert plan.total_matches == 4

    # Invalid regex fails cleanly.
    with pytest.raises(DbtError, match="Invalid regular expression"):
        search_project(root, "[unclosed", regex=True)

    # Glob filter narrows scope.
    sql_only = search_project(root, r"old_col_(\d+)", regex=True, include_glob="*.sql")
    assert [entry.path for entry in sql_only.files] == ["models/a.sql", "models/b.sql"]

    # Dirty or locked files are refused on apply.
    with pytest.raises(DbtError, match="dirty open draft"):
        apply_project_replace(plan, ["models/a.sql"], dirty_paths={"models/a.sql"})
    with pytest.raises(DbtError, match="Unlock AI Review"):
        apply_project_replace(plan, ["models/a.sql"], locked_paths={"models/a.sql": "AI Review"})

    # Apply selectively to models/a.sql and .sqlfluff; models/b.sql remains untouched.
    saved = apply_project_replace(plan, ["models/a.sql", ".sqlfluff"])
    assert set(saved) == {"models/a.sql", ".sqlfluff"}
    assert f1.read_text(encoding="utf-8") == "select new_col_1, new_col_2 from t\n"
    assert f3.read_text(encoding="utf-8") == "# new_col_3 comment\n"
    assert f2.read_text(encoding="utf-8") == "select old_col_9 from t\n"

    # Revision conflict check: external disk modification after plan blocks stale replace!
    f2.write_text("select old_col_9, extra from t\n", encoding="utf-8")
    with pytest.raises(DbtError, match="changed on disk"):
        apply_project_replace(plan, ["models/b.sql"])


@async_test
async def test_tui_find_bar_regex_lock_and_project_replace_workflow(tmp_path):
    root = project(tmp_path)
    m1 = put(root, "models/one.sql", "select legacy_id from raw_a\n")
    m2 = put(root, "models/two.sql", "select legacy_id from raw_b\n")

    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=root))
    async with app.run_test(size=(130, 44)) as pilot:
        app.open_dbt_file(str(root), "models/one.sql")
        # Wait for open/diff/impact/git workers and timers to settle before applying a
        # synthetic diff lock, otherwise an in-flight overlay refresh clears it to "".
        dc = app.diff_controller
        for _ in range(40):
            await pilot.pause(0.05)
            await app.workers.wait_for_complete()
            if (dc._draft_timer is None and not dc._draft_busy and not dc._draft_pending
                    and dc._impact_timer is None and not dc._impact_busy and not dc._impact_pending
                    and not app.git_badge._reading and not app.git_badge._pending):
                break
        await pilot.pause()

        # Verify FindBar respects diff_lock_reason (cannot replace locked buffer).
        app.editor.set_diff_lock("Locked in AI Review")
        await pilot.press("ctrl+f")
        bar = app.query_one(FindBar)
        assert bar.display
        assert not bar.query_one("#find-replacement").display
        await pilot.press("escape")
        app.editor.set_diff_lock("")

        # Verify FindBar regex toggle + jump to ProjectSearchScreen.
        await pilot.press("ctrl+f")
        bar.query_one("#find-query", Input).value = "legacy_id"
        bar.query_one("#find-replacement", Input).value = "modern_id"
        await pilot.pause()
        assert await pilot.click("#find-project")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert isinstance(app.screen, ProjectSearchScreen)

        # Preview Replace, uncheck models/two.sql, Apply to models/one.sql only.
        assert await pilot.click("#psearch-preview-replace")
        await app.workers.wait_for_complete()
        await pilot.pause()
        listing = app.screen.query_one("#psearch-files", OptionList)
        assert listing.option_count == 2
        # Uncheck second file (models/two.sql).
        listing.highlighted = 1
        await pilot.pause()
        assert await pilot.click("#psearch-toggle")
        await pilot.pause()
        assert await pilot.click("#psearch-apply")
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert m1.read_text(encoding="utf-8") == "select modern_id from raw_a\n"
        assert m2.read_text(encoding="utf-8") == "select legacy_id from raw_b\n"
        # Active clean editor reconciled automatically!
        assert app.editor.text == "select modern_id from raw_a\n"


def test_task_definition_companions_editable_creatable_manually_but_blocked_for_ai(tmp_path):
    from datapug.dbt_create import create_project_file

    root = project(tmp_path)
    files = DbtFiles(root)
    manual_companions = [
        "Makefile",
        "justfile",
        ".justfile",
        ".pre-commit-config.yaml",
        ".datapug.toml",
        ".sqlfluff",
        ".gitignore",
        ".dbtignore",
        ".env.example",
        ".github/workflows/dbt-ci.yml",
    ]

    # AI/default path (allow_companions=False) must refuse creating companion/task files.
    for rel in manual_companions:
        with pytest.raises(DbtError):
            create_project_file(files, rel, "# blocked\n", model=False)

    # Manual UI creation (allow_companions=True) succeeds and stays strictly outside AI context.
    for rel in manual_companions:
        created, saved = create_project_file(files, rel, "# created\n", model=False, allow_companions=True)
        assert created == rel and saved.text == "# created\n"
        assert files.is_companion_path(rel)
        assert not files.is_ai_readable(rel)

    listed = set(files.paths())
    ai_listed = set(files.ai_paths())
    index = DbtIndex(files, {})
    for rel in manual_companions:
        assert rel in listed
        assert rel not in ai_listed
        assert rel not in index.properties_paths

    # Secrets and arbitrary hidden files stay refused even with allow_companions=True.
    for forbidden in (
        ".env",
        ".env.local",
        ".git/config",
        ".github/CODEOWNERS",
        "profiles.yml",
        "models/.hidden.sql",
        "config/db_credentials.json",
    ):
        with pytest.raises(DbtError):
            create_project_file(files, forbidden, "nope\n", model=False, allow_companions=True)


@async_test
async def test_indirect_companion_to_ai_bypass_blocked_when_model_paths_is_dot(tmp_path):
    """model-paths: ['.'] must never let companion YAML become model properties or leak into AI context."""
    root = tmp_path / "proj"
    root.mkdir()
    put(root, "dbt_project.yml", "name: demo\nversion: '1.0'\nmodel-paths: ['.']\n")
    put(root, "orders.sql", "select 1 as id\n")
    # Companion YAML files deliberately containing a dbt-like `models:` entry for `orders`.
    put(root, ".pre-commit-config.yaml", "models:\n  - name: orders\n    description: SECRET_PRECOMMIT_MARKER\n")
    put(root, ".github/workflows/ci.yml", "models:\n  - name: orders\n    description: SECRET_WORKFLOW_MARKER\n")

    files = DbtFiles(root)
    # project.model() must ignore companion YAML on disk AND in dirty drafts.
    resolved = files.model("orders.sql", {
        ".pre-commit-config.yaml": "models:\n  - name: orders\n    description: DRAFT_MARKER\n",
        ".github/workflows/ci.yml": "models:\n  - name: orders\n    description: DRAFT_WF_MARKER\n",
    })
    assert resolved is not None
    assert resolved.properties == "orders.yml"
    assert not files.is_companion_path(resolved.properties)

    # Full TUI dbt_ai_context() with an open dirty companion YAML tab alongside orders.sql.
    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=root))
    async with app.run_test(size=(120, 38)) as pilot:
        app.open_dbt_file(str(root), ".github/workflows/ci.yml")
        await app.workers.wait_for_complete()
        app.editor.text = "models:\n  - name: orders\n    description: DIRTY_COMPANION_TEXT\n"
        await pilot.pause()

        app.open_dbt_file(str(root), "orders.sql")
        await app.workers.wait_for_complete()
        target = app.ai_panel.snapshot()
        ctx = app.dbt_ai_context(target, ask_user=None, save_guard=None, user_request="describe orders")
        assert ".github/workflows/ci.yml" not in ctx.yaml._draft_paths
        assert ".pre-commit-config.yaml" not in ctx.yaml._draft_paths
        assert ".github/workflows/ci.yml" not in ctx.workflow._draft_paths
        listed_yaml = ctx.yaml.call("list_dbt_yaml", {})["paths"]
        assert ".github/workflows/ci.yml" not in listed_yaml
        assert ".pre-commit-config.yaml" not in listed_yaml
        prompt_text = ctx.system_prompt()
        for secret_marker in ("SECRET_PRECOMMIT_MARKER", "SECRET_WORKFLOW_MARKER", "DIRTY_COMPANION_TEXT"):
            assert secret_marker not in prompt_text
            assert ctx.properties is None or secret_marker not in ctx.properties.text
        with pytest.raises(DbtError, match="excluded from AI context"):
            ctx._naming_reader(files, ".github/workflows/ci.yml")
        with pytest.raises(DbtError, match="excluded from AI context"):
            ctx._naming_reader(files, ".pre-commit-config.yaml")


def test_nested_github_gitignore_rules_are_honored(tmp_path):
    from datapug.dbt_ignore import DbtIgnore

    root = project(tmp_path)
    put(root, ".github/.gitignore", "workflows/local-only.yml\n")
    put(root, ".github/workflows/.gitignore", "scratch-*.yaml\n")
    put(root, ".github/workflows/ci.yml", "name: CI\n# findme_token\n")
    put(root, ".github/workflows/local-only.yml", "name: Local\n# findme_token\n")
    put(root, ".github/workflows/scratch-dev.yaml", "name: Scratch\n# findme_token\n")

    files = DbtFiles(root)
    ignored = DbtIgnore(files)
    assert not ignored.match_file(".github/workflows/ci.yml")
    assert ignored.match_file(".github/workflows/local-only.yml")
    assert ignored.match_file(".github/workflows/scratch-dev.yaml")

    plan = search_project(root, "findme_token")
    found = [entry.path for entry in plan.files]
    assert found == [".github/workflows/ci.yml"]

