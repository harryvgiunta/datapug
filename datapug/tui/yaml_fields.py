"""An editor positioned over the active spreadsheet cell, never a second form."""
from __future__ import annotations

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.coordinate import Coordinate
from textual.message import Message
from textual.suggester import SuggestFromList
from textual.widgets import Input, OptionList, Select, Static, TextArea

from datapug.yaml_test_cells import TEST_NAMES

from .editing import DraftTextArea
from .yaml_sheet import YamlSheet

_KINDS = [('Text', 'text'), ('Whole number', 'integer'), ('Decimal', 'number'),
          ('True / false', 'boolean'), ('Blank', 'null'), ('Group', 'mapping'), ('Items', 'list')]
_NO_VALUE = {'null', 'mapping', 'list'}


class YamlFields(Vertical):
    class Submitted(Message):
        def __init__(self, move: int = 0) -> None:
            super().__init__()
            self.move = move

    class Cancelled(Message):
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
        #yaml-choices { height: auto; max-height: 5; border: none; padding: 0; }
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

    def compose(self) -> ComposeResult:
        self._name_input = Input(id='yaml-key', compact=True, select_on_focus=False)
        self._scalar = DraftTextArea(tab_behavior='focus', compact=True, id='yaml-value')
        self._details = DraftTextArea(placeholder='Physical name or identifier=…; description=…',
                                      tab_behavior='focus', compact=True, id='yaml-table-details')
        self._kind_input = Select(_KINDS, value='text', allow_blank=False, compact=True, id='yaml-kind')
        self._options = OptionList(id='yaml-choices', compact=True, markup=False)
        self._error = Static(id='yaml-error', markup=False)
        yield self._name_input
        yield self._scalar
        yield self._details
        yield self._kind_input
        yield self._options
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
        extra = 3 if self._error.display else len(self._choices) if self._options.display else 0
        width = min(area.width, max(cell.width, 36 if self._error.display or self._part == 'details' else 12))
        x = max(area.x, min(cell.x, area.right - width))
        y = max(area.y + 1, min(cell.y, area.bottom - 1))
        above = y + extra >= area.bottom and y - extra > area.y
        self._options.styles.dock = 'top' if above else 'bottom'
        self._error.styles.dock = 'top' if above else 'bottom'
        if above:
            y -= extra
        self.styles.width = width
        lines = self._scalar.document.line_count if self._part == 'value' else 1
        self.styles.height = min(4, lines) + extra
        self.styles.offset = x - self.parent.content_region.x, y - self.parent.content_region.y

    def begin(self, *, key: str | None, kind: str, value: str, part: str,
              has_children: bool, adding: bool, resource: str | None = None,
              seed: str | None = None) -> None:
        self._initial = (key, kind, '' if kind in _NO_VALUE else value)
        self._adding = adding
        self._resource = resource
        self._table = adding and resource == 'Table'
        self._name_input.suggester = SuggestFromList(TEST_NAMES, case_sensitive=False) if resource == 'Test' else None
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
        self._options.display = False
        self._name_input.display = part == 'key'
        self._scalar.display = part == 'value'
        self._details.display = part == 'details'
        self._kind_input.display = part == 'kind'
        column = self.sheet.cursor_column
        if test:
            column = 2 if part == 'key' else 3
        elif not self.sheet.tests:
            column = 1 if part == 'key' else 2
        elif self._adding and self._resource == 'Column':
            column = 1
        self._coordinate = Coordinate(self.sheet.cursor_row, column)
        self.sheet.move_cursor(column=column)
        self._choices = ()
        if test and part == 'key':
            self._choices = TEST_NAMES
        elif part == 'value' and self._kind_input.value == 'boolean':
            self._choices = ('true', 'false')
        elif part == 'value' and key in ('+materialized', 'materialized'):
            self._choices = ('view', 'table', 'incremental', 'ephemeral', 'materialized_view')
        if self._choices:
            self._options.set_options(self._choices)
            self._options.styles.height = len(self._choices)
            self._options.highlighted = None
            self._options.display = seed is None
        self._place()
        if part == 'kind':
            self._kind_input.focus()
            self._kind_input.expanded = True
        elif part == 'key':
            self.screen.set_focus(self._name_input, scroll_visible=False)
            if seed is None:
                self._name_input.select_all()
            else:
                self._name_input.value = seed
                self._name_input.cursor_position = len(seed)
        else:
            name = self._name_input.value.lower().replace('_', ' ')
            self._scalar.placeholder = ('paid, void' if test and name == 'accepted values' else
                                        'customers.id' if test and name == 'relationships' else
                                        'Optional details' if test else f'{self._resource} name' if self._resource else 'Value')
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
        return self._initial is not None and (self.values() != self._initial or bool(self.table_details))

    def close(self) -> None:
        self.display = False
        if self._initial is not None:
            self._initial = None
            self._kind_input.expanded = False
            self._name_input.value = ''
            self._scalar.load_text('')
            self._details.load_text('')

    def show_error(self, message: str) -> None:
        self._options.display = False
        self._error.update(message)
        self._error.display = bool(message)
        self._place()

    @on(Select.Changed, '#yaml-kind')
    def _kind_changed(self, event: Select.Changed) -> None:
        event.stop()
        if self._initial and self._part == 'kind' and event.value == self._kind_input.value:
            if event.value not in _NO_VALUE:
                self.focus_part('value')

    @on(Input.Changed, '#yaml-key')
    def _typing_name(self) -> None:
        if self._initial and self._part == 'key' and self._name_input.value != self._initial[0]:
            self._options.display = False

    @on(TextArea.Changed)
    def _resize_scalar(self, event: TextArea.Changed) -> None:
        event.text_area.styles.height = min(4, event.text_area.document.line_count)
        if self._initial and self._part == 'value' and self._scalar.text != self._initial[2]:
            self._options.display = False

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        if self._kind_input.expanded:
            return False
        if action == 'line_break':
            return self._scalar.has_focus
        if action == 'choice':
            return self._options.display
        if action == 'choices':
            return bool(self._choices) or not self._kind_input.disabled
        return super().check_action(action, parameters)

    def action_choices(self) -> None:
        if self._choices:
            self._options.display = not self._options.display
            self._options.highlighted = None
        else:
            self.focus_part('kind')

    def action_choice(self, direction: int) -> None:
        index = self._options.highlighted
        self._options.highlighted = (index + direction) % len(self._choices) if index is not None else 0

    @on(OptionList.OptionSelected, '#yaml-choices')
    def _pick(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if self._options.display and event.option_index < len(self._choices):
            self._choose(event.option_index)

    def _choose(self, index: int) -> None:
        choice = self._choices[index]
        self._options.display = False
        if self._part == 'key':
            self._name_input.value = choice
            if choice in ('Accepted values', 'Relationships'):
                self.focus_part('value')
                return
        else:
            self._scalar.load_text(choice)
        self.action_apply()

    def action_move_field(self, step: int) -> None:
        if self._initial is None:
            return
        if self._part == 'key' and step > 0:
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
        elif self._part == 'key' and self._resource == 'Test' and not self._scalar.text and (
            self._name_input.value.casefold().replace('_', ' ') in ('accepted values', 'relationships')
        ):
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
