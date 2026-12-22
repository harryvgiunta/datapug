"""Tests for Lineage Impact Overlay, Column/Source Diffs, and dbt Build Selector Generator."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess

from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug_dbt.dbt_selector import SelectorScope, generate_dbt_build_plan
from datapug.diff_state import DiffStateManager
from datapug_dbt.lineage_diff import NodeDiffStatus, analyze_lineage_diff


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, check=True, text=True
    ).stdout


def _make_dbt_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "main")
    _git(root, "config", "core.autocrlf", "false")
    (root / "dbt_project.yml").write_text(
        "name: shop\nversion: 1.0\nconfig-version: 2\nmodel-paths: [models]\n"
        "seed-paths: [seeds]\nsnapshot-paths: [snapshots]\nmacro-paths: [macros]\ntest-paths: [tests]\n",
        encoding="utf-8",
    )
    (root / "models" / "staging").mkdir(parents=True)
    (root / "models" / "marts").mkdir(parents=True)
    (root / "seeds").mkdir()
    (root / "snapshots").mkdir()
    (root / "macros").mkdir()

    (root / "models" / "staging" / "sources.yml").write_text(
        "version: 2\n"
        "sources:\n"
        "  - name: raw\n"
        "    schema: raw_data\n"
        "    loaded_at_field: _loaded_at\n"
        "    tables:\n"
        "      - name: orders\n"
        "        identifier: raw_orders\n"
        "        columns:\n"
        "          - name: order_id\n"
        "            data_type: integer\n"
        "            tests:\n"
        "              - not_null\n"
        "          - name: amount\n"
        "            data_type: numeric\n"
        "      - name: payments\n"
        "        identifier: raw_payments\n",
        encoding="utf-8",
    )
    (root / "models" / "staging" / "stg_orders.sql").write_text(
        "select\n  order_id,\n  amount,\n  legacy_flag\nfrom {{ source('raw', 'orders') }}\n",
        encoding="utf-8",
    )
    (root / "models" / "staging" / "stg_legacy.sql").write_text(
        "select 1 as old_id\n",
        encoding="utf-8",
    )
    (root / "models" / "staging" / "schema.yml").write_text(
        "version: 2\n"
        "models:\n"
        "  - name: stg_orders\n"
        "    description: Staging orders\n"
        "    columns:\n"
        "      - name: order_id\n"
        "        data_type: integer\n"
        "        description: Primary key\n"
        "        tests:\n"
        "          - not_null\n"
        "      - name: amount\n"
        "        data_type: numeric\n"
        "      - name: legacy_flag\n"
        "        data_type: boolean\n"
        "  - name: stg_legacy\n"
        "    description: Unchanged sibling model\n",
        encoding="utf-8",
    )
    (root / "models" / "marts" / "fct_revenue.sql").write_text(
        "select order_id, amount from {{ ref('stg_orders') }}\n",
        encoding="utf-8",
    )
    (root / "models" / "marts" / "fct_legacy_report.sql").write_text(
        "select old_id from {{ ref('stg_legacy') }}\n",
        encoding="utf-8",
    )
    (root / "models" / "marts" / "dim_rollup.sql").write_text(
        "select order_id from {{ ref('fct_revenue') }}\n",
        encoding="utf-8",
    )
    (root / "seeds" / "countries.csv").write_text("code,name\nUS,United States\n", encoding="utf-8")
    (root / "snapshots" / "orders_snap.sql").write_text(
        "{% snapshot orders_snap %}\nselect order_id from {{ ref('stg_orders') }}\n{% endsnapshot %}\n",
        encoding="utf-8",
    )
    (root / "macros" / "money.sql").write_text(
        "{% macro cents_to_dollars(col) %}{{ col }} / 100.0{% endmacro %}\n",
        encoding="utf-8",
    )
    _git(root, "add", ".")
    _git(root, "commit", "-m", "initial dbt project")
    return root


def test_branch_compare_lineage_impact_column_and_source_diffs(tmp_path):
    repo = _make_dbt_repo(tmp_path / "shop")
    cache = tmp_path / "cache"

    # Create PR branch with model edits, column removal/addition/type change/test change,
    # source change, deleted model, and new model.
    _git(repo, "checkout", "-b", "pr-impact")
    # 1) Modify stg_orders: drop legacy_flag (breaking!), add currency, change amount type & add unique test on order_id.
    (repo / "models" / "staging" / "stg_orders.sql").write_text(
        "select\n  order_id,\n  amount,\n  currency\nfrom {{ source('raw', 'orders') }}\n",
        encoding="utf-8",
    )
    (repo / "models" / "staging" / "schema.yml").write_text(
        "version: 2\n"
        "models:\n"
        "  - name: stg_orders\n"
        "    description: Staging orders\n"
        "    columns:\n"
        "      - name: order_id\n"
        "        data_type: integer\n"
        "        description: Primary key\n"
        "        tests:\n"
        "          - not_null\n"
        "          - unique\n"
        "      - name: amount\n"
        "        data_type: bigint\n"
        "      - name: currency\n"
        "        data_type: text\n"
        "  - name: stg_legacy\n"
        "    description: Unchanged sibling model\n",
        encoding="utf-8",
    )
    # 2) Modify source raw.payments identifier + freshness.
    (repo / "models" / "staging" / "sources.yml").write_text(
        "version: 2\n"
        "sources:\n"
        "  - name: raw\n"
        "    schema: raw_data\n"
        "    loaded_at_field: _loaded_at\n"
        "    tables:\n"
        "      - name: orders\n"
        "        identifier: raw_orders\n"
        "        columns:\n"
        "          - name: order_id\n"
        "            data_type: integer\n"
        "            tests:\n"
        "              - not_null\n"
        "          - name: amount\n"
        "            data_type: numeric\n"
        "      - name: payments\n"
        "        identifier: raw_payments_v2\n"
        "        freshness:\n"
        "          warn_after: {count: 12, period: hour}\n",
        encoding="utf-8",
    )
    # 3) Delete stg_legacy (fct_legacy_report still references it!).
    (repo / "models" / "staging" / "stg_legacy.sql").unlink()
    # 4) Add a brand-new model stg_payments.
    (repo / "models" / "staging" / "stg_payments.sql").write_text(
        "select 1 as payment_id from {{ source('raw', 'payments') }}\n",
        encoding="utf-8",
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "pr changes")

    # Switch back to main AND add a dirty local edit so we prove isolation!
    _git(repo, "checkout", "main")
    (repo / "seeds" / "countries.csv").write_text("code,name\nUS,USA\nCA,Canada\n", encoding="utf-8")

    index = DbtIndex(DbtFiles(repo), {}, include_artifact=False)
    state = DiffStateManager(repo, cache_dir=cache)
    state.enter_branch_compare("main", "pr-impact", three_dot=True)
    report = analyze_lineage_diff(state, index=index)

    # Verify visual impact statuses across lineage graph:
    by_name = {n.name: n for n in report.node_impacts.values()}
    assert by_name["stg_orders"].status == NodeDiffStatus.MODIFIED
    assert by_name["stg_payments"].status == NodeDiffStatus.ADDED
    assert by_name["stg_legacy"].status == NodeDiffStatus.DELETED
    # Transitive downstream models of stg_orders are marked DOWNSTREAM_IMPACTED!
    assert by_name["fct_revenue"].status == NodeDiffStatus.DOWNSTREAM_IMPACTED
    assert by_name["dim_rollup"].status == NodeDiffStatus.DOWNSTREAM_IMPACTED
    # Surviving consumer of deleted stg_legacy is marked DOWNSTREAM_IMPACTED!
    assert by_name["fct_legacy_report"].status == NodeDiffStatus.DOWNSTREAM_IMPACTED
    # Dirty local edit in countries.csv did NOT leak into BRANCH_COMPARE!
    assert "countries" not in by_name

    # Verify Column Table Diffs on stg_orders:
    col_diffs = {c.name: c for c in by_name["stg_orders"].column_diffs}
    # legacy_flag -> currency at ordinal position 2 (1-to-1 replacement -> renamed [BREAKING] or removed+added)
    assert any(c.breaking for c in col_diffs.values())
    assert col_diffs["amount"].status == "type_changed"
    assert col_diffs["amount"].old_type == "numeric" and col_diffs["amount"].new_type == "bigint"
    assert col_diffs["order_id"].status == "docs_or_tests_changed"
    assert "unique" in col_diffs["order_id"].added_tests

    # Verify Source Diffs on raw.payments:
    assert len(report.source_diffs) == 1
    sdiff = report.source_diffs[0]
    assert sdiff.source_name == "raw" and sdiff.table_name == "payments" and sdiff.status == "modified"
    changed_field_names = {f for f, _, _ in sdiff.changed_fields}
    assert "identifier" in changed_field_names and "freshness" in changed_field_names

    # Verify dbt build selector generator:
    plan = generate_dbt_build_plan(state, report=report, index=index, scope=SelectorScope.DOWNSTREAM)
    # Deleted model stg_legacy MUST NOT be in --select!
    assert "stg_legacy" not in plan.selectors and "stg_legacy+" not in plan.selectors
    assert "stg_legacy" in plan.excluded_deleted
    # Surviving downstream model referencing deleted stg_legacy IS selected!
    assert "fct_legacy_report+" in plan.selectors
    assert "stg_orders+" in plan.selectors
    assert "stg_payments+" in plan.selectors
    assert "source:raw.payments+" in plan.selectors
    assert plan.command.startswith("dbt build --select ")

    # Verify scopes + --defer --state:
    plan_changed = generate_dbt_build_plan(
        state, report=report, index=index, scope=SelectorScope.CHANGED_ONLY, defer=True, state_path="prod_artifacts"
    )
    assert "stg_orders" in plan_changed.selectors
    assert "source:raw.payments" in plan_changed.selectors
    assert "--defer --state prod_artifacts" in plan_changed.command

    plan_both = generate_dbt_build_plan(state, report=report, index=index, scope=SelectorScope.BOTH)
    assert "+stg_orders+" in plan_both.selectors
    assert "source:raw.payments+" in plan_both.selectors


def test_yaml_block_precision_deduplication_and_macro_warnings(tmp_path):
    repo = _make_dbt_repo(tmp_path / "shop")
    cache = tmp_path / "cache"

    # Edit ONLY stg_orders inside schema.yml (leave stg_legacy untouched),
    # AND edit both stg_orders.sql and downstream fct_revenue.sql (to test deduplication!),
    # AND edit macros/money.sql + dbt_project.yml + seeds/countries.csv.
    (repo / "models" / "staging" / "schema.yml").write_text(
        (repo / "models" / "staging" / "schema.yml")
        .read_text(encoding="utf-8")
        .replace("Staging orders", "Updated staging orders description"),
        encoding="utf-8",
    )
    (repo / "models" / "marts" / "fct_revenue.sql").write_text(
        "select order_id, {{ cents_to_dollars('amount') }} as amount from {{ ref('stg_orders') }}\n",
        encoding="utf-8",
    )
    (repo / "macros" / "money.sql").write_text(
        "{% macro cents_to_dollars(col) %}{{ col }} / 100.00{% endmacro %}\n",
        encoding="utf-8",
    )
    (repo / "seeds" / "countries.csv").write_text("code,name\nUS,United States\nGB,United Kingdom\n", encoding="utf-8")
    (repo / "snapshots" / "orders_snap.sql").write_text(
        "{% snapshot orders_snap %}\nselect order_id, amount from {{ ref('stg_orders') }}\n{% endsnapshot %}\n",
        encoding="utf-8",
    )

    index = DbtIndex(DbtFiles(repo), {}, include_artifact=False)
    state = DiffStateManager(repo, cache_dir=cache)
    state.refresh()
    report = analyze_lineage_diff(state, index=index)
    plan = generate_dbt_build_plan(state, report=report, index=index, scope=SelectorScope.DOWNSTREAM)

    # stg_legacy was untouched in schema.yml -> MUST NOT be selected!
    assert "stg_legacy+" not in plan.selectors and "stg_legacy" not in plan.selectors
    # stg_orders+ covers downstream fct_revenue+ and orders_snap+ -> deduplicated!
    assert "stg_orders+" in plan.selectors
    assert "fct_revenue+" not in plan.selectors
    assert "fct_revenue+" in plan.pruned_redundant
    assert "countries+" in plan.selectors
    # Macro warning produced with resolved caller!
    assert any("cents_to_dollars" in w and "fct_revenue" in w for w in plan.warnings)


def test_source_level_config_change_emits_group_selector_and_propagates_impact(tmp_path):
    repo = _make_dbt_repo(tmp_path / "shop")
    cache = tmp_path / "cache"

    # Change source-level schema on raw (not just a single table).
    (repo / "models" / "staging" / "sources.yml").write_text(
        (repo / "models" / "staging" / "sources.yml")
        .read_text(encoding="utf-8")
        .replace("schema: raw_data", "schema: raw_prod"),
        encoding="utf-8",
    )

    index = DbtIndex(DbtFiles(repo), {}, include_artifact=False)
    state = DiffStateManager(repo, cache_dir=cache)
    state.refresh()
    report = analyze_lineage_diff(state, index=index)
    by_name = {n.name: n for n in report.node_impacts.values()}
    assert by_name["orders"].status == NodeDiffStatus.MODIFIED
    assert by_name["stg_orders"].status == NodeDiffStatus.DOWNSTREAM_IMPACTED
    assert by_name["fct_revenue"].status == NodeDiffStatus.DOWNSTREAM_IMPACTED
    assert by_name["dim_rollup"].status == NodeDiffStatus.DOWNSTREAM_IMPACTED

    plan = generate_dbt_build_plan(state, report=report, index=index, scope=SelectorScope.DOWNSTREAM)
    assert "source:raw+" in plan.selectors
    assert "source:raw.orders+" not in plan.selectors


def test_global_config_and_uncalled_macro_warn_and_suggest_full_build(tmp_path):
    repo = _make_dbt_repo(tmp_path / "shop")
    cache = tmp_path / "cache"
    (repo / "macros" / "money.sql").write_text(
        "{% macro cents_to_dollars(col) %}{{ col }} / 100.000{% endmacro %}\n",
        encoding="utf-8",
    )
    (repo / "dbt_project.yml").write_text(
        (repo / "dbt_project.yml").read_text(encoding="utf-8") + "vars:\n  currency: USD\n",
        encoding="utf-8",
    )
    index = DbtIndex(DbtFiles(repo), {}, include_artifact=False)
    state = DiffStateManager(repo, cache_dir=cache)
    state.refresh()
    plan = generate_dbt_build_plan(state, index=index, state_path="prod_state", defer=True)
    assert plan.suggest_full_build
    assert any("cents_to_dollars" in w for w in plan.warnings)
    assert any("dbt_project.yml" in w for w in plan.warnings)
    assert "state:modified+" in plan.selectors
    assert "--defer --state prod_state" in plan.command

