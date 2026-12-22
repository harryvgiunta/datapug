"""Phase 4 tests: First-Class Exposure Lifecycle (indexing, validation, filtering, reviewed YAML CRUD, upstream run)."""
from __future__ import annotations

import pytest
from textual.widgets import Button, Input, OptionList, Select, Static, TextArea

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_exposures import (
    ExposureSpec,
    apply_exposure_plan,
    available_exposure_dependencies,
    exposure_upstream_selector,
    filter_exposures,
    plan_create_or_edit_exposure,
    plan_delete_exposure,
    validate_exposure,
    validate_index_exposures,
)
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import DbtIndex
from datapug.tui.app import DataPugApp
from datapug_dbt.tui.dbt_exposures import ExposureEditorScreen, ExposuresManagerScreen
from datapug.tui.session import Session
from tests.test_dbt_exchange import project, put
from tests.test_native_tui import async_test


def _exposure_project(tmp_path):
    root = project(tmp_path)
    put(root, "models/stg_orders.sql", "select 1 as order_id\n")
    put(root, "models/fct_orders.sql", "select order_id from {{ ref('stg_orders') }}\n")
    put(
        root,
        "models/exposures.yml",
        "# Keep this header comment\n"
        "version: 2\n\n"
        "exposures:\n"
        "  - name: exec_dashboard\n"
        "    label: Executive KPIs\n"
        "    type: dashboard\n"
        "    maturity: high\n"
        "    url: https://bi.example.com/exec\n"
        "    description: Daily revenue and order KPIs\n"
        "    tags: [finance, daily]\n"
        "    owner:\n"
        "      name: Alice Analytics\n"
        "      email: alice@example.com\n"
        "    depends_on:\n"
        "      - ref('fct_orders')\n"
        "  - name: broken_notebook\n"
        "    type: notebook\n"
        "    maturity: low\n"
        "    depends_on:\n"
        "      - ref('missing_model')\n",
    )
    put(root, "selectors.yml", "selectors:\n  - name: exec\n    definition:\n      method: exposure\n      value: exec_dashboard\n# exposure:exec_dashboard\n")
    return root


def test_exposure_indexing_validation_filtering_and_upstream_selector(tmp_path):
    root = _exposure_project(tmp_path)
    files = DbtFiles(root)
    index = DbtIndex(files, {})

    assert len(index.exposures) == 2
    by_name = {exp.name: exp for exp in index.exposures.values()}

    exec_exp = by_name["exec_dashboard"]
    assert exec_exp.label == "Executive KPIs"
    assert exec_exp.type == "dashboard"
    assert exec_exp.maturity == "high"
    assert exec_exp.url == "https://bi.example.com/exec"
    assert exec_exp.description == "Daily revenue and order KPIs"
    assert exec_exp.owner.name == "Alice Analytics" and exec_exp.owner.email == "alice@example.com"
    assert exec_exp.tags == ("finance", "daily")
    assert exec_exp.depends_on == ("ref('fct_orders')",)
    assert len(exec_exp.resolved_depends_on) == 1
    assert exec_exp.unresolved_depends_on == ()

    broken_exp = by_name["broken_notebook"]
    assert broken_exp.unresolved_depends_on == ("ref('missing_model')",)

    # Validation checks missing owner & unresolved dependency cleanly.
    issues = validate_index_exposures(index)
    assert not any(i.severity == "error" for i in issues[exec_exp.key])
    broken_fields = {(i.field, i.severity) for i in issues[broken_exp.key]}
    assert ("owner", "error") in broken_fields
    assert ("depends_on", "error") in broken_fields

    # Filtering by owner, maturity, tag, and transitive upstream model!
    stg_key = next(k for k, r in index.resources.items() if r.name == "stg_orders")
    assert [e.name for e in filter_exposures(index, owner="alice")] == ["exec_dashboard"]
    assert [e.name for e in filter_exposures(index, maturity="low")] == ["broken_notebook"]
    assert [e.name for e in filter_exposures(index, tag="finance")] == ["exec_dashboard"]
    assert [e.name for e in filter_exposures(index, upstream_key=stg_key)] == ["exec_dashboard"]

    # Upstream selector includes transitive model files.
    selector, up_paths = exposure_upstream_selector(exec_exp, index)
    assert selector == "+exposure:exec_dashboard"
    assert set(up_paths) == {"models/fct_orders.sql", "models/stg_orders.sql"}


