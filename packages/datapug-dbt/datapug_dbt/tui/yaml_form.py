"""Inline field editing over the workspace's current YAML draft."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from textual import events, on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.timer import Timer
from textual.widgets import Button, DataTable, Input, Static, TextArea
from textual.worker import Worker

from datapug_dbt.dbt_generic_tests import GenericTest
from datapug_dbt.yaml_form import YamlFormDocument, YamlFormError, YamlPath
from datapug_dbt.yaml_test_cells import append_test_row, display_test, edit_test, table_details, test_collection
from .yaml_fields import YamlFields
from .yaml_sheet import YamlSheet


def _column(owner: YamlPath) -> bool:
    return len(owner) >= 2 and owner[-2] == 'columns'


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
    row: int | None = None

    @property
    def resource(self) -> str | None:
        if self.operation in {"add_test", "edit_test", "new_row"}:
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

    _ROW_IDLE = 2.5

    class PickModel(Message):
        """Open a model's tests from a settings-only sheet."""

    class History(Message):
        def __init__(self, redo: bool) -> None:
            super().__init__()
            self.redo = redo

    BINDINGS = [Binding('insert', 'add_field', 'Add row', show=False),
                Binding('alt+c', 'add_child', 'Add column or table', show=False),
                Binding('alt+t', 'switch_sheet', 'Tests / Fields', show=False),
                Binding('f2', 'edit_cell', 'Edit cell', show=False),
                Binding('ctrl+c,super+c', 'copy_cell', 'Copy', show=False),
                Binding('ctrl+v,super+v', 'paste_cells', 'Paste', show=False),
                Binding('ctrl+z,super+z', 'history(False)', 'Undo', show=False),
                Binding('ctrl+y,ctrl+shift+z', 'history(True)', 'Redo', show=False),
                Binding('delete', 'remove_field', 'Remove row', show=False),
                Binding('y', 'confirm_remove', 'Confirm removal', show=False),
                Binding('escape', 'keep_field', 'Keep row', show=False)]
    DEFAULT_CSS = """
    YamlForm {
        display: none; height: 1fr; layers: base edit;
        #yaml-head { height: 1; background: $panel; }
        #yaml-title { width: auto; padding: 0 1; color: $text; text-style: bold; }
        #yaml-switch { width: auto; min-width: 0; padding: 0 1; height: 1; }
        #yaml-cell { width: 1fr; margin-left: 1; color: $accent; text-wrap: nowrap; text-overflow: ellipsis; }
        #yaml-hint { height: 1; padding: 0 1; color: $text-muted; text-wrap: nowrap; text-overflow: ellipsis; }
        #yaml-removal { display: none; height: auto; color: $text-warning; }
    }
    """

    def __init__(self, apply_edit: Callable[[str, str], bool], *,
                 load_tests: Callable[[], Awaitable[dict[str, GenericTest] | None]], **kwargs) -> None:
        super().__init__(**kwargs)
        self._apply_edit = apply_edit
        self._load_tests = load_tests
        self._test_worker: Worker | None = None
        self._document: YamlFormDocument | None = None
        self._filename = ""
        self._pending: _FieldEdit | None = None
        self._row_timer: Timer | None = None
        self.sheet = YamlSheet()
        self.fields = YamlFields(self.sheet)

    @property
    def text(self) -> str:
        return self._document.text if self._document is not None else ""

    @property
    def dirty(self) -> bool:
        return self._pending is not None and self._pending.operation != 'remove' and self.fields.dirty

    def compose(self) -> ComposeResult:
        with Horizontal(id='yaml-head'):
            yield Static(id='yaml-title', markup=False)
            yield Button(id='yaml-switch', compact=True, tooltip='Switch between tests and settings (Alt+T)')
            yield Static(id='yaml-cell', markup=False)
        yield Static(id='yaml-removal', markup=False)
        yield self.sheet
        yield Static(id='yaml-hint', markup=False)
        yield self.fields

    def on_mount(self) -> None:
        self.sheet.show_document(self._document, self._filename)
        self._sync_tools()

    def open_document(self, text: str, filename: str, *, row: int = 0) -> None:
        doc = YamlFormDocument(text)
        self._filename = filename
        self._show_document(doc, selection=doc.path_at_line(row))
        self._reset_tests()
        if self.sheet.has_tests_sheet:
            self._refresh_tests()

    def _reset_tests(self) -> None:
        if self._test_worker is not None:
            self._test_worker.cancel()
            self._test_worker = None
        self.fields.set_tests({})

    @on(YamlFields.RefreshTests)
    def _refresh_tests(self) -> None:
        if not self.sheet.has_tests_sheet or (self._test_worker and not self._test_worker.is_finished):
            return

        async def refresh() -> None:
            tests = await self._load_tests()
            if tests is not None:
                self.fields.set_tests(tests)

        self._test_worker = self.run_worker(refresh(), group='yaml-tests', exclusive=True)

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
        self._reset_tests()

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
        if self._row_timer is not None:
            self._row_timer.stop()
            self._row_timer = None
        if self._pending is not None and self._pending.row is not None:
            self.sheet.preview_row(self._pending.row, ('', '', '', ''))
        self._pending = None
        self.fields.close()
        self.query_one('#yaml-removal').display = False

    def _add_targets(self, path: YamlPath | None) -> tuple[_FieldEdit | None, _FieldEdit | None]:
        """Resolve insertion relative to the current cell, never a displayed label."""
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
                collection = test_collection(doc, owner)
            return _FieldEdit(doc, collection, "add_test"), _FieldEdit(doc, (*model, "columns"), "append_named")
        kind = doc.kind(path)
        parent = path if kind in {'mapping', 'list'} else path[:-1]
        ordinary = _FieldEdit(doc, parent, 'add') if doc.kind(parent) in {'mapping', 'list'} else None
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
        if resource == "Column":
            return add_field, _FieldEdit(doc, owner[:-1], "append_named")
        child = (*owner, "tables" if resource == "Source" else "columns")
        return add_field, _FieldEdit(doc, child, "append_named", promote)

    @on(DataTable.CellHighlighted, "#yaml-sheet")
    def _sync_tools(self) -> None:
        path = self.sheet.current_path
        primary, contextual = self._add_targets(path)
        title = 'Tests' if self.sheet.tests else ('Project settings' if Path(self._filename).stem == 'dbt_project' else 'Fields')
        self.query_one('#yaml-title', Static).update(title)
        self.query_one('#yaml-switch', Button).label = 'Fields Alt+T' if self.sheet.tests else 'Tests Alt+T'
        row, column = self.sheet.cursor_coordinate
        address = f'{chr(65 + column)}{row + 1}'
        self.query_one('#yaml-cell', Static).update(f'{address}  {self.sheet.cell_value.replace(chr(10), " ")[:256]}')
        hints = ['Type to replace', 'Enter edit']
        if primary:
            hints.append(f'Ins add {primary.subject.lower()}')
        if contextual:
            hints.append(f'Alt+C add {contextual.subject.lower()}')
        hints.extend(['Del remove', 'Ctrl+Z undo'])
        if self.fields.display:
            hints = ['Enter save', 'Tab next', 'Esc cancel', 'Ctrl+Space choices']
        if self.sheet.new_row:
            hints = ['New test', 'Tab next', 'Ctrl+Space choices', 'Enter or pause to save', 'Esc cancel']
        self.query_one('#yaml-hint', Static).update(' · '.join(hints))

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if action in {"keep_field", "confirm_remove"}:
            return self._pending is not None and self._pending.operation == "remove"
        if action == 'switch_sheet':
            return self.sheet.has_focus or self.query_one('#yaml-switch').has_focus
        if action in {'add_field', 'add_child', 'remove_field', 'edit_cell', 'copy_cell', 'paste_cells', 'history'}:
            return self.sheet.has_focus and self._pending is None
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
        if not self.finish_edit():
            return
        if not self.sheet.has_tests_sheet:
            self.post_message(self.PickModel())
        else:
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
        self.action_edit_cell()

    def on_key(self, event: events.Key) -> None:
        if self.sheet.has_focus and not self._pending and event.is_printable and event.character:
            event.stop()
            event.prevent_default()
            self.action_edit_cell(event.character)

    def action_history(self, redo: bool) -> None:
        self.post_message(self.History(redo))

    def action_copy_cell(self) -> None:
        field = self.sheet.current_field
        if field is None or self._document is None:
            return
        text = self.sheet.cell_value
        if not self.sheet.tests and self.sheet.cursor_column == 2:
            text = self._document.value(field)
        self.app.copy_to_clipboard(text)

    def on_paste(self, event: events.Paste) -> None:
        if self.sheet.has_focus and self._pending is None:
            event.stop()
            self.action_paste_cells(event.text)

    def action_paste_cells(self, text: str | None = None) -> None:
        text = (self.app.clipboard if text is None else text).removesuffix('\n').removesuffix('\r')
        if not text or self._document is None:
            return
        if '\t' not in text and '\n' not in text:
            self.action_edit_cell(text)
            if self._pending and self._pending.row is not None:
                self.fields.action_submit_text()
            elif self._pending:
                self._submit()
            return
        start, column = self.sheet.cursor_coordinate
        rows = text.splitlines()
        new_rows = self.sheet.new_row
        if (column != (0 if new_rows else 2) or start + len(rows) > self.sheet.row_count or len(rows) > 100
                or len(rows) * len(self.text) > 2_000_000):
            self.notify('Paste at Value or Test, or start a new test row at Model.', severity='warning')
            return
        # Address the original rows, and publish once. A bad final cell must not
        # commit the preceding rows, introduce a partial test, or create undo steps.
        working = self._document
        row = start
        try:
            if new_rows:
                self._require_test_signatures()
            for row, line in enumerate(rows, start):
                if new_rows:
                    parts = line.split('\t')
                    if len(parts) not in (3, 4):
                        raise YamlFormError('Paste Model, Column, Test and optional Details.')
                    after, _ = append_test_row(working, parts[0], parts[1], parts[2], parts[3] if len(parts) == 4 else '',
                                               tests=self.fields.tests)
                    working = YamlFormDocument(after)
                    continue
                path, owner = self.sheet.row_paths(row)
                if self.sheet.tests:
                    name, sep, detail = line.partition('\t')
                    if '\t' in detail:
                        raise YamlFormError('Paste Test and optional Details only.')
                    if path == owner:
                        pair = edit_test(name, detail, tests=self.fields.tests, column=_column(owner))
                        after, _ = working.put_test(test_collection(working, owner), *pair)
                    else:
                        original = working.test_values(path)
                        if not original or not isinstance(path[-1], int):
                            raise YamlFormError('Edit this test in Fields.')
                        if not sep:
                            detail = display_test(*original)[1]
                        pair = edit_test(name, detail, original, tests=self.fields.tests, column=_column(owner))
                        after, _ = working.put_test(path[:-1], *pair, index=path[-1])
                else:
                    kind = working.kind(owner)
                    if '\t' in line or kind in {'mapping', 'list'}:
                        raise YamlFormError('Paste a single column of values into existing settings.')
                    after = working.change('edit', owner, kind=kind, value=line)
                working = YamlFormDocument(after)
            if not self._apply_edit(self.text, working.text):
                raise YamlFormError('The draft changed. Paste again into the current sheet.')
        except YamlFormError as error:
            self.notify(f'Paste cancelled at row {row + 1}: {error}', severity='warning')
            return
        self._show_document(working, keep_location=True)

    def action_edit_cell(self, seed: str | None = None) -> None:
        if self.sheet.new_row and self._document is not None:
            if self._pending and self._pending.row == self.sheet.cursor_row:
                self.fields.focus_column(self.sheet.cursor_column, seed)
            elif self.finish_edit() and self.sheet.new_row:
                self._start(_FieldEdit(self._document, (), 'new_row', row=self.sheet.cursor_row), 'key', seed)
            return
        field = self.sheet.current_field
        if field is None or self._document is None:
            return
        column = self.sheet.cursor_column
        op = "edit"
        part = 'key' if column == 1 and self.sheet.properties else 'value'
        if self.sheet.tests:
            if column < 2:
                if column == 1 and field[-2] != "columns":
                    self._start_add(child=True, seed=seed)
                    return
                if column == 0 and field[-2] == "columns":
                    field = field[:-2]
                if field[-2] == "versions":
                    field = field[:-2]
                field, op, part = (*field, "name"), "rename", "value"
            elif self.sheet.current_path == field:
                self._start_add(child=False, seed=seed)
                return
            elif (test := self.sheet.test_path) is None or self._document.test_values(test) is None:
                self.action_switch_sheet()
                return
            else:
                field, op, part = test, "edit_test", "key" if column == 2 else "value"
        elif self._document.kind(field) in {'mapping', 'list'}:
            self._start_add(child=False, seed=seed)
            return
        if self._pending and self._pending.operation == op and self._pending.path == field:
            self.fields.focus_part(part, seed=seed)
        else:
            path = self._settle_for(field)
            if path is not None and self._document is not None:
                self._start(_FieldEdit(self._document, path, op), part, seed)

    def action_add_field(self) -> None:
        if self.sheet.new_row:
            self.sheet.move_cursor(column=0)
            self.action_edit_cell()
        else:
            self._start_add(child=False)

    def action_add_child(self) -> None:
        self._start_add(child=True)

    def _start_add(self, *, child: bool, seed: str | None = None) -> None:
        path = self._settle_for(self.sheet.current_path)
        primary, contextual = self._add_targets(path)
        target = contextual if child else primary
        if target is not None:
            self._start(target, 'key', seed)

    def _start(self, edit: _FieldEdit, part: str, seed: str | None = None) -> None:
        doc, path = edit.document, edit.path
        resource = edit.resource
        adding = edit.operation in {"add", "append_named", "add_test", "new_row"}
        kind, value = "text", ""
        if adding:
            key = "" if edit.adds_key or resource == "Test" else None
            part = "key" if key is not None else "value"
        elif edit.operation == "edit_test":
            values = doc.test_values(path)
            assert values is not None
            key, value = display_test(*values)
        else:
            key = path[-1] if edit.operation == "edit" and path and isinstance(path[-1], str) else None
            kind, value = doc.kind(path), doc.value(path)
        self._pending = edit
        if resource == 'Test' and part == 'key' and (seed is None or edit.row is not None):
            self._refresh_tests()
        self.fields.begin(key=key, kind=kind, value=value, part=part, seed=seed,
                          has_children=not adding and bool(doc.children(path)), adding=adding, resource=resource,
                          column=_column(self.sheet.current_field or ()), row_doc=doc if edit.row is not None else None)
        self._sync_tools()

    def action_remove_field(self) -> None:
        target = self.sheet.test_path if self.sheet.tests else self.sheet.current_path
        path = self._settle_for(target)
        if self._document is None or not path:
            return
        self._pending = _FieldEdit(self._document, path, "remove")
        cells = self.sheet.get_row_at(self.sheet.cursor_row)
        label = ' · '.join(str(cell) for cell in cells[:3] if str(cell) not in {'', '—'})
        prompt = self.query_one('#yaml-removal', Static)
        prompt.update(f'Remove {label}?  Y confirm · Esc keep')
        prompt.display = True

    @on(YamlFields.Cancelled)
    def action_keep_field(self) -> None:
        self._close_fields()
        self.sheet.focus()
        self._sync_tools()

    def action_confirm_remove(self) -> None:
        self._submit()

    @on(YamlFields.Submitted)
    def _submit(self, event: YamlFields.Submitted | None = None) -> None:
        pending = self._pending
        if pending is None:
            return
        if pending.row is not None and not self.dirty and event and event.move:
            self.action_keep_field()
            self.sheet.action_step(event.move)
            return
        if self.finish_edit(explicit=True) and self._pending is None:
            self.sheet.focus()
            if pending.row is not None and event and event.move > 0:
                self.sheet.move_cursor(row=self.sheet.first_blank, column=0, animate=False)
            elif event and event.move:
                self.sheet.action_step(event.move)
            elif pending.operation in {'edit', 'edit_test', 'rename'}:
                self.sheet.move_cursor(row=min(self.sheet.row_count - 1, self.sheet.cursor_row + 1))
            self._sync_tools()

    def _require_test_signatures(self) -> None:
        # A still-loading project rule must not be treated as a no-argument custom test.
        if self._test_worker and not self._test_worker.is_finished:
            raise YamlFormError('Still loading project tests. Try again in a moment.')

    @on(Input.Changed)
    @on(TextArea.Changed)
    def _row_changed(self) -> None:
        pending = self._pending
        if pending is None or pending.row is None:
            return
        if self._row_timer is not None:
            self._row_timer.stop()
        snapshot = self.fields.row_values
        self.sheet.preview_row(pending.row, snapshot)
        if not snapshot[0] or not snapshot[2].strip():
            return

        def save() -> None:
            # A queued timer must not publish a later keystroke, row or page.
            if (self._row_timer is not timer or self._pending is not pending or not self.is_on_screen
                    or self.screen is not self.app.screen or not self.fields.has_focus_within
                    or self.fields.row_values != snapshot):
                return
            if self._test_worker and not self._test_worker.is_finished:
                self._row_changed()
                return
            if self.finish_edit(idle=True):
                self.sheet.focus()

        self._row_timer = timer = self.set_timer(self._ROW_IDLE, save)

    def on_descendant_blur(self, event: events.DescendantBlur) -> None:
        if self._pending is not None:
            self.call_after_refresh(self._finish_if_left, self._pending)

    def _finish_if_left(self, pending: _FieldEdit) -> None:
        # A transient loss of focus is never a decision about a table draft.
        # Page, mode and field navigation settle it explicitly via finish_edit.
        if self._pending is not pending or self.fields.has_focus_within:
            return
        if pending.operation == 'append_named' and pending.resource == 'Table':
            return
        if pending.row is not None:
            if not self.sheet.has_focus:
                return
            if pending.row == self.sheet.cursor_row:
                self.fields.focus_column(self.sheet.cursor_column)
                return
        if self.sheet.has_focus:
            self.finish_edit(next_selection=self.sheet.current_path)
        elif not self.has_focus_within:
            self.finish_edit()

    def finish_edit(self, *, explicit: bool = False, next_selection: YamlPath | None = None, idle: bool = False) -> bool:
        """Settle navigation; a table draft or a deletion requires explicit approval."""
        pending = self._pending
        if pending is None:
            return True
        fields = self.fields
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
            elif pending.row is not None:
                self._require_test_signatures()
                after, selected = append_test_row(basis, *fields.row_values, tests=fields.tests, explicit=explicit)
            else:
                key, kind, value = fields.values()
                # Promotion and append run on private snapshots. Only their combined
                # result goes through the workspace identity guard and undo stack.
                working = basis.as_named_mapping(pending.promote) if pending.promote is not None else basis
                if op in {"add_test", "edit_test"}:
                    assert key is not None
                    if op == "edit_test":
                        assert isinstance(path[-1], int)
                        pair = edit_test(key, value, working.test_values(path), tests=fields.tests, column=_column(path[:-2]))
                        after, selected = working.put_test(path[:-1], *pair, index=path[-1])
                    else:
                        pair = edit_test(key, value, tests=fields.tests, column=_column(path[:-1]))
                        after, selected = working.put_test(path, *pair)
                elif op == "rename":
                    if not value.strip() or value.splitlines() != [value]:
                        raise YamlFormError("Enter a nonempty, single-line name.")
                    after = working.change("edit", path, value=value)
                    selected = self.sheet.current_path or path
                elif table_entry:
                    after, _ = working.append_table(path, value, table_details(fields.table_details))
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
            if idle:
                return False
            if op == "remove":
                self.query_one('#yaml-removal', Static).update(str(exc))
            else:
                if not fields.has_focus_within:
                    if pending.row is not None:
                        self.sheet.move_cursor(row=pending.row, animate=False)
                        fields.focus_column(self.sheet.cursor_column)
                    else:
                        fields.focus_part("key" if pending.resource == "Test" else "value")
                fields.show_error(str(exc))
            return False
        if not table_entry or self._document is not basis:
            self._close_fields()
        if self._document is basis and candidate is not basis:
            self._document = candidate
            target = selected if next_selection is None else next_selection
            column = 2 if op in {"append_named", "add_test", "new_row"} else self.sheet.cursor_column
            self.sheet.show_document(candidate, self._filename, target, tests=self.sheet.tests, column=column)
            self._sync_tools()
            if table_entry:
                self._start(_FieldEdit(candidate, path, "append_named"), "value")
        return True
