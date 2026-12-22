"""An editor positioned over the active spreadsheet cell, never a second form."""
from __future__ import annotations

from itertools import islice

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.coordinate import Coordinate
from textual.message import Message
from textual.suggester import SuggestFromList
from textual.widgets import Input, OptionList, Select, Static, TextArea
from textual.widgets.option_list import Option

from datapug_dbt.dbt_generic_tests import GenericTest
from datapug_dbt.yaml_form import YamlFormDocument
from datapug_dbt.yaml_test_cells import named_items, raw_test_name, sheet_resources, test_choices

from datapug.tui.editing import DraftTextArea
from .yaml_sheet import YamlSheet

_KINDS = [('Text', 'text'), ('Whole number', 'integer'), ('Decimal', 'number'),
          ('True / false', 'boolean'), ('Blank', 'null'), ('Group', 'mapping'), ('Items', 'list')]
_NO_VALUE = {'null', 'mapping', 'list'}
_ROW_PARTS = ('model', 'column', 'key', 'value')


class YamlFields(Vertical):
    class Submitted(Message):
        def __init__(self, move: int = 0) -> None:
            super().__init__()
            self.move = move

    class Cancelled(Message):
        pass

    class RefreshTests(Message):
        pass

    BINDINGS = [
        Binding('ctrl+s', 'apply', 'Save cell', show=False, priority=True),
        Binding('enter', 'submit_text', 'Enter', show=False, priority=True),
        Binding('shift+enter', 'line_break', 'Line break', show=False, priority=True),
        Binding('escape', 'cancel', 'Cancel', show=False, priority=True),
        Binding('tab', 'move_field(1)', 'Next cell', show=False, priority=True),
        Binding('shift+tab', 'move_field(-1)', 'Previous cell', show=False, priority=True),
        Binding('ctrl+space', 'choices', 'Choices', show=False, priority=True),
        Binding('up', 'choice(-1)', 'Previous choice', show=False, priority=True),
        Binding('down', 'choice(1)', 'Next choice', show=False, priority=True),
    ]
    DEFAULT_CSS = """
    YamlFields {
        display: none; position: absolute; layer: edit; height: auto; background: $panel;
        Input, TextArea { width: 100%; height: 1; margin: 0; padding: 0 1;
                          background: $panel-lighten-1; color: $text; border: none; }
        Input:focus, TextArea:focus { border: none; background: $primary 26%; }
        #yaml-kind { width: 100%; height: 1; }
        #yaml-choices { height: auto; border: none; padding: 0; }
        #yaml-arguments { height: auto; max-height: 3; padding: 0 1; color: $text-muted; }
        #yaml-error { height: auto; max-height: 3; overflow-y: auto; padding: 0 1; color: $text-warning; }
    }
    """

    def __init__(self, sheet: YamlSheet) -> None:
        super().__init__(id='yaml-fields')
        self.sheet = sheet
        self._initial: tuple[str | None, str, str] | None = None
        self._coordinate = Coordinate(0, 0)
        self._part = ''
        self._resource: str | None = None
        self._table = False
        self._adding = False
        self._choices: tuple[str, ...] = ()
        self.tests: dict[str, GenericTest] = {}
        self._column = False
        self._test_names: tuple[str, ...] = ()
        self._row_doc: YamlFormDocument | None = None
        self._target_names: tuple[str, ...] = ()
        self._default_model = ''

    def compose(self) -> ComposeResult:
        self._model = Input(id='yaml-model', placeholder='Model in this file', compact=True, select_on_focus=False)
        self._column_name = Input(id='yaml-column', placeholder='Optional column', compact=True, select_on_focus=False)
        self._name_input = Input(id='yaml-key', compact=True, select_on_focus=False)
        self._scalar = DraftTextArea(tab_behavior='focus', compact=True, id='yaml-value')
        self._details = DraftTextArea(placeholder='Physical name or identifier=…; description=…',
                                      tab_behavior='focus', compact=True, id='yaml-table-details')
        self._kind_input = Select(_KINDS, value='text', allow_blank=False, compact=True, id='yaml-kind')
        self._options = OptionList(id='yaml-choices', compact=True, markup=False)
        self._arguments = Static(id='yaml-arguments', markup=False)
        self._error = Static(id='yaml-error', markup=False)
        yield self._model
        yield self._column_name
        yield self._name_input
        yield self._scalar
        yield self._details
        yield self._kind_input
        yield self._options
        yield self._arguments
        yield self._error

    def on_mount(self) -> None:
        self.screen.screen_layout_refresh_signal.subscribe(self, self._place)
        self.watch(self.sheet, 'scroll_x', self._place)
        self.watch(self.sheet, 'scroll_y', self._place)

    def _place(self, *_args) -> None:
        if not self.display or not isinstance(self.parent, Vertical) or self._initial is None:
            return
        cell = self.sheet.cell_box(self._coordinate)
        area = self.sheet.scrollable_content_region
        if not cell.width or not area.width:
            return
        extra = 0
        width = cell.width
        if self._options.display:
            extra = min(6, len(self._choices), max(1, area.height // 2 - 1))
            self._options.styles.height = extra
            if self._resource == 'Test':
                width = max(width, 44)
        elif self._error.display or self._arguments.display:
            width = max(width, 64)
            extra = 3
        width = min(area.width, max(width, 36 if self._part == 'details' else 12))
        x = max(area.x, min(cell.x, area.right - width))
        y = max(area.y + 1, min(cell.y, area.bottom - 1))
        above = y + extra >= area.bottom and y - extra > area.y
        self._options.styles.dock = 'top' if above else 'bottom'
        self._error.styles.dock = 'top' if above else 'bottom'
        self._arguments.styles.dock = 'top' if above else 'bottom'
        if above:
            y -= extra
        self.styles.width = width
        lines = self._scalar.document.line_count if self._part == 'value' else 1
        self.styles.height = min(4, lines) + extra
        self.styles.offset = x - self.parent.content_region.x, y - self.parent.content_region.y

    def set_tests(self, tests: dict[str, GenericTest]) -> None:
        if tests == self.tests:
            return
        self.tests = tests
        if self._resource == 'Test' and self._initial is not None:
            self._setup_tests()
            if self._part == 'key':
                self._filter_tests(refresh=True)
            elif self._part == 'value':
                self._show_arguments()
            self._place()

    def _setup_tests(self) -> None:
        self._test_names = test_choices(self.tests, self._column)
        self._name_input.suggester = SuggestFromList(self._test_names, case_sensitive=False)

    def _filter_tests(self, *, all_names: bool = False, refresh: bool = False) -> None:
        value = self._name_input.value
        if self._initial and value == self._initial[0]:
            all_names = True
        query = value.strip().casefold().replace('_', ' ')
        previous = self._options.highlighted_option if refresh else None
        self._choices = self._test_names if all_names or not query else tuple(
            label for label in self._test_names if query in label.casefold().replace('_', ' '))

        def option(label: str) -> Option:
            test = self.tests.get(raw_test_name(label))
            group = 'Package' if '.' in label else 'Project' if test else 'Built-in'
            return Option(Text.assemble(label, ('  · ' + group, 'dim'), no_wrap=True, overflow='ellipsis'), id=label)

        self._options.set_options(option(label) for label in self._choices)
        self._options.highlighted = (self._choices.index(previous.id)
                                     if previous and previous.id is not None and previous.id in self._choices else None)
        self._options.display = bool(self._choices) and not self._error.display

    def _setup_targets(self, entry: Input) -> None:
        doc = self._row_doc
        assert doc is not None
        resources = sheet_resources(doc)
        if entry is self._model:
            names = (label for _, label in resources)
        else:
            names = (column for path, label in resources if label == self._model.value
                     for _, column in named_items(doc, (*path, 'columns')))
        self._target_names = tuple(dict.fromkeys(name for name in names if name and name.isprintable()))
        entry.suggester = SuggestFromList(self._target_names, case_sensitive=False)

    def _filter_targets(self, *, all_names: bool = False) -> None:
        target = self._model if self._part == 'model' else self._column_name
        query = '' if all_names else target.value.casefold()
        self._choices = tuple(islice((name for name in self._target_names if query in name.casefold()), 100))
        self._options.set_options(Option(Text(name), id=name) for name in self._choices)
        self._options.highlighted = None
        self._options.display = bool(self._choices) and not self._error.display

    @property
    def row_values(self) -> tuple[str, str, str, str]:
        return self._model.value, self._column_name.value, self._name_input.value, self._scalar.text

    def focus_column(self, column: int, seed: str | None = None) -> None:
        self.focus_part(_ROW_PARTS[column], seed=seed)

    def _show_arguments(self) -> None:
        test = self.tests.get(raw_test_name(self._name_input.value))
        hint = test.hint if test else ''
        self._arguments.update(hint)
        self._arguments.display = bool(hint) and not self._error.display

    def begin(self, *, key: str | None, kind: str, value: str, part: str,
              has_children: bool, adding: bool, resource: str | None = None,
              seed: str | None = None, column: bool = False, row_doc: YamlFormDocument | None = None) -> None:
        self._initial = (key, kind, '' if kind in _NO_VALUE else value)
        self._row_doc = row_doc
        if row_doc is not None:
            part = _ROW_PARTS[self.sheet.cursor_column]
            models = tuple(islice(sheet_resources(row_doc), 2)) if part != 'model' else ()
            self._default_model = models[0][1] if len(models) == 1 else ''
            self._model.value = self._default_model
            self._column_name.value = ''
        self._adding = adding
        self._resource = resource
        self._table = adding and resource == 'Table'
        self._column = column
        if resource == 'Test' and row_doc is None:
            self._setup_tests()
        else:
            self._name_input.suggester = None
        self._name_input.placeholder = 'Test name' if resource == 'Test' else 'Setting'
        self._name_input.value = key or ''
        self._kind_input.expanded = False
        self._kind_input.value = kind
        self._kind_input.disabled = has_children or resource is not None
        self._scalar.load_text(self._initial[2])
        self._details.load_text('')
        self._error.display = False
        self.display = True
        self.focus_part(part, seed=seed)

    def focus_part(self, part: str, *, seed: str | None = None) -> None:
        if self._initial is None:
            return
        key, _, _ = self._initial
        test = self._resource == 'Test'
        if part == 'key' and key is None:
            part = 'value'
        if part == 'value' and self._kind_input.value in _NO_VALUE:
            if seed is not None:
                self._kind_input.value = 'text'
            else:
                part = 'kind'
        self._part = part
        self._model.display = part == 'model'
        self._column_name.display = part == 'column'
        if self._row_doc is not None:
            self._error.display = False
            self._column = bool(self._column_name.value)
            if part == 'key':
                self._setup_tests()
        self._options.display = False
        self._arguments.display = False
        self._name_input.display = part == 'key'
        self._scalar.display = part == 'value'
        self._details.display = part == 'details'
        self._kind_input.display = part == 'kind'
        column = self.sheet.cursor_column
        if self._row_doc is not None:
            column = _ROW_PARTS.index(part)
        elif test:
            column = 2 if part == 'key' else 3
        elif not self.sheet.tests:
            column = 1 if part == 'key' else 2
        elif self._adding and self._resource == 'Column':
            column = 1
        self._coordinate = Coordinate(self.sheet.cursor_row, column)
        self.sheet.move_cursor(column=column)
        self._choices = ()
        if part == 'value' and self._kind_input.value == 'boolean':
            self._choices = ('true', 'false')
        elif part == 'value' and key in ('+materialized', 'materialized'):
            self._choices = ('view', 'table', 'incremental', 'ephemeral', 'materialized_view')
        if self._choices:
            self._options.set_options(self._choices)
            self._options.highlighted = None
            self._options.display = seed is None
        self._place()
        if part in {'model', 'column'}:
            entry = self._model if part == 'model' else self._column_name
            self._setup_targets(entry)
            self.screen.set_focus(entry, scroll_visible=False)
            if seed is None:
                entry.select_all()
            else:
                entry.value = seed
                entry.cursor_position = len(seed)
            self._filter_targets(all_names=seed is None)
            self._place()
        elif part == 'kind':
            self._kind_input.focus()
            self._kind_input.expanded = True
        elif part == 'key':
            self.screen.set_focus(self._name_input, scroll_visible=False)
            if seed is None:
                self._name_input.select_all()
            else:
                self._name_input.value = seed
                self._name_input.cursor_position = len(seed)
            if test:
                self._filter_tests()
                self._place()
        else:
            name = self._name_input.value.lower().replace('_', ' ')
            self._scalar.placeholder = ('paid, void' if test and name == 'accepted values' else
                                        'customers.id' if test and name == 'relationships' else
                                        'Optional details' if test else f'{self._resource} name' if self._resource else 'Value')
            if test:
                self._show_arguments()
                self._place()
            target = self._details if part == 'details' else self._scalar
            self.screen.set_focus(target, scroll_visible=False)
            if seed is None:
                target.select_all()
            else:
                target.load_text(seed)
                target.move_cursor(target.document.end)

    def values(self) -> tuple[str | None, str, str]:
        if self._initial is None:
            return None, 'text', ''
        key = None if self._initial[0] is None else self._name_input.value
        kind = self._kind_input.value
        assert isinstance(kind, str)
        return key, kind, '' if kind in _NO_VALUE else self._scalar.text

    @property
    def table_details(self) -> str:
        return self._details.text if self._table else ''

    @property
    def dirty(self) -> bool:
        if self._row_doc is not None:
            return self.row_values != (self._default_model, '', '', '')
        return self._initial is not None and (self.values() != self._initial or bool(self.table_details))

    def close(self) -> None:
        self.display = False
        if self._initial is not None:
            self._initial = None
            self._row_doc = None
            self._target_names = ()
            self._model.suggester = self._column_name.suggester = None
            self._model.value = self._column_name.value = ''
            self._kind_input.expanded = False
            self._name_input.value = ''
            self._name_input.suggester = None
            self._test_names = ()
            self._choices = ()
            self._options.clear_options()
            self._scalar.load_text('')
            self._details.load_text('')

    def show_error(self, message: str) -> None:
        self._options.display = False
        self._arguments.display = False
        self._error.update(message)
        self._error.display = bool(message)
        self._place()

    @on(Select.Changed, '#yaml-kind')
    def _kind_changed(self, event: Select.Changed) -> None:
        event.stop()
        if self._initial and self._part == 'kind' and event.value == self._kind_input.value:
            if event.value not in _NO_VALUE:
                self.focus_part('value')

    @on(Input.Changed, '#yaml-model')
    @on(Input.Changed, '#yaml-column')
    def _typing_target(self, event: Input.Changed) -> None:
        if self._row_doc is not None and event.input.display:
            self._error.display = False
            self._filter_targets()
            self._place()

    @on(Input.Changed, '#yaml-key')
    def _typing_name(self) -> None:
        if self._initial and self._part == 'key':
            self._error.display = False
            if self._resource == 'Test':
                self._filter_tests()
            elif self._name_input.value != self._initial[0]:
                self._options.display = False
            self._place()

    @on(TextArea.Changed)
    def _resize_scalar(self, event: TextArea.Changed) -> None:
        event.text_area.styles.height = min(4, event.text_area.document.line_count)
        if self._initial and self._part == 'value' and self._scalar.text != self._initial[2]:
            self._options.display = False
            if self._row_doc is not None and self._error.display:
                self._error.display = False
                self._show_arguments()
                self._place()

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if self._kind_input.expanded:
            return False
        if action == 'line_break':
            return self._scalar.has_focus
        if action == 'choice':
            return self._options.display
        if action == 'choices':
            return (self._resource == 'Test' and self._part != 'value') or bool(self._choices) or not self._kind_input.disabled
        return super().check_action(action, parameters)

    def action_choices(self) -> None:
        if self._part in {'model', 'column'}:
            if self._options.display:
                self._options.display = False
            else:
                self._error.display = False
                self._filter_targets(all_names=True)
            self._place()
        elif self._resource == 'Test' and self._part == 'key':
            if self._options.display:
                self._options.display = False
            else:
                self._error.display = False
                self._filter_tests(all_names=True)
                self._options.highlighted = None
                self.post_message(self.RefreshTests())
            self._place()
        elif self._choices:
            self._options.display = not self._options.display
            self._options.highlighted = None
            self._place()
        else:
            self.focus_part('kind')

    def action_choice(self, direction: int) -> None:
        index = self._options.highlighted
        self._options.highlighted = (index + direction) % len(self._choices) if index is not None else 0

    @on(OptionList.OptionSelected, '#yaml-choices')
    def _pick(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if (self._options.display and event.option_index < len(self._choices)
                and event.option is self._options.get_option_at_index(event.option_index)):
            self._choose(event.option_index)

    def _needs_details(self) -> bool:
        name = raw_test_name(self._name_input.value)
        test = self.tests.get(name)
        return name in ('accepted_values', 'relationships') or bool(test and test.required)

    def _choose(self, index: int) -> None:
        choice = self._choices[index]
        self._options.display = False
        if self._part in {'model', 'column'}:
            entry = self._model if self._part == 'model' else self._column_name
            entry.value = choice
            self.action_move_field(1)
            return
        if self._part == 'key':
            self._name_input.value = choice
            if self._needs_details():
                self.focus_part('value')
                return
        else:
            self._scalar.load_text(choice)
        self.action_apply()

    def action_move_field(self, step: int) -> None:
        if self._initial is None:
            return
        if self._row_doc is not None and 0 <= (column := _ROW_PARTS.index(self._part) + step) < 4:
            self.focus_column(column)
        elif self._part == 'key' and step > 0:
            self.focus_part('value')
        elif self._table and self._part == 'value' and step > 0:
            self.focus_part('details')
        elif self._part == 'details' and step < 0:
            self.focus_part('value')
        elif self._part == 'value' and step < 0 and self._initial[0] is not None:
            self.focus_part('key')
        else:
            self.post_message(self.Submitted(step))

    def action_submit_text(self) -> None:
        if self._options.display and self._options.highlighted is not None:
            self._choose(self._options.highlighted)
        elif self._part in {'model', 'column'}:
            self.action_move_field(1)
        elif self._part == 'key' and self._resource == 'Test' and not self._scalar.text and self._needs_details():
            self.focus_part('value')
        elif self._part == 'key' and self._adding and self._resource != 'Test':
            self.focus_part('value')
        else:
            self.action_apply()

    def action_line_break(self) -> None:
        self._scalar.replace('\n', *self._scalar.selection, maintain_selection_offset=False)

    def action_apply(self) -> None:
        if self._initial is not None:
            self.post_message(self.Submitted())

    def action_cancel(self) -> None:
        if self._initial is not None:
            self.post_message(self.Cancelled())
