"""Self-contained verification suite for the standalone datapug-dbt package."""
from __future__ import annotations

import asyncio
from importlib import metadata
from pathlib import Path

from datapug.ai.tasks import list_skills, load_skill
from datapug.extensions import (
    API_VERSION,
    ENTRY_POINT_GROUP,
    get_dbt_extension,
    get_registry,
    set_extensions_disabled,
)
from datapug.sql import SchemaContext
from datapug.tui.app import DataPugApp
from datapug.tui.session import Session

from datapug_dbt import DBT_AI_SKILLS, DbtExtension
from datapug_dbt.dbt_analysis import analyze_file
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_lineage import LineageGraph
from datapug_dbt.tui.dbt_authoring import DbtAuthoring


def _make_project(root: Path) -> Path:
    (root / "models").mkdir(parents=True)
    (root / "dbt_project.yml").write_text(
        "name: shop\nversion: '1.0'\nconfig-version: 2\nprofile: shop\nmodel-paths: ['models']\n",
        encoding="utf-8",
    )
    (root / "models" / "stg_orders.sql").write_text(
        "SELECT 1 AS order_id, 42 AS amount\n",
        encoding="utf-8",
    )
    (root / "models" / "orders.sql").write_text(
        "SELECT order_id, amount FROM {{ ref('stg_orders') }}\n",
        encoding="utf-8",
    )
    return root


def test_entry_point_registration_and_assets():
    set_extensions_disabled(False)
    eps = [ep for ep in metadata.entry_points(group=ENTRY_POINT_GROUP) if ep.name == "dbt"]
    assert len(eps) == 1
    assert eps[0].load() is DbtExtension

    reg = get_registry()
    ext = get_dbt_extension()
    assert isinstance(ext, DbtExtension)
    assert ext.info.api_version == API_VERSION
    assert any(path.name == "dbt.tcss" and path.is_file() for path in reg.css_paths())

    for skill_name in DBT_AI_SKILLS:
        skill = load_skill(skill_name)
        assert skill is not None and skill.body, f"Failed to load packaged skill {skill_name}"
    assert set(DBT_AI_SKILLS).issubset({s.name for s in list_skills()})


def test_offline_dbt_index_analysis_and_lineage(tmp_path):
    project_root = _make_project(tmp_path / "shop")
    files = DbtFiles(project_root)
    index = DbtIndex(files, {}, dialect="postgres")
    model_sql = files.read("models/orders.sql").text
    analysis = analyze_file(index, "models/orders.sql", model_sql, "postgres", SchemaContext())
    assert not analysis.diagnostics
    assert [col.column.name for col in analysis.columns] == ["order_id", "amount"]

    orders_key = index.for_path("models/orders.sql")[0].key
    stg_key = index.for_path("models/stg_orders.sql")[0].key
    graph = LineageGraph(index, {orders_key: analysis}, (orders_key,))
    assert stg_key in graph.index.upstream[orders_key]


def test_tui_mounts_dbt_extension_widgets(tmp_path):
    set_extensions_disabled(False)
    project_root = _make_project(tmp_path / "shop")

    async def scenario() -> None:
        session = Session(data_dir=tmp_path / "state", dbt_root=project_root)
        assert session.dbt_enabled
        app = DataPugApp(session=session)
        async with app.run_test(size=(130, 38)) as pilot:
            await pilot.pause()
            assert isinstance(app.dbt_authoring, DbtAuthoring)
            assert len(app.query("#dbt-explorer")) == 1
            assert len(app.query("#runs-panel")) == 1
            assert len(app.query("#lineage-canvas")) == 1
            assert len(app.query("#yaml-form")) == 1

    asyncio.run(scenario())
