"""Focusable pane handles; preferred sizes are independent of viewport clamping."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Literal

from textual import events
from textual.content import Content
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Button, TabbedContent

from .query_toolbar import shortcut

if TYPE_CHECKING:
    from .app import DataPugApp


class WorkspaceLayout:
    """Compact navigation is per viewport, not a change to the user's saved panes."""

    def __init__(self, app: DataPugApp) -> None:
        self.app = app
        self._drawer = False
        self._output = False
        self._editor_only = False
        self._source = ""
        self._drawer_focus: Widget | None = None

    @property
    def compact(self) -> bool:
        size = self.app.size
        return size.width <= 96 and size.height <= 27

    def apply(self) -> None:
        app = self.app
        body = app.query_one("#body")
        compact = self.compact
        if self._source != app._workspace_key:
            self._source = app._workspace_key
            self._drawer = self._output = self._editor_only = False
            self._drawer_focus = None
        explorer = app.query_one("#explorer-slot")
        editor = app.query_one("#editor-slot")
        output = app.query_one("#output-slot")
        handle = app.query_one("#editor-splitter")
        tabs = app.query_one("#result-tabs", TabbedContent)
        available = app.function_mode or tabs.display
        if not available:
            self._output = False
        if not compact:
            self._drawer = False
            self._editor_only = False
            self._drawer_focus = None
        elif not body.has_class("compact-workspace"):
            # On shrink keep the focused surface, not an old compact layout.
            self._output = available and output.has_focus_within
            self._drawer = explorer.has_focus_within
            # Release the inline cell widths the splitters applied on desktop.
            explorer.styles.width = None
            app.query_one("#assistant-slot").styles.width = None
        body.set_class(compact, "compact-workspace")
        default_explorer = app.query_one("#explorer-splitter", PaneSplitter).preferred_size == 36
        body.set_class(default_explorer and 97 <= app.size.width <= 135, "medium-explorer")
        body.set_class(default_explorer and app.size.width >= 140 and not app.function_mode
                       and any(w.display for w in app.query("#dbt-compiled-pane")), "wide-compare")
        from .app import AssistantSlot
        slot = app.query_one("#assistant-slot", AssistantSlot)
        sidebar = slot.auxiliary or (slot.view == "conversations"
                                     and (app.ai_panel.display or app.session.pane_visibility["ai"]))
        slot.display = sidebar and not (compact and self._drawer)
        app.query_one("#show-sidebar").display = not slot.display
        app.query_one("#ai-splitter").display = sidebar and not compact
        explorer.display = self._drawer if compact else app.session.pane_visibility["schema"]
        app.query_one("#show-explorer").display = not explorer.display
        app.query_one("#explorer-splitter").display = explorer.display and not compact
        app.query_one("#work-bench").display = not compact or not (self._drawer or sidebar)
        app.query_one("#compact-dbt-target").display = bool(
            (compact and (self._drawer or sidebar or self._output) or not app.query_one("#run-tools").display)
            and not app.function_mode and app.session.dbt_enabled and app.session.dbt_project_dir)
        editor.display = not compact or not self._output
        fits = self._fits_split_output()
        split = not compact or (fits and not self._editor_only)
        graph = app.lineage.visible and not app.lineage.editor_visible
        output.display = available and not graph and (split or self._output)
        handle.display = output.display
        editor_hidden = compact and not (editor.display and app.query_one("#work-bench").display)
        context = app.query_one("#editor-context")
        context.display = not graph
        context.set_class(self._output and compact, "output-active")
        native = app.query_one("#native-destination")
        native.set_class((editor_hidden or not app.query_one("#run-tools").display) and app.size.height > 12,
                         "context-only")
        focus = app.query_one("#compact-focus", Button)
        focus.display = compact and available and fits and not editor_hidden and app.size.width >= 52
        focus.label = "Split" if self._editor_only else "Focus"
        surface = app.query_one("#compact-surface", Button)
        surface.display = compact and available and not self._drawer and not sidebar
        if surface.display:
            destination = "Editor" if self._output else "Results"
            if not self._output and not output.display and app.size.width >= 55:
                active = tabs.active
                selected = app._data_tabs.get(active)
                outcome = selected["outcome"] if selected else app._main_outcome if active == "tab-results" else None
                if outcome and outcome.columns:
                    destination += f" · {len(outcome.rows):,} rows"
                elif outcome and outcome.error:
                    destination += " · Error"
                elif active and active != "tab-results":
                    destination = str(tabs.get_tab(active).label_text)
            surface.label = f"{shortcut(app, 'workspace_surface')} {destination}"
            surface.styles.width = Content.from_text(surface.label).cell_length + 2
        show_links = surface.display and app.size.width >= 70 and not app._workspace_query
        show_links = show_links and not app.editor.has_run_highlight and not app.query_one("#run-statement").display
        for key, action, label in (("explorer", "workspace_drawer", "Explorer"), ("runs", "runs", "Runs")):
            control = app.query_one(f"#compact-{key}", Button)
            control.display = show_links and (key != "runs" or app.session.dbt_enabled)
            control.label = f"{shortcut(app, action)} {label}"
            control.styles.width = Content.from_text(control.label).cell_length + 2
        # Keep both the column header and a data row above the horizontal scrollbar.
        short_output = compact and self._output and not self._drawer and not sidebar and app.size.height <= 12
        body.set_class(short_output and not app.session.dbt_enabled, "short-native-output")
        header = app.query_one("#document-header")
        header.set_class(compact and app.size.height <= 12, "single-line")
        header.set_class(editor_hidden, "context-only")
        header.set_class(app.size.width < 62, "narrow")
        if not output.display:
            editor.styles.height = "1fr"
        elif editor.display:
            # The hidden editor retained its desktop height while output was maximized.
            # Reclaim the context, splitter and grid rows before focusing the editor.
            splitter = app.query_one("#editor-splitter", PaneSplitter)
            splitter.refresh_size()
            app.call_after_refresh(splitter.refresh_size)
        self.sync_tab_alignment()
        app.call_after_refresh(self.sync_tab_alignment)

    def sync_tab_alignment(self) -> None:
        """Align the tab strip with the left edge of the query editor window."""
        app = self.app
        if not app.is_mounted:
            return
        header = app.query_one("#document-header")
        explorer = app.query_one("#explorer-slot")
        splitter = app.query_one("#explorer-splitter")
        bench = app.query_one("#work-bench")
        pin_bar = app.query_one("#page-pin-bar")
        fn_heading = app.query_one("#function-heading")
        target_x: int | None = None
        if not self.compact and explorer.display and bench.display:
            target_x = bench.region.x
            if target_x == 0:
                width = explorer.styles.width
                exp_w = int(width.value) if width is not None and width.is_cells else 36
                target_x = exp_w + (1 if splitter.display else 0)
            brand_mark = app.query_one("#brand-mark")
            brand_tools = app.query_one("#brand-tools")
            if header.has_class("narrow"):
                tools_w = ((brand_tools.outer_size.width + brand_tools.styles.margin.width)
                           if brand_tools.display and brand_tools.outer_size.width else 0)
                natural_x = header.styles.padding.left + tools_w
            else:
                laid_out = ((brand_mark.outer_size.width if brand_mark.display else 0)
                            + (brand_tools.outer_size.width if brand_tools.display else 0))
                if laid_out == 0:
                    brand_w = 15 if not header.has_class("single-line") else 3
                else:
                    mark_w = (brand_mark.outer_size.width + brand_mark.styles.margin.width) if brand_mark.display else 0
                    tools_w = (brand_tools.outer_size.width + brand_tools.styles.margin.width) if brand_tools.display else 0
                    brand_w = mark_w + tools_w
                natural_x = header.styles.padding.left + brand_w
            offset = max(0, target_x - natural_x)
        else:
            offset = 0
        margin = (0, 0, 0, offset)
        if pin_bar.styles.margin != margin:
            pin_bar.styles.margin = margin
        if fn_heading.styles.margin != margin:
            fn_heading.styles.margin = margin
        sidebar_w = 3 if app.query_one("#show-sidebar").display else 0
        bar_width = app.size.width - header.styles.padding.width - sidebar_w
        if target_x is not None:
            pin_bar_width = max(0, bar_width - target_x + header.styles.padding.left)
        else:
            brand_w = 3 if (header.has_class("narrow") or header.has_class("single-line")) else 15
            pin_bar_width = max(0, bar_width - brand_w)
        tab_w = 24 if header.has_class("narrow") else 30
        slots = min(3, max(1, len(app._open_pages)))
        lineage_w = 24 if app.query_one("#lineage-tab").display else 0
        spare = pin_bar_width - tab_w * slots - lineage_w
        # GUARD: Never hide #tab-new or #header-command; always keep New query and Command reachable.
        new = app.query_one("#tab-new", Button)
        new.display = True
        cmd = app.query_one("#header-command", Button)
        cmd.display = True
        if header.has_class("narrow") or spare < 12:
            new.label = "+"
            cmd.label = ">_"
        elif spare >= 23:
            new.label = "+ Query"
            cmd.label = ">_ Command"
        elif spare >= 19:
            new.label = "+ Query"
            cmd.label = ">_ Cmd"
        else:
            new.label = "+"
            cmd.label = ">_ Cmd"
        cmd.set_class(header.has_class("narrow") or spare < 16, "compact-cmd")
        links = app.query_one("#workspace-links")
        # Leave the first three fixed-width tab slots plus primary header actions clickable before shortcuts.
        links.display = not self.compact and spare >= 48
        app.query_one("#nav-lineage").display = app.session.dbt_enabled and not app.lineage.is_open
        app.query_one("#nav-runs").display = app.session.dbt_enabled
        app.query_one("#nav-git").display = app._sidebar.git.display

    def set_drawer(self, visible: bool) -> None:
        if self.compact:
            if visible and not self._drawer:
                self._drawer_focus = self.app.focused
            self._drawer = visible

    def close_drawer(self) -> None:
        self._drawer = False
        self.apply()
        previous, self._drawer_focus = self._drawer_focus, None
        if previous is not None and previous.is_mounted and previous.is_on_screen:
            previous.focus(scroll_visible=False)
        elif self.app.query_one("#assistant-slot").display:
            self.app.query_one("#sidebar-tabs").focus(scroll_visible=False)
        elif self._output:
            self._focus_output()
        else:
            self.app._focus_editor()

    def toggle_drawer(self) -> bool:
        if self._drawer:
            self.close_drawer()
            return False
        self.set_drawer(True)
        self.apply()
        self.app.query_one("#explorer-close").focus(scroll_visible=False)
        return True

    def _focus_output(self) -> None:
        app = self.app
        if app.function_mode:
            app.query_one("#fn-grid").focus(scroll_visible=False)
            return
        tabs = app.query_one("#result-tabs", TabbedContent)
        if tabs.active:
            pane = tabs.get_pane(tabs.active)
            target = (pane.query_one("#problems-output-list") if tabs.active == "tab-problems" else
                      next((widget for widget in pane.query(Widget) if widget.can_focus and widget.display), None))
            if target is not None:
                target.focus(scroll_visible=False)

    def _fits_split_output(self) -> bool:
        # GUARD: Keep split-output resizing available down to compact short terminals (>=14 rows)
        # so results never lock at maximized height and ignore drag or keyboard resizes.
        return not self.app.function_mode and self.app.size.height >= 14

    def can_split_output(self) -> bool:
        return self.compact and self._output and self._fits_split_output()

    def reveal_editor_for_resize(self) -> bool:
        if not self.can_split_output():
            return False
        self._editor_only = False
        self._output = False
        self.apply()
        return True

    def restore_maximized_output(self) -> None:
        if self.compact and not self._output and self.app.query_one("#output-slot").display:
            self._output = True
            self.apply()

    def show_output(self) -> None:
        if self.compact:
            self._drawer = False
            self._output = True
            self.apply()
            if self._output and self.app.query_one("#work-bench").display and not self.app._modal_open():
                self._focus_output()

    def show_editor(self) -> None:
        if self.compact:
            from .app import AssistantSlot
            slot = self.app.query_one("#assistant-slot", AssistantSlot)
            # Selecting a document in the drawer is not Escape: don't restore
            # a sidebar over the destination or retain the old focus target.
            if slot.auxiliary or (self._drawer and (self.app.ai_panel.display or self.app.session.pane_visibility["ai"])):
                slot.select_view(None)
            self._drawer_focus = None
            self._drawer = self._output = False
            self.apply()

    def toggle_editor_focus(self) -> None:
        if self.compact and self._fits_split_output():
            self._editor_only = not self._editor_only
            self.app._focus_editor()

    def toggle_surface(self) -> None:
        app = self.app
        if (self.compact and (self._drawer or self._output or app._sidebar.auxiliary)
                or app.query_one("#output-slot").has_focus_within):
            app._focus_editor()
        elif app.function_mode or app.query_one("#result-tabs").display:
            if self.compact:
                self.show_output()
            else:
                self._focus_output()