def test_exposure_reviewed_create_edit_rename_delete_yaml_lifecycle(tmp_path):
    root = _exposure_project(tmp_path)
    files = DbtFiles(root)
    index = DbtIndex(files, {})

    # 1. Create new exposure preserving existing header comment and siblings.
    create_spec = ExposureSpec(
        name="ops_alerting",
        label="Ops Alerts",
        type="application",
        maturity="medium",
        owner_name="Bob Ops",
        owner_email="bob@example.com",
        url="https://ops.example.com",
        description="Operational monitor",
        depends_on=("ref('stg_orders')",),
        tags=("ops",),
    )
    create_plan = plan_create_or_edit_exposure(files, index, create_spec, path="models/exposures.yml")
    assert create_plan.action == "create" and not create_plan.has_errors
    assert "+  - name: ops_alerting" in create_plan.diff()
    apply_exposure_plan(files, create_plan)

    content = (root / "models/exposures.yml").read_text(encoding="utf-8")
    assert "# Keep this header comment" in content
    assert "ops_alerting" in content and "exec_dashboard" in content

    # 2. Rename existing exposure surfaces selectors.yml impact note!
    index2 = DbtIndex(DbtFiles(root), {})
    exec_exp = next(e for e in index2.exposures.values() if e.name == "exec_dashboard")
    rename_spec = ExposureSpec(
        name="executive_kpis_v2",
        label=exec_exp.label,
        type=exec_exp.type,
        maturity=exec_exp.maturity,
        owner_name=exec_exp.owner.name,
        owner_email=exec_exp.owner.email,
        url=exec_exp.url,
        description=exec_exp.description,
        depends_on=exec_exp.depends_on,
        tags=exec_exp.tags,
    )
    rename_plan = plan_create_or_edit_exposure(DbtFiles(root), index2, rename_spec, existing=exec_exp)
    assert rename_plan.action == "rename"
    assert any("selectors.yml" in note for note in rename_plan.impact_notes)
    apply_exposure_plan(DbtFiles(root), rename_plan)

    # 3. Delete exposure removes only that entry cleanly and preserves siblings.
    index3 = DbtIndex(DbtFiles(root), {})
    ops_exp = next(e for e in index3.exposures.values() if e.name == "ops_alerting")
    del_plan = plan_delete_exposure(DbtFiles(root), index3, ops_exp)
    assert del_plan.action == "delete" and "-  - name: ops_alerting" in del_plan.diff()
    apply_exposure_plan(DbtFiles(root), del_plan)

    index4 = DbtIndex(DbtFiles(root), {})
    names = {e.name for e in index4.exposures.values()}
    assert names == {"executive_kpis_v2", "broken_notebook"}


@async_test
async def test_tui_create_and_manage_exposures_workflow(tmp_path):
    root = _exposure_project(tmp_path)
    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=root))
    async with app.run_test(size=(130, 44)) as pilot:
        app.open_dbt_file(str(root), "models/fct_orders.sql")
        await app.workers.wait_for_complete()

        # Open Create Exposure modal, fill metadata, add dependency from exact picker, preview & apply!
        app.action_dbt_new_exposure()
        await pilot.pause()
        assert isinstance(app.screen, ExposureEditorScreen)
        app.screen.query_one("#exp-name", Input).value = "weekly_revenue_app"
        app.screen.query_one("#exp-owner-name", Input).value = "Data Team"
        picker = app.screen.query_one("#exp-dep-picker", Select)
        picker.value = "ref('fct_orders')"
        assert await pilot.click("#exp-add-dep")
        assert await pilot.click("#exp-preview")
        await pilot.pause()
        diff_text = app.screen.query_one("#exp-diff", TextArea).text
        assert "+  - name: weekly_revenue_app" in diff_text
        assert await pilot.click("#exp-apply")
        await app.workers.wait_for_complete()
        await pilot.pause()

        # Verify created exposure appears in ExposuresManagerScreen and filters cleanly!
        app.action_dbt_exposures()
        await pilot.pause()
        assert isinstance(app.screen, ExposuresManagerScreen)
        app.screen.query_one("#exps-owner", Input).value = "Data Team"
        await pilot.pause()
        listing = app.screen.query_one("#exps-list", OptionList)
        assert listing.option_count == 1
        assert "weekly_revenue_app" in str(listing.get_option_at_index(0).prompt)
        await pilot.press("escape")


