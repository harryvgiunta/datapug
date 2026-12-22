"""Architecture boundary and entry-point contract tests for datapug core vs datapug-dbt."""
from __future__ import annotations

import ast
import asyncio
from importlib import metadata
from pathlib import Path

from datapug.ai.tasks import CORE_SKILLS, list_skills
from datapug.extensions import (
    API_VERSION,
    ENTRY_POINT_GROUP,
    dbt_extension_installed,
    get_dbt_extension,
    get_registry,
    set_extensions_disabled,
)
from datapug.storage import WorkspaceStore
from datapug.tui.app import DataPugApp
from datapug.tui.problems import ProblemsPanel
from datapug.tui.session import Session
from datapug.tui.sql_authoring import SqlAuthoring


def test_core_package_has_zero_dbt_jinja_or_ruamel_imports():
    """Core datapug must remain cleanly installable without datapug-dbt, Jinja2, ruamel.yaml, or dbt-core."""
    root = Path(__file__).resolve().parents[1] / "datapug"
    forbidden_roots = {"datapug_dbt", "jinja2", "ruamel", "dbt"}
    violations: list[tuple[str, int, str]] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in forbidden_roots:
                        violations.append((path.relative_to(root).as_posix(), node.lineno, alias.name))
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.split(".")[0] in forbidden_roots:
                    violations.append((path.relative_to(root).as_posix(), node.lineno, node.module))
    assert not violations, f"Core datapug imported forbidden packages: {violations}"


def test_core_only_mode_runs_native_sql_diagnostics_and_preserves_saved_dbt_state(tmp_path, parquet_source):
    """When extensions are disabled (or datapug-dbt is uninstalled), core IDE stays fully functional and lossless."""
    data_dir = tmp_path / "state"
    # Pre-seed a workspace.json containing saved dbt fields to verify core-only startup preserves them losslessly.
    store = WorkspaceStore(data_dir / "workspace.json")
    doc = dict(store.document)
    key = parquet_source.id
    sw = dict(doc["source_workspaces"])
    sw[key] = {
        "document_id": "",
        "function_draft": None,
        "active_view": "workspace",
        "dbt_project_dir": str(tmp_path / "saved-dbt-project"),
        "dbt_enabled": True,
    }
    doc["source_workspaces"] = sw
    store.save(doc)

    set_extensions_disabled(True)
    try:
        assert not dbt_extension_installed()
        assert get_dbt_extension() is None
        assert tuple(s.name for s in list_skills()) == CORE_SKILLS

        async def scenario() -> None:
            session = Session(sources={parquet_source.id: parquet_source}, data_dir=data_dir)
            assert not session.dbt_enabled
            app = DataPugApp(session=session)
            async with app.run_test(size=(120, 36)) as pilot:
                await pilot.pause()
                assert type(app.dbt_authoring) is SqlAuthoring
                assert len(app.query("#dbt-explorer")) == 0
                assert len(app.query("#runs-panel")) == 0
                assert len(app.query("#lineage-canvas")) == 0
                assert len(app.query("#yaml-form")) == 0
                assert len(app.query(ProblemsPanel)) == 1

                # Native SQL live diagnostics work offline without dbt-analysis/Jinja2
                app.editor.load_text("SELECT 1 FROM")
                await pilot.pause(0.5)
                assert app.dbt_authoring.current
                assert len(app.dbt_authoring._feedback.analysis.diagnostics) >= 1

                # Native SQL execution works against Parquet/DuckDB
                app.editor.load_text("SELECT id, label FROM data ORDER BY id")
                await pilot.pause(0.4)
                outcome = session.run("SELECT id, label FROM data ORDER BY id")
                assert outcome.ok
                assert outcome.rows == [[1, "alpha"], [2, "beta"], [3, None]]

                # Core UI surfaces stay responsive without dbt widgets
                app.action_dbt_problems()
                await pilot.pause()
                app.action_new_query()
                await pilot.pause()

        asyncio.run(scenario())

        # Verify saved dbt workspace metadata was NOT wiped when core-only mode saved workspace state.
        reloaded = WorkspaceStore(data_dir / "workspace.json").document
        assert reloaded["source_workspaces"][key]["dbt_project_dir"] == str(tmp_path / "saved-dbt-project")
        assert reloaded["source_workspaces"][key]["dbt_enabled"] is True
    finally:
        set_extensions_disabled(False)


def test_entry_point_discovers_official_dbt_extension_when_installed():
    """In the workspace environment, datapug-dbt auto-registers via importlib.metadata entry points."""
    set_extensions_disabled(False)
    eps = list(metadata.entry_points(group=ENTRY_POINT_GROUP))
    assert any(ep.name == "dbt" and ep.value == "datapug_dbt:DbtExtension" for ep in eps)

    reg = get_registry()
    ext = get_dbt_extension()
    assert ext is not None, f"Extension load errors: {reg.load_errors}"
    assert ext.info.id == "dbt"
    assert ext.info.api_version == API_VERSION
    assert any(p.name == "dbt.tcss" and p.is_file() for p in reg.css_paths())
    skill_names = {s.name for s in list_skills()}
    assert set(CORE_SKILLS).issubset(skill_names)
    assert "dbt-model-authoring" in skill_names
    assert "dbt-test-authoring" in skill_names
