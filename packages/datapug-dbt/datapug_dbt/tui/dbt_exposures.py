"""First-class Exposure Create/Edit/Rename/Delete and Filter/Manage modals."""
from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

from textual import on
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Input, OptionList, Select, Static, TextArea
from textual.widgets.option_list import Option

from datapug_dbt.dbt import DbtError
from datapug_dbt.dbt_exposures import (
    ExposurePlan,
    ExposureSpec,
    apply_exposure_plan,
    available_exposure_dependencies,
    filter_exposures,
    plan_create_or_edit_exposure,
    plan_delete_exposure,
    validate_index_exposures,
)
from datapug_dbt.dbt_files import DbtFiles
from datapug_dbt.dbt_index import EXPOSURE_MATURITIES, EXPOSURE_TYPES, DbtExposure, DbtIndex
from .dbt import DbtDialog
from datapug.tui.editing import DraftTextArea

if TYPE_CHECKING:
    from datapug.tui.app import DataPugApp


def _same_project_path(root: Path, left: str, right: str) -> bool:
    """Return True when two project-relative paths identify the same file on this OS/volume."""
    if left == right:
        return True
    p_left = root / left
    p_right = root / right
    if os.path.normcase(os.path.normpath(str(p_left))) == os.path.normcase(os.path.normpath(str(p_right))):
        return True
    try:
        if p_left.samefile(p_right):
            return True
    except OSError:
        pass
    # On case-insensitive POSIX volumes (e.g. default macOS APFS), non-existent drafts
    # cannot be compared via samefile(); probe the project's dbt_project.yml instead.
    if os.path.normpath(left).casefold() == os.path.normpath(right).casefold():
        try:
            return (root / "dbt_project.yml").samefile(root / "DBT_PROJECT.YML")
        except OSError:
            return False
    return False