def test_exposure_edit_preserves_non_form_metadata_and_comments(tmp_path):
    root = project(tmp_path)
    put(root, "models/fct_orders.sql", "select 1 as order_id\n")
    put(
        root,
        "models/exposures.yml",
        "# Top-level header\n"
        "version: 2\n\n"
        "exposures:\n"
        "  - label: Executive KPIs\n"
        "    # Keep comment before meta\n"
        "    meta:\n"
        "      bi_tool: lightdash\n"
        "      slack_channel: '#rev-ops'\n"
        "    config:\n"
        "      enabled: true\n"
        "    name: exec_dashboard\n"
        "    type: dashboard\n"
        "    maturity: high\n"
        "    url: https://bi.example.com/exec\n"
        "    owner:\n"
        "      name: Alice\n"
        "      email: alice@example.com\n"
        "      team: analytics\n"
        "    depends_on:\n"
        "      - ref('fct_orders')\n",
    )
    files = DbtFiles(root)
    index = DbtIndex(files, {})
    exp = next(iter(index.exposures.values()))

    # Clear the FIRST key (label) and optional url, update description -> meta, config, owner.team, comments must survive!
    updated = ExposureSpec(
        name=exp.name,
        label="",
        type=exp.type,
        maturity=exp.maturity,
        owner_name="Alice Updated",
        owner_email=exp.owner.email,
        url="",
        description="Updated revenue KPIs",
        depends_on=exp.depends_on,
        tags=exp.tags,
    )
    plan = plan_create_or_edit_exposure(files, index, updated, existing=exp)
    assert not plan.has_errors
    apply_exposure_plan(files, plan)

    text = (root / "models/exposures.yml").read_text(encoding="utf-8")
    assert "# Top-level header" in text
    assert "# Keep comment before meta" in text
    assert "bi_tool: lightdash" in text
    assert "slack_channel: '#rev-ops'" in text
    assert "enabled: true" in text
    assert "team: analytics" in text
    assert "Updated revenue KPIs" in text
    assert "label:" not in text
    assert "url:" not in text

    # Also test clearing the first key with NO intervening comment (collapses cleanly onto `- meta:`).
    put(
        root,
        "models/exposures.yml",
        "version: 2\n"
        "exposures:\n"
        "  - label: Temporary Label\n"
        "    meta:\n"
        "      owner_id: 42\n"
        "    name: exec_dashboard\n"
        "    type: dashboard\n"
        "    owner:\n"
        "      name: Alice\n"
        "    depends_on:\n"
        "      - ref('fct_orders')\n",
    )
    files2 = DbtFiles(root)
    index2 = DbtIndex(files2, {})
    exp2 = next(iter(index2.exposures.values()))
    plan2 = plan_create_or_edit_exposure(
        files2,
        index2,
        ExposureSpec(
            name=exp2.name,
            label="",
            type=exp2.type,
            owner_name="Alice",
            depends_on=exp2.depends_on,
        ),
        existing=exp2,
    )
    apply_exposure_plan(files2, plan2)
    text2 = (root / "models/exposures.yml").read_text(encoding="utf-8")
    assert "  - meta:" in text2
    assert "owner_id: 42" in text2
    assert "label:" not in text2


def test_exposure_selector_references_detect_structured_yaml_without_comments(tmp_path):
    root = project(tmp_path)
    put(root, "models/fct_orders.sql", "select 1 as order_id\n")
    put(
        root,
        "models/exposures.yml",
        "version: 2\n"
        "exposures:\n"
        "  - name: exec_dashboard\n"
        "    type: dashboard\n"
        "    owner:\n"
        "      name: Alice\n"
        "    depends_on:\n"
        "      - ref('fct_orders')\n"
        "  - name: exec_dashboard_v2\n"
        "    type: dashboard\n"
        "    owner:\n"
        "      name: Alice\n"
        "    depends_on:\n"
        "      - ref('fct_orders')\n",
    )
    put(
        root,
        "selectors.yml",
        "# exposure:exec_dashboard should not trigger from a comment\n"
        "selectors:\n"
        "  - name: exec_direct\n"
        "    definition:\n"
        "      method: exposure\n"
        "      value: exec_dashboard\n"
        "  - name: exec_union\n"
        "    definition:\n"
        "      union:\n"
        "        - method: exposure\n"
        "          value: exec_dashboard\n"
        "        - +exposure:exec_dashboard\n"
        "        - method: exposure\n"
        "          value: exec_dashboard_v2\n",
    )
    files = DbtFiles(root)
    index = DbtIndex(files, {})
    exec_exp = next(e for e in index.exposures.values() if e.name == "exec_dashboard")

    rename_plan = plan_create_or_edit_exposure(
        files,
        index,
        ExposureSpec(
            name="exec_renamed",
            type=exec_exp.type,
            owner_name=exec_exp.owner.name,
            depends_on=exec_exp.depends_on,
        ),
        existing=exec_exp,
    )
    notes = " ".join(rename_plan.impact_notes)
    assert "selectors.yml:6" in notes
    assert "selectors.yml:11" in notes
    assert "selectors.yml:12" in notes
    assert "selectors.yml:1 " not in notes and "selectors.yml:1," not in notes
    assert "selectors.yml:14" not in notes

    del_plan = plan_delete_exposure(files, index, exec_exp)
    del_notes = " ".join(del_plan.impact_notes)
    assert "selectors.yml:6" in del_notes and "selectors.yml:11" in del_notes and "selectors.yml:12" in del_notes


