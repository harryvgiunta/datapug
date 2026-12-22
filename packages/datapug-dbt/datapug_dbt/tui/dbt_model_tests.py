"""Dead-simple, human-readable test review modal for the open dbt model."""
from __future__ import annotations

from typing import TYPE_CHECKING

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Input, OptionList, Select, Static, TextArea
from textual.widgets.option_list import Option

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_lineage import LineageGraph, node_dbt_selector
from datapug_dbt.dbt_model_tests import (
    ModelTestDetail,
    ModelTestInventory,
    collect_model_tests,
    format_test_detail,
)
from datapug_dbt.dbt_run import prepare_dbt_run
from .dbt import DbtDialog
from datapug.tui.editing import DraftTextArea

if TYPE_CHECKING:
    from datapug.tui.app import DataPugApp

_STATUS_BADGES: dict[str, tuple[str, str]] = {
    "pass": ("[PASS]", "bold green"),
    "fail": ("[FAIL]", "bold red"),
    "error": ("[ERR] ", "bold red"),
    "warn": ("[WARN]", "bold yellow"),
    "stale": ("[STALE]", "dim"),
}


class ModelTestsScreen(DbtDialog):
    """Clean, non-YAML overview of every test configured for a dbt model."""

    AUTO_FOCUS = "#model-tests-list"
    DEFAULT_CSS = """
    ModelTestsScreen .dbt-dialog { width: 108; height: 90%; padding: 1 2; }
    ModelTestsScreen #model-tests-title { text-style: bold; margin-bottom: 0; }
    ModelTestsScreen #model-tests-coverage { color: $text-muted; margin-bottom: 1; }
    ModelTestsScreen #model-tests-filters { height: auto; margin-bottom: 1; }
    ModelTestsScreen #model-tests-category { width: 28; margin-right: 1; }
    ModelTestsScreen #model-tests-search { width: 1fr; }
    ModelTestsScreen #model-tests-body { height: 1fr; min-height: 8; }
    ModelTestsScreen #model-tests-list { width: 48; height: 1fr; margin-right: 1; }
    ModelTestsScreen #model-tests-detail { width: 1fr; height: 1fr; margin-top: 0; }
    ModelTestsScreen #dbt-message { margin-bottom: 0; }
    """

    def __init__(self, inventory: ModelTestInventory, *, can_run: bool = True) -> None:
        super().__init__()
        self.inventory = inventory
        self.can_run = can_run
        self._filtered: tuple[ModelTestDetail, ...] = ()

    def compose(self) -> ComposeResult:
        counts = {cat: sum(1 for t in self.inventory.tests if t.category == cat)
                  for cat in ("column", "model", "singular", "unit")}
        total = len(self.inventory.tests)
        breakdown = " · ".join(
            f"{counts[cat]} {label}"
            for cat, label in (("column", "column"), ("model", "model"), ("singular", "singular"), ("unit", "unit"))
            if counts[cat]
        )
        title = f"Model Tests · {self.inventory.model_name}  ({total} test{'s' if total != 1 else ''}" + (
            f": {breakdown})" if breakdown else ")"
        )

        if self.inventory.columns:
            tested = len(self.inventory.columns) - len(self.inventory.untested_columns)
            if self.inventory.untested_columns:
                preview = ", ".join(self.inventory.untested_columns[:6])
                if len(self.inventory.untested_columns) > 6:
                    preview += f" (+{len(self.inventory.untested_columns) - 6} more)"
                coverage = f"Columns with tests: {tested} / {len(self.inventory.columns)}  ·  Untested: {preview}"
            else:
                coverage = f"Columns with tests: {tested} / {len(self.inventory.columns)}  ·  All known columns tested"
        elif total == 0:
            coverage = "No tests are attached to this model yet. Use the buttons below to add one."
        else:
            coverage = f"Model file: {self.inventory.model_path}"

        category_options = [
            (f"All ({total})", ""),
            (f"Column ({counts['column']})", "column"),
            (f"Model ({counts['model']})", "model"),
            (f"Singular SQL ({counts['singular']})", "singular"),
            (f"Unit ({counts['unit']})", "unit"),
        ]

        with Vertical(classes="dbt-dialog"):
            yield Static(title, id="model-tests-title", markup=False)
            yield Static(coverage, id="model-tests-coverage", markup=False)
            with Horizontal(id="model-tests-filters"):
                yield Select(category_options, value="", allow_blank=False, id="model-tests-category", compact=True)
                yield Input(placeholder="Filter by column, type, or name…", id="model-tests-search", compact=True)
            with Horizontal(id="model-tests-body"):
                listing = OptionList(id="model-tests-list", markup=False)
                listing.border_title = "Tests"
                yield listing
                detail = DraftTextArea("", read_only=True, soft_wrap=True, id="model-tests-detail")
                detail.border_title = "Details"
                yield detail
            yield Static("", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Run All Tests", id="model-tests-run-all", variant="primary", compact=True,
                             disabled=not (self.can_run and total))
                yield Button("Run Selected", id="model-tests-run-one", compact=True, disabled=True)
                yield Button("Open Source", id="model-tests-open", compact=True, disabled=True)
                yield Button("Add Column Test…", id="model-tests-add-col", compact=True)
                yield Button("Add Singular Test…", id="model-tests-add-sql", compact=True)
                yield Button("Add Unit Test…", id="model-tests-add-unit", compact=True)
                yield Button("Investigate", id="model-tests-investigate", variant="warning", compact=True)
                yield Button("Close", id="dbt-close", compact=True)

    def on_mount(self) -> None:
        self._refresh_list()

    def _selected_test(self) -> ModelTestDetail | None:
        listing = self.query_one("#model-tests-list", OptionList)
        idx = listing.highlighted
        if idx is None or not 0 <= idx < len(self._filtered):
            return None
        return self._filtered[idx]

    def _format_option(self, test: ModelTestDetail) -> Text:
        text = Text()
        if test.status in _STATUS_BADGES:
            badge, style = _STATUS_BADGES[test.status]
            text.append(badge + " ", style=style)
        else:
            text.append("• ", style="dim")
        if test.category == "column":
            text.append(test.column, style="bold")
            text.append(" · ", style="dim")
            text.append(test.name)
        else:
            tag = {"model": "model", "singular": "sql", "unit": "unit"}.get(test.category, test.category)
            text.append(f"[{tag}] ", style="dim")
            text.append(test.name, style="bold")
        if test.owner_version:
            text.append(f" ({test.owner_version})", style="dim")
        if test.severity and test.severity.casefold() != "error":
            text.append(f" [{test.severity}]", style="yellow")
        if test.summary:
            text.append("\n  " + test.summary, style="dim")
        return text

    def _refresh_list(self) -> None:
        category = str(self.query_one("#model-tests-category", Select).value or "")
        needle = self.query_one("#model-tests-search", Input).value.casefold().strip()
        items = []
        for test in self.inventory.tests:
            if category and test.category != category:
                continue
            if needle:
                haystack = " ".join((
                    test.column, test.name, test.test_type, test.summary,
                    test.description, test.category, test.path, " ".join(test.tags),
                )).casefold()
                if needle not in haystack:
                    continue
            items.append(test)
        self._filtered = tuple(items)
        listing = self.query_one("#model-tests-list", OptionList)
        listing.clear_options()
        for idx, test in enumerate(self._filtered):
            listing.add_option(Option(self._format_option(test), id=f"t-{idx}"))
        if listing.option_count:
            listing.highlighted = 0
            self._show_detail(self._filtered[0])
        else:
            empty = (
                "No tests match the active filter."
                if self.inventory.tests
                else "This model has no tests yet.\n\nUse 'Add Column Test…', 'Add Singular Test…', or 'Add Unit Test…' below."
            )
            self.query_one("#model-tests-detail", TextArea).load_text(empty)
            self._sync_buttons()

    def _show_detail(self, test: ModelTestDetail) -> None:
        self.query_one("#model-tests-detail", TextArea).load_text(format_test_detail(test))
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        test = self._selected_test()
        self.query_one("#model-tests-open", Button).disabled = test is None or not test.path
        self.query_one("#model-tests-run-one", Button).disabled = test is None or not self.can_run
        invest = self.query_one("#model-tests-investigate", Button)
        invest.display = bool(test is not None and test.can_investigate and test.run_id and test.run_node_id)
        invest.disabled = not invest.display

    @on(Select.Changed, "#model-tests-category")
    @on(Input.Changed, "#model-tests-search")
    def _filter_changed(self) -> None:
        self._refresh_list()

    @on(OptionList.OptionHighlighted, "#model-tests-list")
    def _highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        if 0 <= event.option_index < len(self._filtered):
            self._show_detail(self._filtered[event.option_index])

    @on(OptionList.OptionSelected, "#model-tests-list")
    def _selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if 0 <= event.option_index < len(self._filtered):
            test = self._filtered[event.option_index]
            if test.path:
                self.dismiss(("open", test))

    @on(Button.Pressed, "#model-tests-open")
    def _open_source(self) -> None:
        if (test := self._selected_test()) is not None and test.path:
            self.dismiss(("open", test))

    @on(Button.Pressed, "#model-tests-run-all")
    def _run_all(self) -> None:
        self.dismiss(("run-all", None))

    @on(Button.Pressed, "#model-tests-run-one")
    def _run_one(self) -> None:
        if (test := self._selected_test()) is not None:
            self.dismiss(("run-one", test))

    @on(Button.Pressed, "#model-tests-add-col")
    def _add_col(self) -> None:
        test = self._selected_test()
        col = (test.column if test is not None and test.column
               else (self.inventory.untested_columns[0] if self.inventory.untested_columns else ""))
        self.dismiss(("add-col", col))

    @on(Button.Pressed, "#model-tests-add-sql")
    def _add_sql(self) -> None:
        self.dismiss(("add-sql", None))

    @on(Button.Pressed, "#model-tests-add-unit")
    def _add_unit(self) -> None:
        self.dismiss(("add-unit", None))

    @on(Button.Pressed, "#model-tests-investigate")
    def _investigate(self) -> None:
        if (test := self._selected_test()) is not None and test.can_investigate:
            self.dismiss(("investigate", test))