class PaneSplitter(Widget, can_focus=True):
    """Resize a sibling pane, emitting one persistence request per user action.

    Mount between the target and its flexible sibling. For a right/bottom target,
    pass ``reverse=True``. Set the saved preference with ``set_preferred_size``;
    call ``refresh_size`` after parent size or pane visibility changes. Sibling
    handles share the available space and never overwrite preferred sizes merely
    because the terminal shrank. ``min_remaining`` reserves room for each other
    visible, non-target sibling (normally the workbench or results).

    Handle ``Changed`` in the app with Session.update_settings(pane_sizes=...).
    On failure, display the error and restore the saved preference. This widget
    deliberately knows nothing about storage or application sessions.
    """

    DEFAULT_CSS = """
    PaneSplitter {
        width: 1;
        height: 1fr;
        background: $panel-lighten-2;
        hatch: vertical $foreground 65%;
    }
    PaneSplitter.horizontal {
        width: 1fr;
        height: 1;
        hatch: horizontal $foreground 65%;
    }
    PaneSplitter:hover, PaneSplitter:focus, PaneSplitter.dragging {
        background: $accent;
    }
    """

    class Changed(Message):
        """An explicit drag/key adjustment requests saving a preferred cell size."""

        def __init__(self, splitter: PaneSplitter, size: int) -> None:
            super().__init__()
            self.splitter = splitter
            self.setting_key = splitter.setting_key
            self.size = size

        @property
        def control(self) -> PaneSplitter:
            return self.splitter

    def __init__(
        self, pane_selector: str, dimension: Literal["width", "height"],
        setting_key: str, *, reverse: bool = False, min_size: int = 8,
        max_size: int = 1000, min_remaining: int | None = None,
        can_reveal_pane: Callable[[], bool] | None = None,
        reveal_pane: Callable[[], bool] | None = None,
        hide_pane: Callable[[], None] | None = None, **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        if dimension not in ("width", "height"):
            raise ValueError("Pane dimension must be width or height.")
        if not 1 <= min_size <= max_size <= 1000:
            raise ValueError("Pane bounds must satisfy 1 <= min <= max <= 1000.")
        if min_remaining is not None and min_remaining < 1:
            raise ValueError("Remaining pane space must be positive.")
        self.pane_selector = pane_selector
        self.dimension = dimension
        self.setting_key = setting_key
        self.reverse = reverse
        self.min_size = min_size
        self.max_size = max_size
        self.min_remaining = min_remaining if min_remaining is not None else (24 if dimension == "width" else 5)
        self._can_reveal_pane = can_reveal_pane
        self._reveal_pane = reveal_pane
        self._hide_pane = hide_pane
        self.preferred_size: int | None = None
        self._drag: tuple[int, int, int | None, bool] | None = None
        self.set_class(dimension == "height", "horizontal")
        axis = "horizontally" if self.dimension == "width" else "vertically"
        arrows = "Left/Right" if self.dimension == "width" else "Up/Down"
        self.tooltip = f"Drag {axis} to resize; focus and press {arrows} (Shift: 5 cells). Escape cancels a drag."

    @property
    def pane(self) -> Widget:
        parent = self.parent
        assert parent is not None
        return parent.query_one(self.pane_selector, Widget)

    def set_preferred_size(self, size: int) -> None:
        """Apply a saved cell preference without emitting a persistence request."""
        self.preferred_size = max(self.min_size, min(self.max_size, size))
        if self.is_mounted:
            self.refresh_size()

    def _space(self) -> tuple[list[PaneSplitter], int]:
        parent = self.parent
        assert isinstance(parent, Widget)
        children = [child for child in parent.children if child.display and child.styles.position != "absolute"]
        handles = [child for child in children if isinstance(child, PaneSplitter)
                   and child.dimension == self.dimension and child.pane.display]
        targets = {handle.pane for handle in handles}
        reserved = max((handle.min_remaining for handle in handles), default=self.min_remaining)
        available = getattr(parent.content_size, self.dimension)
        # Handles occupy one terminal cell. Target margins are outside their size.
        margins = sum(getattr(pane.styles.margin, self.dimension) for pane in targets)
        fixed_used = 0
        flex_others = 0
        for child in children:
            if child not in targets and child not in handles:
                size = getattr(child.styles, self.dimension)
                if size is not None and size.is_cells:
                    fixed_used += int(size.value)
                else:
                    flex_others += 1
        usable = max(0, available - len(handles) - margins - fixed_used)
        # GUARD: On very short terminals (e.g. 14-row splits), relax the reserved
        # sibling floor gracefully instead of clamping available < min_size and freezing
        # the results splitter solid. On normal terminals usable >= min_size + reserved,
        # so reserved stays exact.
        min_targets = sum(handle.min_size for handle in handles)
        if flex_others and usable < min_targets + flex_others * reserved:
            relaxed = min(reserved, max(3, (usable - min(min_targets, max(2, usable // 2))) // flex_others))
            available_for_targets = max(0, usable - flex_others * relaxed)
        else:
            available_for_targets = max(0, usable - flex_others * reserved)
        return handles, available_for_targets

    def _effective_min(self, handle: PaneSplitter, available: int) -> int:
        # GUARD: Never let min_size exceed available space and freeze a pane splitter.
        return handle.min_size if available >= handle.min_size else max(2, available // 2)

    def refresh_size(self) -> None:
        """Reclamp all sibling panes to the viewport, preserving their preferences."""
        parent = self.parent
        if not self.is_mounted or not isinstance(parent, Widget) or not self.display or not self.pane.display:
            return
        handles, available = self._space()
        if not handles or not getattr(parent.content_size, self.dimension):
            return
        sizes = []
        for handle in handles:
            if handle.preferred_size is None:
                handle.preferred_size = max(self._effective_min(handle, available), min(
                    handle.max_size, getattr(handle.pane.outer_size, handle.dimension),
                ))
            sizes.append(handle.preferred_size)
        minimums = [self._effective_min(handle, available) for handle in handles]
        if sum(sizes) > available:
            floor = sum(minimums)
            if floor >= available:
                sizes = [available * size // floor for size in minimums]
            else:
                extra = sum(size - minimum for size, minimum in zip(sizes, minimums))
                sizes = [minimum + (size - minimum) * (available - floor) // extra
                         for size, minimum in zip(sizes, minimums)]
        for handle, size in zip(handles, sizes):
            setattr(handle.pane.styles, handle.dimension, size)
        if self.dimension == "width" and self.pane_selector == "#explorer-slot":
            layout = getattr(self.app, "workspace_layout", None)
            if layout is not None:
                self.call_after_refresh(layout.sync_tab_alignment)

    def render(self) -> str:
        return ""

    def on_mount(self) -> None:
        self.call_after_refresh(self.refresh_size)

    def on_resize(self) -> None:
        self.call_after_refresh(self.refresh_size)

    def _coordinate(self, event: events.MouseEvent) -> int:
        return event.screen_x if self.dimension == "width" else event.screen_y

    def _adjust(self, size: int) -> None:
        handles, available = self._space()
        # GUARD: Use effective min so dragging/stepping works even on short terminals.
        min_self = self._effective_min(self, available)
        other_mins = sum(self._effective_min(handle, available) for handle in handles if handle is not self)
        maximum = max(min_self, available - other_mins)
        self.preferred_size = max(min_self, min(self.max_size, maximum, size))
        self.refresh_size()

    def _can_reveal(self) -> bool:
        return bool(self._can_reveal_pane is not None and self._reveal_pane is not None and self._can_reveal_pane())

    def step(self, delta: int) -> bool:
        """Adjust this splitter by ``delta`` cells along its axis, revealing a collapsed pane if allowed."""
        if not self.is_mounted or not self.display or delta == 0:
            return False
        signed = -delta if self.reverse else delta
        before = self.preferred_size
        if not self.pane.display:
            if signed <= 0 or not self._can_reveal():
                return False
            assert self._reveal_pane is not None
            if not self._reveal_pane() or not self.pane.display:
                return False
            self._adjust(self.min_size + max(0, signed - 1))
            if self.preferred_size is not None and self.preferred_size != before:
                self.post_message(self.Changed(self, self.preferred_size))
            return True
        current = getattr(self.pane.outer_size, self.dimension)
        self._adjust(current + signed)
        if self.preferred_size is not None and self.preferred_size != before:
            self.post_message(self.Changed(self, self.preferred_size))
            return True
        return getattr(self.pane.outer_size, self.dimension) != current

    @property
    def can_drag(self) -> bool:
        return self.pane.display or self._can_reveal()

    def on_mouse_down(self, event: events.MouseDown) -> None:
        # GUARD: A toolbar button embedded in the handle owns its click, not a resize,
        # while every non-button area on #editor-splitter / #output-controls MUST start a drag.
        if event.button != 1:
            return
        if self.app.mouse_captured is not self and (
            not self.can_drag or self.screen.get_focusable_widget_at(*event.screen_offset) is not self
        ):
            return
        event.stop()
        self.focus()
        was_hidden = not self.pane.display
        start_size = 0 if was_hidden else getattr(self.pane.outer_size, self.dimension)
        self._drag = (self._coordinate(event), start_size, self.preferred_size, was_hidden)
        self.capture_mouse()
        self.add_class("dragging")

    def _drag_to(self, event: events.MouseEvent) -> None:
        if self._drag is None:
            return
        origin, size, previous, was_hidden = self._drag
        delta = self._coordinate(event) - origin
        signed = -delta if self.reverse else delta
        if was_hidden:
            event.stop()
            if signed > 0:
                if not self.pane.display:
                    if not self._can_reveal() or self._reveal_pane is None or not self._reveal_pane() or not self.pane.display:
                        self._cancel_drag()
                        return
                self._adjust(size + signed)
            else:
                if self.pane.display and self._hide_pane is not None:
                    self._hide_pane()
                self.preferred_size = previous
            return
        if not self.pane.display:
            self._cancel_drag()
            return
        event.stop()
        if delta == 0:
            self.preferred_size = previous
            self.refresh_size()
        else:
            self._adjust(size + signed)

    def on_mouse_move(self, event: events.MouseMove) -> None:
        self._drag_to(event)

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if self._drag is None or event.button != 1:
            return
        event.stop()
        _, _, previous, was_hidden = self._drag
        if not was_hidden and not self.pane.display:
            self._cancel_drag()
            return
        self._drag_to(event)
        if self._drag is None:
            return
        self._drag = None
        self.release_mouse()
        self.remove_class("dragging")
        if self.pane.display and self.preferred_size is not None and self.preferred_size != previous:
            self.post_message(self.Changed(self, self.preferred_size))

    def _cancel_drag(self) -> None:
        if self._drag is not None:
            _, _, self.preferred_size, was_hidden = self._drag
            self._drag = None
            self.release_mouse()
            self.remove_class("dragging")
            if was_hidden and self.pane.display and self._hide_pane is not None:
                self._hide_pane()
            elif self.pane.display:
                self.refresh_size()

    def on_mouse_release(self) -> None:
        self._cancel_drag()

    def on_hide(self) -> None:
        self._cancel_drag()

    def on_unmount(self) -> None:
        self._cancel_drag()

    def on_key(self, event: events.Key) -> None:
        if not self.has_focus or (not self.pane.display and not self._can_reveal()):
            return
        if event.key == "escape" and self._drag is not None:
            self._cancel_drag()
        else:
            keys = ("left", "right") if self.dimension == "width" else ("up", "down")
            key = event.key.removeprefix("shift+")
            if key not in keys:
                return
            delta = (-1 if key == keys[0] else 1) * (5 if event.key.startswith("shift+") else 1)
            self.step(delta)
        event.stop()
        event.prevent_default()