def test_exposure_edit_append_and_delete_preserve_following_models_section(tmp_path):
    from datapug_dbt.dbt_exposures import dependency_expression
    from datapug_dbt.dbt_index import DbtResource

    root = project(tmp_path)
    put(root, "models/fct_orders.sql", "select 1 as order_id\n")
    shared_yaml = (
        "version: 2\n"
        "exposures:\n"
        "  - name: exec_dashboard\n"
        "    type: dashboard\n"
        "    owner:\n"
        "      name: Alice\n"
        "    depends_on:\n"
        "      - ref('fct_orders')\n"
        "models:\n"
        "  - name: fct_orders\n"
        "    description: Keep this models section intact\n"
    )
    put(root, "models/schema.yml", shared_yaml)
    files = DbtFiles(root)
    index = DbtIndex(files, {})
    exp = next(iter(index.exposures.values()))

    # 1. Edit final exposure's last field (depends_on) when `models:` follows immediately with zero blank lines.
    edit_plan = plan_create_or_edit_exposure(
        files,
        index,
        ExposureSpec(
            name=exp.name,
            type=exp.type,
            owner_name="Alice",
            description="Updated summary",
            depends_on=("ref('fct_orders')",),
        ),
        existing=exp,
    )
    apply_exposure_plan(files, edit_plan)
    after_edit = (root / "models/schema.yml").read_text(encoding="utf-8")
    assert "\nmodels:\n  - name: fct_orders\n" in after_edit
    assert "Keep this models section intact" in after_edit
    assert "Updated summary" in after_edit

    # 2. Append a second exposure before `models:`.
    files2 = DbtFiles(root)
    index2 = DbtIndex(files2, {})
    add_plan = plan_create_or_edit_exposure(
        files2,
        index2,
        ExposureSpec(
            name="second_app",
            type="application",
            owner_name="Bob",
            depends_on=("ref('fct_orders')",),
        ),
        path="models/schema.yml",
    )
    apply_exposure_plan(files2, add_plan)
    after_add = (root / "models/schema.yml").read_text(encoding="utf-8")
    assert "second_app" in after_add
    assert "\nmodels:\n  - name: fct_orders\n" in after_add

    # 3. Delete both exposures -> `models:` still survives cleanly!
    for exp_name in ("second_app", "exec_dashboard"):
        f_cur = DbtFiles(root)
        i_cur = DbtIndex(f_cur, {})
        target_exp = next(e for e in i_cur.exposures.values() if e.name == exp_name)
        apply_exposure_plan(f_cur, plan_delete_exposure(f_cur, i_cur, target_exp))
    after_del = (root / "models/schema.yml").read_text(encoding="utf-8")
    assert "models:\n  - name: fct_orders\n" in after_del
    assert "Keep this models section intact" in after_del

    # 4. Cross-package metric dependency uses qualified metric('pkg', 'name').
    cross_metric = DbtResource(
        key="metric:ext:rev",
        kind="metric",
        name="revenue",
        package="finance_pkg",
        path="",
    )
    assert dependency_expression(cross_metric, "demo") == "metric('finance_pkg', 'revenue')"