class ExposureEditorScreen(DbtDialog):
    """Create, edit, rename, or delete a dbt exposure with exact dependency picker and reviewed YAML diff."""

    AUTO_FOCUS = "#exp-name"
    DEFAULT_CSS = """
    ExposureEditorScreen .dbt-dialog { width: 100; height: 92%; padding: 1 2; }
    ExposureEditorScreen #exp-form { height: 1fr; }
    ExposureEditorScreen .exp-row { height: auto; margin-bottom: 0; }
    ExposureEditorScreen .exp-row Input, ExposureEditorScreen .exp-row Select { width: 1fr; margin-right: 1; }
    ExposureEditorScreen #exp-deps { height: 5; margin-bottom: 1; }
    ExposureEditorScreen #exp-review { height: 1fr; display: none; }
    ExposureEditorScreen #exp-diff { height: 1fr; min-height: 6; margin-top: 0; }
    ExposureEditorScreen #dbt-message { margin-bottom: 0; }
    """

    def __init__(
        self,
        ide: DataPugApp,
        home: str,
        index: DbtIndex | None,
        *,
        existing: DbtExposure | None = None,
        preselected_deps: tuple[str, ...] = (),
    ) -> None:
        super().__init__()
        self.ide = ide
        self.home = home
        self.workspace = ide._workspace_key
        self.source = ide.session.source
        self.index = index
        self.existing = existing
        self._deps: list[str] = list(existing.depends_on if existing is not None else preselected_deps)
        self._dep_choices = available_exposure_dependencies(index) if index is not None else ()
        self._plan: ExposurePlan | None = None

    def compose(self) -> ComposeResult:
        exp = self.existing
        title = f"Edit Exposure · {exp.name}" if exp is not None else "Create Exposure"
        with Vertical(classes="dbt-dialog"):
            yield Static(title, markup=False)
            with VerticalScroll(id="exp-form"):
                with Horizontal(classes="exp-row"):
                    yield Input(value=exp.name if exp else "", placeholder="Exposure name (snake_case)", id="exp-name", compact=True)
                    yield Input(value=exp.label if exp else "", placeholder="Human label (optional)", id="exp-label", compact=True)
                with Horizontal(classes="exp-row"):
                    yield Select(
                        [(t.title(), t) for t in sorted(EXPOSURE_TYPES)],
                        value=(exp.type.lower() if exp and exp.type.lower() in EXPOSURE_TYPES else "dashboard"),
                        allow_blank=False,
                        id="exp-type",
                        compact=True,
                    )
                    yield Select(
                        [("Maturity (optional)", ""), *((m.title(), m) for m in ("high", "medium", "low"))],
                        value=(exp.maturity.lower() if exp and exp.maturity.lower() in EXPOSURE_MATURITIES else ""),
                        allow_blank=False,
                        id="exp-maturity",
                        compact=True,
                    )
                with Horizontal(classes="exp-row"):
                    yield Input(value=exp.owner.name if exp else "", placeholder="Owner name", id="exp-owner-name", compact=True)
                    yield Input(value=exp.owner.email if exp else "", placeholder="Owner email", id="exp-owner-email", compact=True)
                with Horizontal(classes="exp-row"):
                    yield Input(value=exp.url if exp else "", placeholder="Dashboard / app URL (https://...)", id="exp-url", compact=True)
                    yield Input(value=", ".join(exp.tags) if exp else "", placeholder="Tags (comma-separated)", id="exp-tags", compact=True)
                yield Input(value=exp.description if exp else "", placeholder="Description (optional)", id="exp-description", compact=True)
                yield Input(
                    value=exp.path if (exp and exp.path) else "models/exposures.yml",
                    placeholder="Target YAML file (e.g. models/exposures.yml)",
                    id="exp-path",
                    disabled=exp is not None,
                    compact=True,
                )
                with Horizontal(classes="exp-row"):
                    yield Select(
                        [(label, expr) for label, expr, _ in self._dep_choices],
                        prompt="Pick exact model / source / seed / snapshot / metric…",
                        allow_blank=True,
                        id="exp-dep-picker",
                        compact=True,
                    )
                    yield Button("Add dep", id="exp-add-dep", compact=True)
                    yield Button("Remove dep", id="exp-remove-dep", compact=True)
                deps = OptionList(id="exp-deps", markup=False)
                deps.border_title = "depends_on"
                yield deps
            with Vertical(id="exp-review"):
                yield Static("", id="exp-review-summary", markup=False)
                yield DraftTextArea("", read_only=True, soft_wrap=False, id="exp-diff")
            yield Static("", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("Preview YAML", id="exp-preview", variant="primary", compact=True)
                if exp is not None and exp.path:
                    yield Button("Delete Exposure…", id="exp-delete", variant="error", compact=True)
                yield Button("Back", id="exp-back", compact=True)
                yield Button("Apply", id="exp-apply", variant="primary", compact=True)
                yield Button("Close", id="dbt-close", compact=True)

    def on_mount(self) -> None:
        self._refresh_deps()
        self._set_review(False)

    def _same_site(self) -> bool:
        ide = self.ide
        return (
            self.is_mounted
            and ide.screen is self
            and not ide._closing
            and ide.session.dbt_enabled
            and ide.session.source is self.source
            and ide._workspace_key == self.workspace == ide.session.source_key()
            and self.home == ide.session.dbt_project_dir
        )

    def _set_review(self, review: bool) -> None:
        self.query_one("#exp-form").display = not review
        self.query_one("#exp-review").display = review
        self.query_one("#exp-preview").display = not review
        self.query_one("#exp-back").display = review
        self.query_one("#exp-apply").display = review
        try:
            self.query_one("#exp-delete").display = not review
        except Exception:
            pass

    def _refresh_deps(self) -> None:
        listing = self.query_one("#exp-deps", OptionList)
        listing.clear_options()
        for expr in self._deps:
            listing.add_option(Option(expr, id=expr))
        if listing.option_count:
            listing.highlighted = 0

    @on(Button.Pressed, "#exp-add-dep")
    def _add_dep(self) -> None:
        picker = self.query_one("#exp-dep-picker", Select)
        value = picker.value
        if not isinstance(value, str) or not value:
            self._message("Select a dependency from the picker first.")
            return
        if value not in self._deps:
            self._deps.append(value)
            self._refresh_deps()
            self._message(f"Added {value}.")

    @on(Button.Pressed, "#exp-remove-dep")
    def _remove_dep(self) -> None:
        listing = self.query_one("#exp-deps", OptionList)
        idx = listing.highlighted
        if idx is None or not 0 <= idx < len(self._deps):
            return
        removed = self._deps.pop(idx)
        self._refresh_deps()
        self._message(f"Removed {removed}.")

    def _collect_spec(self) -> ExposureSpec:
        raw_tags = self.query_one("#exp-tags", Input).value
        tags = tuple(t.strip() for t in raw_tags.split(",") if t.strip())
        return ExposureSpec(
            name=self.query_one("#exp-name", Input).value.strip(),
            label=self.query_one("#exp-label", Input).value.strip(),
            type=str(self.query_one("#exp-type", Select).value),
            maturity=str(self.query_one("#exp-maturity", Select).value or ""),
            owner_name=self.query_one("#exp-owner-name", Input).value.strip(),
            owner_email=self.query_one("#exp-owner-email", Input).value.strip(),
            url=self.query_one("#exp-url", Input).value.strip(),
            description=self.query_one("#exp-description", Input).value.strip(),
            depends_on=tuple(self._deps),
            tags=tags,
        )

    def _show_plan(self, plan: ExposurePlan) -> None:
        self._plan = plan
        lines = [f"Action: {plan.action.upper()} exposure {plan.exposure_name!r} in {plan.path}"]
        for note in plan.impact_notes:
            lines.append(f"Impact: {note}")
        for issue in plan.issues:
            lines.append(f"[{issue.severity.upper()}] {issue.field}: {issue.message}")
        self.query_one("#exp-review-summary", Static).update("\n".join(lines))
        self.query_one("#exp-diff", TextArea).load_text(plan.diff() or "No text changes.")
        self.query_one("#exp-apply", Button).disabled = plan.has_errors
        self._set_review(True)
        self._message(
            "Fix validation errors before applying." if plan.has_errors
            else "Review the YAML diff and click Apply to write."
        )

    def _check_not_dirty(self, target_path: str) -> None:
        root = Path(self.home)
        dirty = self.ide._dbt_rename_dirty(self.home)
        for dirty_path in sorted(dirty):
            if _same_project_path(root, target_path, dirty_path):
                raise DbtError(
                    f"{dirty_path} has unsaved editor edits. Save or reload it before modifying exposures."
                )

    @on(Button.Pressed, "#exp-preview")
    def _preview(self) -> None:
        if not self._same_site():
            return
        try:
            project = DbtFiles(self.home)
            spec = self._collect_spec()
            target_path = self.query_one("#exp-path", Input).value.strip() or "models/exposures.yml"
            plan = plan_create_or_edit_exposure(project, self.index, spec, path=target_path, existing=self.existing)
            self._check_not_dirty(plan.path)
        except (DbtError, OSError) as exc:
            self._message(str(exc) if isinstance(exc, DbtError) else "Could not plan exposure YAML.")
            return
        self._show_plan(plan)

    @on(Button.Pressed, "#exp-delete")
    def _preview_delete(self) -> None:
        if not self._same_site() or self.existing is None:
            return
        try:
            project = DbtFiles(self.home)
            plan = plan_delete_exposure(project, self.index, self.existing)
            self._check_not_dirty(plan.path)
        except (DbtError, OSError) as exc:
            self._message(str(exc) if isinstance(exc, DbtError) else "Could not plan exposure deletion.")
            return
        self._show_plan(plan)

    @on(Button.Pressed, "#exp-back")
    def _back(self) -> None:
        self._plan = None
        self._set_review(False)
        self._message("")

    @on(Button.Pressed, "#exp-apply")
    def _apply(self) -> None:
        plan = self._plan
        if plan is None or plan.has_errors or not self._same_site():
            return
        try:
            self._check_not_dirty(plan.path)
            project = DbtFiles(self.home)
            with self.ide.session.guard_dbt_files(self.home, plan.path):
                saved = apply_exposure_plan(project, plan)
            verb_past = {"create": "Created", "edit": "Updated", "rename": "Renamed", "delete": "Deleted"}[plan.action]
            status = f"{verb_past} exposure {plan.exposure_name} in {plan.path}."
            self.ide._finish_dbt_paths(self.home, {Path(p): (p, f) for p, f in saved.items()}, status)
            self.dismiss((plan.action, plan.path, plan.exposure_name))
        except (DbtError, OSError, ValueError) as exc:
            self._message(str(exc) if isinstance(exc, DbtError) else "Could not write exposure YAML.")


class ExposuresManagerScreen(DbtDialog):
    """Browse, validate, filter, edit, and run upstream builds/tests for dbt exposures."""

    AUTO_FOCUS = "#exps-list"
    DEFAULT_CSS = """
    ExposuresManagerScreen .dbt-dialog { width: 106; height: 92%; padding: 1 2; }
    ExposuresManagerScreen .exps-filters { height: auto; margin-bottom: 1; }
    ExposuresManagerScreen .exps-filters Input, ExposuresManagerScreen .exps-filters Select { width: 1fr; margin-right: 1; }
    ExposuresManagerScreen #exps-body { height: 1fr; min-height: 8; }
    ExposuresManagerScreen #exps-list { width: 44; height: 1fr; margin-right: 1; }
    ExposuresManagerScreen #exps-detail { width: 1fr; height: 1fr; margin-top: 0; }
    ExposuresManagerScreen #dbt-message { margin-bottom: 0; }
    """

    def __init__(self, ide: DataPugApp, home: str, index: DbtIndex) -> None:
        super().__init__()
        self.ide = ide
        self.home = home
        self.index = index
        self._issues = validate_index_exposures(index)
        self._filtered: tuple[DbtExposure, ...] = ()

    def compose(self) -> ComposeResult:
        up_options = [("All upstream", "")]
        for _, _, res in available_exposure_dependencies(self.index):
            up_options.append((res.label, res.key))
        with Vertical(classes="dbt-dialog"):
            yield Static(f"dbt Exposures ({len(self.index.exposures)})", markup=False)
            with Horizontal(classes="exps-filters"):
                yield Input(placeholder="Filter owner…", id="exps-owner", compact=True)
                yield Select(
                    [("All maturities", ""), ("High", "high"), ("Medium", "medium"), ("Low", "low")],
                    value="",
                    allow_blank=False,
                    id="exps-maturity",
                    compact=True,
                )
                yield Input(placeholder="Filter tag…", id="exps-tag", compact=True)
                yield Select(up_options, value="", allow_blank=False, id="exps-upstream", compact=True)
            with Horizontal(id="exps-body"):
                listing = OptionList(id="exps-list", markup=False)
                listing.border_title = "Exposures"
                yield listing
                yield DraftTextArea("", read_only=True, soft_wrap=True, id="exps-detail")
            yield Static("", id="dbt-message", markup=False)
            with Horizontal(classes="dbt-buttons"):
                yield Button("New Exposure…", id="exps-new", variant="primary", compact=True)
                yield Button("Edit / Delete…", id="exps-edit", compact=True)
                yield Button("Open YAML", id="exps-open", compact=True)
                yield Button("Build Upstream", id="exps-build-up", variant="success", compact=True)
                yield Button("Test Upstream", id="exps-test-up", compact=True)
                yield Button("Close", id="dbt-close", compact=True)

    def on_mount(self) -> None:
        self._refresh_list()

    def _selected_exposure(self) -> DbtExposure | None:
        listing = self.query_one("#exps-list", OptionList)
        idx = listing.highlighted
        if idx is None or not 0 <= idx < len(self._filtered):
            return None
        return self._filtered[idx]

    def _refresh_list(self) -> None:
        owner = self.query_one("#exps-owner", Input).value
        maturity = str(self.query_one("#exps-maturity", Select).value or "")
        tag = self.query_one("#exps-tag", Input).value
        upstream = str(self.query_one("#exps-upstream", Select).value or "")
        self._filtered = filter_exposures(self.index, owner=owner, maturity=maturity, tag=tag, upstream_key=upstream)
        listing = self.query_one("#exps-list", OptionList)
        listing.clear_options()
        for exp in self._filtered:
            issues = self._issues.get(exp.key, ())
            badge = "[ERR]" if any(i.severity == "error" for i in issues) else (
                "[WARN]" if issues else "[OK]"
            )
            label = f"{badge} {exp.name} · {exp.type or '?'}"
            if exp.maturity:
                label += f" ({exp.maturity})"
            listing.add_option(Option(label, id=exp.key))
        if listing.option_count:
            listing.highlighted = 0
            self._show_detail(self._filtered[0])
        else:
            self.query_one("#exps-detail", TextArea).load_text("No exposures match the active filters.")
            self._sync_buttons()

    def _show_detail(self, exp: DbtExposure) -> None:
        lines = [
            f"Name: {exp.name}",
            f"Label: {exp.label or '—'}",
            f"Type: {exp.type or 'MISSING'}   Maturity: {exp.maturity or '—'}",
            f"Owner: {exp.owner.name or '—'} <{exp.owner.email or '—'}>",
            f"URL: {exp.url or '—'}",
            f"Tags: {', '.join(exp.tags) if exp.tags else '—'}",
            f"File: {exp.path or '(manifest/package)'}",
            "",
            f"Description: {exp.description or '—'}",
            "",
            f"depends_on ({len(exp.depends_on)}):",
            *(f"  - {dep}" for dep in exp.depends_on),
        ]
        issues = self._issues.get(exp.key, ())
        if issues:
            lines.extend(["", "Validation:"])
            lines.extend(f"  [{i.severity.upper()}] {i.field}: {i.message}" for i in issues)
        self.query_one("#exps-detail", TextArea).load_text("\n".join(lines))
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        exp = self._selected_exposure()
        self.query_one("#exps-edit", Button).disabled = exp is None or not exp.path
        self.query_one("#exps-open", Button).disabled = exp is None or not exp.path
        self.query_one("#exps-build-up", Button).disabled = exp is None
        self.query_one("#exps-test-up", Button).disabled = exp is None

    @on(Input.Changed, "#exps-owner, #exps-tag")
    @on(Select.Changed, "#exps-maturity, #exps-upstream")
    def _filter_changed(self) -> None:
        self._refresh_list()

    @on(OptionList.OptionHighlighted, "#exps-list")
    def _highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        if 0 <= event.option_index < len(self._filtered):
            self._show_detail(self._filtered[event.option_index])

    @on(Button.Pressed, "#exps-new")
    def _new(self) -> None:
        self.dismiss(("new", ""))

    @on(Button.Pressed, "#exps-edit")
    def _edit(self) -> None:
        if exp := self._selected_exposure():
            self.dismiss(("edit", exp.key))

    @on(Button.Pressed, "#exps-open")
    def _open_yaml(self) -> None:
        if exp := self._selected_exposure():
            self.dismiss(("open", exp.key))

    @on(Button.Pressed, "#exps-build-up")
    def _build_up(self) -> None:
        if exp := self._selected_exposure():
            self.dismiss(("build-upstream", exp.key))

    @on(Button.Pressed, "#exps-test-up")
    def _test_up(self) -> None:
        if exp := self._selected_exposure():
            self.dismiss(("test-upstream", exp.key))