def _run_single_test(ide: DataPugApp, home: str, test: ModelTestDetail) -> None:
    if test.category == "unit":
        if test.path:
            from .dbt_unit_tests import review_unit_test_node
            review_unit_test_node(ide, home, test.path, test.row)
        else:
            ide._set_status("This external unit test has no local definition to run.")
        return
    index = ide._current_dbt_index(home)
    if index is None:
        ide._set_status("Open or refresh the dbt project before running this test.")
        return
    graph = LineageGraph(index, {}, ())
    selector = node_dbt_selector(graph, test.key)
    if not selector:
        ide._set_status("Could not determine a dbt selector for this test.")
        return
    if ide._navigation_busy("Run dbt test") or ide.runs.busy:
        ide._set_status("Wait for the current run to finish before starting a test.")
        return
    settings = ide.session.dbt_target_settings(home)
    runtime = ide.session.dbt_runtime_path
    ide._launch_dbt(
        lambda vars_override: prepare_dbt_run(
            home, "", "", settings, "test",
            vars_override=vars_override, select=selector, runtime_path=runtime,
        ),
        label=f"Test · {test.name}",
    )


def open_model_tests(ide: DataPugApp, *, path: str | None = None) -> None:
    """Open the clean Model Tests viewer for the active (or specified) dbt model."""
    if ide._modal_open() or ide.function_mode or not ide.session.dbt_enabled:
        return
    home = ide.session.dbt_project_dir
    if not home or ide._dbt_home != home:
        ide._set_status("Open a dbt project to review model tests.")
        return
    model_path = path or (ide._dbt_file["path"] if ide._dbt_file and ide._dbt_file["project_dir"] == home else "")
    if not model_path or not ide.is_dbt_model(model_path):
        ide._set_status("Open a dbt model file to view its tests.")
        return
    try:
        index = ide._current_dbt_index(home)
    except (DbtError, OSError) as exc:
        ide._set_status(str(exc) or "Could not index dbt project tests.")
        return
    if index is None:
        ide._set_status("Could not index dbt project tests.")
        return

    analyzed_cols: tuple[str, ...] = ()
    if (ide.dbt_authoring.current and ide._dbt_file is not None
            and ide._dbt_file["path"] == model_path):
        analyzed_cols = tuple(c.column.name for c in ide.dbt_authoring._feedback.analysis.columns)

    inventory = collect_model_tests(
        index,
        model_path,
        analyzed_columns=analyzed_cols,
        runs=ide.runs.records,
        can_investigate=ide.runs.can_investigate,
        dirty_paths=ide.lineage.dirty_paths(home),
    )

    origin = (ide._workspace_key, ide.session.source, home, model_path)
    can_run = not ide.session.busy and not ide.runs.busy

    def done(result: tuple | None) -> None:
        if result is None or origin != (ide._workspace_key, ide.session.source, ide.session.dbt_project_dir, model_path):
            return
        action, payload = result
        if action == "open" and isinstance(payload, ModelTestDetail) and payload.path:
            ide.open_dbt_file(home, payload.path, row=payload.row)
        elif action == "run-all":
            ide._run_dbt_model("test")
        elif action == "run-one" and isinstance(payload, ModelTestDetail):
            _run_single_test(ide, home, payload)
        elif action == "add-col":
            ide.action_add_column_test(path=model_path, column=str(payload or ""))
        elif action == "add-sql":
            ide.action_create_dbt_test(path=model_path)
        elif action == "add-unit":
            ide.action_create_dbt_unit_test(path=model_path)
        elif action == "investigate" and isinstance(payload, ModelTestDetail):
            if payload.run_id and payload.run_node_id:
                ide._investigate_run_node(payload.run_id, payload.run_node_id)

    ide.palette.close()
    ide.push_screen(ModelTestsScreen(inventory, can_run=can_run), done)