@async_test
async def test_tui_exposure_refuses_dirty_target_yaml_draft(tmp_path):
    root = _exposure_project(tmp_path)
    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=root))
    async with app.run_test(size=(130, 44)) as pilot:
        app.open_dbt_file(str(root), "models/exposures.yml")
        await app.workers.wait_for_complete()
        # Simulate an unsaved editor draft on models/exposures.yml.
        app._dbt_file["revision"] = "0" * 64

        app.action_dbt_new_exposure()
        await pilot.pause()
        assert isinstance(app.screen, ExposureEditorScreen)
        app.screen.query_one("#exp-name", Input).value = "blocked_exp"
        app.screen.query_one("#exp-owner-name", Input).value = "Alice"
        assert await pilot.click("#exp-preview")
        await pilot.pause()
        msg = str(app.screen.query_one("#dbt-message", Static).content)
        assert "unsaved editor edits" in msg.lower()
        assert app.screen._plan is None
        await pilot.press("escape")


def test_exposure_same_project_path_respects_filesystem_case_semantics(tmp_path, monkeypatch):
    import os
    from pathlib import Path
    from datapug_dbt.tui.dbt_exposures import _same_project_path

    root = _exposure_project(tmp_path)
    assert _same_project_path(root, "models/exposures.yml", "models/exposures.yml") is True

    # Case-insensitive OS (Windows normcase behavior): matches even for differing case.
    monkeypatch.setattr(os.path, "normcase", str.lower)
    assert _same_project_path(root, "models/EXPOSURES.yml", "models/exposures.yml") is True
    assert _same_project_path(root, "models/NEW_FILE.yml", "models/new_file.yml") is True

    # Case-sensitive OS (POSIX ext4 behavior): distinct casing remains distinct.
    monkeypatch.setattr(os.path, "normcase", lambda p: p)
    monkeypatch.setattr(Path, "samefile", lambda self, other: False)
    assert _same_project_path(root, "models/EXPOSURES.yml", "models/exposures.yml") is False

    # Case-insensitive POSIX volume (e.g. default macOS APFS): samefile identifies same file.
    monkeypatch.setattr(
        Path,
        "samefile",
        lambda self, other: str(self).casefold() == str(other).casefold(),
    )
    assert _same_project_path(root, "models/EXPOSURES.yml", "models/exposures.yml") is True
    assert _same_project_path(root, "models/NEW_FILE.yml", "models/new_file.yml") is True


@async_test
async def test_tui_exposure_refuses_dirty_lowercase_draft_when_targeting_uppercase_alias(tmp_path, monkeypatch):
    import os

    root = _exposure_project(tmp_path)
    exp_file = root / "models/exposures.yml"
    disk_before = exp_file.read_text(encoding="utf-8")
    dirty_text = disk_before + "# unsaved editor edit\n"

    # Exercise the real filesystem check on Windows/macOS; on case-sensitive Linux also verify
    # the case-insensitive identity guard directly via normcase.
    try:
        naturally_case_insensitive = exp_file.samefile(root / "models/EXPOSURES.yml")
    except OSError:
        naturally_case_insensitive = False
    if not naturally_case_insensitive:
        monkeypatch.setattr(os.path, "normcase", str.lower)

    app = DataPugApp(Session(data_dir=tmp_path / "ws", dbt_root=root))
    async with app.run_test(size=(130, 44)) as pilot:
        app.open_dbt_file(str(root), "models/exposures.yml")
        await app.workers.wait_for_complete()
        await pilot.pause()
        # Retain a dirty lowercase-path draft (stale revision prevents idle autosave from clearing it).
        app._dbt_file["revision"] = "0" * 64
        app.editor.load_text(dirty_text)
        assert exp_file.read_text(encoding="utf-8") == disk_before

        # Preview targeting the same file with different casing must refuse without mutating disk or editor.
        app.action_dbt_new_exposure()
        await pilot.pause()
        assert isinstance(app.screen, ExposureEditorScreen)
        app.screen.query_one("#exp-name", Input).value = "blocked_case_exp"
        app.screen.query_one("#exp-owner-name", Input).value = "Alice"
        app.screen.query_one("#exp-path", Input).value = "models/EXPOSURES.yml"
        assert await pilot.click("#exp-preview")
        await pilot.pause()
        msg = str(app.screen.query_one("#dbt-message", Static).content)
        assert "unsaved editor edits" in msg.lower()
        assert app.screen._plan is None
        assert exp_file.read_text(encoding="utf-8") == disk_before
        assert app.editor.text == dirty_text
        await pilot.press("escape")
