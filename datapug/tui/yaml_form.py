"""Inline field editing over the workspace's current YAML draft."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, DataTable, Static

from datapug.yaml_form import YamlFormDocument, YamlFormError, YamlPath
from .yaml_fields import YamlFields
from .yaml_sheet import YamlSheet


def _resource(collection: YamlPath) -> str | None:
    match collection:
        case ("sources",):
            return "Source"
        case ("sources", int(), "tables"):
            return "Table"
        case ("models",):
            return "Model"
        case ("seeds",):
            return "Seed"
        case ("snapshots",):
            return "Snapshot"
        case ("sources", int(), "tables", int(), "columns") | ("models" | "seeds" | "snapshots", int(), "columns"):
            return "Column"
        case ("models", int(), "versions", int(), "columns"):
            return "Column"
    return None


@dataclass(frozen=True)
class _FieldEdit:
    document: YamlFormDocument
    path: YamlPath
    operation: str
    promote: YamlPath | None = None

    @property
    def resource(self) -> str | None:
        if self.operation in {"add_test", "edit_test"}:
            return "Test"
        if self.operation == "rename":
            return _resource(self.path[:-2])
        return _resource(self.path) if self.operation == "append_named" else None

    @property
    def adds_key(self) -> bool:
        return self.operation == "add" and (self.promote is not None or self.document.kind(self.path) == "mapping")

    @property
    def subject(self) -> str:
        return self.resource or ("Field" if self.adds_key else "Item")


class YamlForm(Vertical):
    """Browse, edit, and confirm removals without leaving the workspace screen."""

    BINDINGS = [Binding("a", "add_field", "Add field or item", show=False),
                Binding("t", "add_test", "Add test", show=False),
                Binding("c", "add_child", "Add named resource", show=False),
                Binding("f", "switch_sheet", "Tests / Fields", show=False),
                Binding("delete", "remove_field", "Remove field or item", show=False),
                Binding("y", "confirm_remove", "Confirm removal", show=False),
                Binding("escape", "keep_field", "Keep field", show=False)]
    DEFAULT_CSS = """
    YamlForm {
        display: none; height: 1fr;
        #yaml-sheet { height: 1fr; }
        .yaml-tools { height: 1; }
        .yaml-tools Button { width: auto; min-width: 0; margin-right: 1; padding: 0 1; }
        #yaml-hint { width: auto; margin-right: 1; color: $text-muted; }
        #yaml-tools.narrow Button { padding: 0; }
        #yaml-tools.narrow #yaml-hint { display: none; }
        #yaml-removal { display: none; }
        #yaml-remove-label { width: 1fr; text-overflow: ellipsis; text-wrap: nowrap; }
    }
    """

    def __init__(self, apply_edit: Callable[[str, str], bool], **kwargs) -> None:
        super().__init__(**kwargs)
        self._apply_edit = apply_edit
        self._document: YamlFormDocument | None = None
        self._filename = ""
        self._pending: _FieldEdit | None = None
        self.sheet = YamlSheet()

    @property
    def text(self) -> str:
        return self._document.text if self._document is not None else ""

    @property
    def dirty(self) -> bool:
        return self._pending is not None and self._pending.operation != "remove" and self.query_one(YamlFields).dirty

    def compose(self) -> ComposeResult:
        yield self.sheet
        yield YamlFields(id="yaml-fields")
        with Horizontal(id="yaml-tools", classes="yaml-tools"):
            yield Button(id="yaml-add", compact=True)
            yield Button(id="yaml-add-child", compact=True)
            yield Button("Remove (Del)", id="yaml-remove", compact=True)
            yield Button(id="yaml-switch", compact=True)
            yield Static("Enter edits", id="yaml-hint")
        with Horizontal(id="yaml-removal", classes="yaml-tools"):
            yield Static(id="yaml-remove-label", markup=False)
            yield Button("Remove (Y)", id="yaml-confirm", variant="error", compact=True)
            yield Button("Keep", id="yaml-keep", compact=True)

    def on_mount(self) -> None:
        self.sheet.show_document(self._document, self._filename)
        self._sync_tools()

    def open_document(self, text: str, filename: str, *, row: int = 0) -> None:
        doc = YamlFormDocument(text)
        self._filename = filename
        self._show_document(doc, selection=doc.path_at_line(row))

    def select_test_model(self, name: str, version: str) -> bool:
        """Match the exact owner in the open draft: several entries can share a YAML line."""
        doc = self._document
        if doc is None or not self.sheet.tests:
            return False
        owner: YamlPath = ()
        for group, key, value in (("models", "name", name), ("versions", "v", version)):
            if not value:
                break
            collection = (*owner, group)
            if collection not in doc.children(owner) or doc.kind(collection) != "list":
                return False
            for item in doc.children(collection):
                field = (*item, key)
                if field in doc.children(item) and doc.kind(field) in {"text", "integer"} and doc.value(field) == value:
                    owner = item
                    break
            else:
                return False
        self.sheet.select_path(owner)
        self._sync_tools()
        return True

    def refresh_document(self, text: str) -> None:
        self._show_document(YamlFormDocument(text), keep_location=True)

    def clear_document(self) -> None:
        self._filename = ""
        self._show_document(None)

    def _show_document(self, doc: YamlFormDocument | None, *, selection: YamlPath = (),
                       keep_location: bool = False) -> None:
        self._document = doc
        if self.is_mounted:
            self._close_fields()
            if keep_location:
                self.sheet.show_document(doc, self._filename, self.sheet.current_path or (),
                                         tests=self.sheet.tests, column=self.sheet.cursor_column)
            else:
                self.sheet.show_document(doc, self._filename, selection)
            self._sync_tools()

    def _close_fields(self) -> None:
        self._pending = None
        self.query_one(YamlFields).close()
        self.query_one("#yaml-removal").display = False
        self.query_one("#yaml-tools").display = True

    def on_resize(self, event: events.Resize) -> None:
        self.query_one("#yaml-tools").set_class(event.size.width < 73, "narrow")

    def _add_targets(self, path: YamlPath | None) -> tuple[_FieldEdit | None, _FieldEdit | None]:
        """Resolve both toolbar actions from the same row and document snapshot."""
        doc = self._document
        if doc is None or path is None:
            return None, None
        if self.sheet.tests:
            owner = self.sheet.current_field
            assert owner is not None
            model = owner[:-2] if owner[-2] == "columns" else owner
            if owner != path:
                collection = path[:len(owner) + 1]
            else:
                keys = doc.children(owner)
                key = "tests" if (*owner, "tests") in keys and (*owner, "data_tests") not in keys else "data_tests"
                collection = (*owner, key)
            return _FieldEdit(doc, collection, "add_test"), _FieldEdit(doc, (*model, "columns"), "append_named")
        kind = doc.kind(path)
        ordinary = _FieldEdit(doc, path, "add") if kind in {"mapping", "list"} else None
        if not self.sheet.properties:
            return ordinary, None
        if not path and kind == "mapping":
            keys = doc.children(())
            group = "sources" if ("sources",) in keys or Path(self._filename).stem.casefold() == "sources" else "models"
            if (group,) in keys or not keys:
                return ordinary, _FieldEdit(doc, (group,), "append_named")
        if _resource(path):
            return _FieldEdit(doc, path, "append_named"), None

        # A scalar property remains a useful landing spot after adding it: offer
        # the same additions as its owning resource, but don't change Delete.
        owner = path[:-1] if path and isinstance(path[-1], str) and kind not in {"mapping", "list"} else path
        if not owner or not isinstance(owner[-1], int):
            return ordinary, None
        resource = _resource(owner[:-1])
        if resource is None or doc.kind(owner) not in {"mapping", "text"}:
            return ordinary, None
        promote = owner if doc.kind(owner) == "text" else None
        add_field = _FieldEdit(doc, owner, "add", promote)
        if resource == "Column":  # C adds a sibling; it needn't touch the existing column.
            return add_field, _FieldEdit(doc, owner[:-1], "append_named")
        child = (*owner, "tables" if resource == "Source" else "columns")
        return add_field, _FieldEdit(doc, child, "append_named", promote)

    @on(DataTable.CellHighlighted, "#yaml-sheet")
    def _sync_tools(self) -> None:
        path = self.sheet.current_path
        primary, contextual = self._add_targets(path)
        add = self.query_one("#yaml-add", Button)
        add.disabled = primary is None
        add.label = "Add test (T)" if self.sheet.tests else f"Add {primary.subject} (A)" if primary else "Add (A)"
        child = self.query_one("#yaml-add-child", Button)
        child.display = contextual is not None
        if contextual is not None:
            child.label = f"Add {contextual.subject} (C)"
        switch = self.query_one("#yaml-switch", Button)
        switch.display = self.sheet.has_tests_sheet
        switch.label = "Fields (F)" if self.sheet.tests else "Tests (F)"
        self.query_one("#yaml-remove", Button).disabled = not (self.sheet.test_path if self.sheet.tests else path)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in {"keep_field", "confirm_remove"}:
            return self._pending is not None and self._pending.operation == "remove"
        if action in {"add_field", "add_child", "remove_field", "add_test", "switch_sheet"}:
            return self.sheet.has_focus or self.query_one("#yaml-tools").has_focus_within
        return super().check_action(action, parameters)

    def _settle_for(self, path: YamlPath | None) -> YamlPath | None:
        """A click made during a rename still addresses the same branch after it lands."""
        if path is None:
            return None
        pending = self._pending
        if pending and pending.operation == "edit" and pending.path and path[:len(pending.path)] == pending.path:
            key, _, _ = self.query_one(YamlFields).values()
            if key is not None:
                path = (*pending.path[:-1], key, *path[len(pending.path):])
        return path if self.finish_edit(next_selection=path) else None

    @on(Button.Pressed, "#yaml-switch")
    def action_switch_sheet(self) -> None:
        if self.sheet.has_tests_sheet and self.finish_edit():
            self.sheet.show_document(self._document, self._filename, self.sheet.current_path or (),
                                     tests=not self.sheet.tests)
            self._sync_tools()
            self.sheet.focus()

    @on(DataTable.CellSelected, "#yaml-sheet")
    def _activate(self, event: DataTable.CellSelected) -> None:
        # DataTable generates unique row keys. Never apply an event from a previous draft.
        if (event.cell_key.row_key not in self.sheet.rows or event.coordinate != self.sheet.cursor_coordinate
                or self._document is None):
            return
        field = self.sheet.current_field
        if field is None:
            return
        column = event.coordinate.column
        op = "edit"
        part = ("value", "key", "value", "kind")[column]
        if self.sheet.tests:
            if column < 2:
                if column == 1 and field[-2] != "columns":
                    self.action_add_child()
                    return
                if column == 0 and field[-2] == "columns":
                    field = field[:-2]
                if field[-2] == "versions":
                    field = field[:-2]
                field, op, part = (*field, "name"), "rename", "value"
            elif self.sheet.current_path == field:
                self.action_add_test()
                return
            elif (test := self.sheet.test_path) is None or self._document.test_values(test) is None:
                self.action_switch_sheet()
                return
            else:
                field, op, part = test, "edit_test", "key" if column == 2 else "value"
        if self._pending and self._pending.operation == op and self._pending.path == field:
            self.query_one(YamlFields).focus_part(part)
        else:
            path = self._settle_for(field)
            if path is not None and self._document is not None:
                self._start(_FieldEdit(self._document, path, op), part)

    def action_add_test(self) -> None:
        if self.sheet.tests:
            self._start_add(child=False)

    @on(Button.Pressed, "#yaml-add")
    def action_add_field(self) -> None:
        self._start_add(child=False)

    @on(Button.Pressed, "#yaml-add-child")
    def action_add_child(self) -> None:
        self._start_add(child=True)

    def _start_add(self, *, child: bool) -> None:
        path = self._settle_for(self.sheet.current_path)
        primary, contextual = self._add_targets(path)
        target = contextual if child else primary
        if target is not None:
            self._start(target, "key")

    def _start(self, edit: _FieldEdit, part: str) -> None:
        doc, path = edit.document, edit.path
        resource = edit.resource
        adding = edit.operation in {"add", "append_named", "add_test"}
        kind, value = "text", ""
        if adding:
            key = "" if edit.adds_key or resource == "Test" else None
            part = "key" if key is not None else "value"
        elif edit.operation == "edit_test":
            values = doc.test_values(path)
            assert values is not None
            key, value = values
        else:
            key = path[-1] if edit.operation == "edit" and path and isinstance(path[-1], str) else None
            kind, value = doc.kind(path), doc.value(path)
        self._pending = edit
        self.query_one("#yaml-tools").display = not self.sheet.tests
        self.query_one(YamlFields).begin(key=key, kind=kind, value=value, part=part,
                                         has_children=not adding and bool(doc.children(path)),
                                         adding=adding, resource=resource)

    @on(Button.Pressed, "#yaml-remove")
    def action_remove_field(self) -> None:
        target = self.sheet.test_path if self.sheet.tests else self.sheet.current_path
        if self._pending and self._pending.operation == "edit" and self._pending.path == self.sheet.current_field:
            target = self._pending.path  # Remove the inline field, not its containing list item.
        path = self._settle_for(target)
        if self._document is None or not path:
            return
        self._pending = _FieldEdit(self._document, path, "remove")
        label = str(self.sheet.get_row_at(self.sheet.cursor_row)[2])
        subject = f"field {path[-1]!r}" if isinstance(path[-1], str) else f"item {label}"
        if self.sheet.tests:
            subject = f"test {label}"
        self.query_one("#yaml-remove-label", Static).update(f"Remove {subject}?")
        self.query_one("#yaml-tools").display = False
        self.query_one("#yaml-removal").display = True
        self.query_one("#yaml-keep").focus()

    @on(YamlFields.Cancelled)
    @on(Button.Pressed, "#yaml-keep")
    def action_keep_field(self) -> None:
        self._close_fields()
        self.sheet.focus()

    def action_confirm_remove(self) -> None:
        self._submit()

    @on(YamlFields.Submitted)
    @on(Button.Pressed, "#yaml-confirm")
    def _submit(self) -> None:
        if self.finish_edit(explicit=True) and self._pending is None:
            self.sheet.focus()

    def on_descendant_blur(self, event: events.DescendantBlur) -> None:
        if self._pending is not None:
            self.call_after_refresh(self._finish_if_left, self._pending)

    def _finish_if_left(self, pending: _FieldEdit) -> None:
        # A transient loss of focus is never a decision about a table draft.
        # Page, mode and field navigation settle it explicitly via finish_edit.
        if self._pending is pending and not self.has_focus_within and not (
                pending.operation == "append_named" and pending.resource == "Table"):
            self.finish_edit()

    def finish_edit(self, *, explicit: bool = False, next_selection: YamlPath | None = None) -> bool:
        """Settle navigation; a table draft or a deletion requires explicit approval."""
        pending = self._pending
        if pending is None:
            return True
        fields = self.query_one(YamlFields)
        op, path, basis = pending.operation, pending.path, pending.document
        if not explicit and (op == "remove" or not fields.dirty):
            self._close_fields()
            return True
        table_entry = op == "append_named" and pending.resource == "Table"
        if table_entry and not explicit:
            fields.show_error("Add this table or cancel it before leaving.")
            if not fields.has_focus_within:
                fields.query_one("#yaml-table-details" if fields.table_details else "#yaml-value").focus()
            return False
        try:
            if self._document is not basis:
                raise YamlFormError("The draft changed. Cancel and select the field again.")
            if op == "remove":
                after, selected = basis.change(op, path), path[:-1]
            else:
                key, kind, value = fields.values()
                # Promotion and append run on private snapshots. Only their combined
                # result goes through the workspace identity guard and undo stack.
                working = basis.as_named_mapping(pending.promote) if pending.promote is not None else basis
                if op in {"add_test", "edit_test"}:
                    assert key is not None
                    if op == "edit_test":
                        assert isinstance(path[-1], int)
                        after, selected = working.put_test(path[:-1], key, value, index=path[-1])
                    else:
                        after, selected = working.put_test(path, key, value)
                elif op == "rename":
                    if not value.strip() or value.splitlines() != [value]:
                        raise YamlFormError("Enter a nonempty, single-line name.")
                    after = working.change("edit", path, value=value)
                    selected = self.sheet.current_path or path
                elif table_entry:
                    after, _ = working.append_table(path, value, fields.table_details)
                    selected = path
                elif op == "append_named":
                    after, selected = working.append_named_item(path, value)
                else:
                    after = working.change(op, path, key=key, kind=kind, value=value)
                    if op == "add":
                        selected = (*path, key if key is not None else len(working.children(path)))
                    else:
                        selected = (*path[:-1], key) if key is not None else path
            candidate = YamlFormDocument(after) if after != basis.text else basis
            if not self._apply_edit(basis.text, after):
                raise YamlFormError("The workspace draft changed. Cancel and select the field again.")
        except YamlFormError as exc:
            if op == "remove":
                self.query_one("#yaml-remove-label", Static).update(str(exc))
            else:
                fields.show_error(str(exc))
                if not fields.has_focus_within:
                    fields.focus_part("key" if pending.resource == "Test" else "value")
            return False
        if not table_entry or self._document is not basis:
            self._close_fields()
        if self._document is basis and candidate is not basis:
            self._document = candidate
            target = selected if next_selection is None else next_selection
            column = 2 if op in {"append_named", "add_test"} else self.sheet.cursor_column
            self.sheet.show_document(candidate, self._filename, target, tests=self.sheet.tests, column=column)
            self._sync_tools()
            if table_entry:
                self._start(_FieldEdit(candidate, path, "append_named"), "value")
        return True
