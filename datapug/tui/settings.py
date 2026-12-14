"""Settings workspace: persistent sidebar navigation and central category details.

Rows read live state whenever a category is drawn. Changes apply to the IDE
immediately; connection and provider forms retain their explicit Add/Save steps.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from textual import events, on
from textual.app import App as TextualApp, ComposeResult
from textual.binding import Binding, BindingType
from textual.content import Content
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Checkbox, Input, Link, OptionList, Select, Static, Switch, TextArea
from textual.widgets.option_list import Option

from datapug.ai import client as ai_client
from datapug.ai.client import AIConfig
from datapug.ai.config import YOLO_AUTO_PRESET, import_yolo_config
from datapug.ai.omp_rpc import check_omp_runtime
from datapug.ai.sandbox import detect_sandbox_backend
from datapug.ai.tasks import list_skills
from datapug.credentials import CredentialError
from datapug.dbt import DbtError
from datapug.dbt_preferences import POST_AI_HOOKS
from datapug.dbt_run import UV_RUN_DBT_RUNTIME, find_dbt_runtime
from datapug.keybindings import (
    DEFAULT_COMPLETION_KEYS, KEYBINDING_SCOPES, SCOPE_LABELS,
    key_identities, key_identity, key_label, validate_binding_key,
)
from datapug.omp_bundle import OMP_VERSION
from datapug.storage import AI_EXECUTION_MODES, MAX_QUERY_TIMEOUT
from datapug.themes import THEMES, theme_label

from .add_source import AddSourceModal
from .dbt import DBTScreen, DbtFilesTree
from .editing import DraftTextArea
from .formatting_settings import FormattingSettings
from .palette import CompletionTextArea, EditorPane, prompt

if TYPE_CHECKING:
    from .app import DataPugApp

_EDITOR_BINDINGS = (*EditorPane.BINDINGS, *CompletionTextArea.BINDINGS)

# Sidebar order is also the keyboard navigation order.
MENUS: dict[str, str] = {
    "general": "General",
    "menus": "Show/Hide Menus",
    "theme": "Theme",
    "values": "Value cache",
    "sources": "Data source",
    "workspace": "Workspace Settings",
    "dbt-preferences": "DBT preferences",
    "formatting": "Code Formatting",
    "autocomplete": "Auto Complete",
    "ai_providers": "AI · Providers & Models",
    "ai_runtime": "AI · Runtime & Sandbox",
    "ai_permissions": "AI · Data & Execution",
    "ai_assistance": "AI · Assistance & Skills",
    "ai_usage": "AI · Usage",
    "keys": "Keybindings",
}

_EXECUTION_MODE_LABELS: dict[str, str] = {
    "trusted_host": "Trusted host (default · host shell & direct commands)",
    "overlay": "Confined overlay (no shell · approval prompts)",
    "sandbox": "Container sandbox (Docker/Podman)",
}

_UPDATE_CHOICES = (
    ("off", "Updates: Off"),
    ("notify", "Updates: Check and notify"),
    ("auto", "Updates: Automatically install after normal exit"),
)

_POST_HOOKS_LABEL = "Post AI Code Assistance Hooks"

# Model section, stored preference, default choice, opted-in choice.
_MODEL_SECTIONS = (
    ("Model config", "config_header", "Inherit project configuration", "Allow inline config()"),
    ("Inputs", "source_ctes", "Use source() and ref() directly", "Use named input CTEs"),
    ("Transformations", "transform_ctes", "Keep the query structure", "Prefer named transformation CTEs"),
    ("Output", "final_cte", "Keep the output query", "Select from a named final CTE"),
    ("Comments", "section_comments", "Keep existing comments only", "Add short section labels"),
)

@dataclass(frozen=True)
class Row:
    """One menu row: what it reads as, and what selecting it does."""

    label: str
    detail: str = ""
    # pane | intellisense | entry-screen | default-rows | value-cache | value-limit | clear-values |
    # source | ai | ai-auto-accept | ai-sample-data | ai-schema-refreshes | add-source.
    # completion-key edits one IntelliSense binding; other shortcut rows are read-only.
    action: str = ""
    value: str = ""


def ai_usage_rows(stats: dict) -> list[Row]:
    rows = []
    for kind, label in (("chat", "Chat"), ("inline", "Inline completion"), ("utility", "Utilities")):
        counts = stats[kind]
        requests = counts["requests"]
        turns = f'{counts["turns"]:,} turns · ' if kind == "chat" else ""
        manual, automatic = counts["manual_accepts"], counts["auto_accepts"]
        legacy = counts["accepts"] - manual - automatic
        breakdown = f"{manual:,} manual, {automatic:,} automatic" + (f", {legacy:,} legacy unclassified" if legacy else "")
        rows.append(Row(f"Workspace AI usage · {label}",
                        f'{turns}{requests:,} requests · {counts["accepts"]:,} accepts ({breakdown}) · '
                        f'{requests - counts["usage_requests"]:,} requests without reported usage'))
        totals = []
        for field, name in (("prompt_tokens", "Prompt"), ("completion_tokens", "Completion"), ("total_tokens", "Total")):
            reports = counts[field + "_requests"]
            value = f'{counts[field]:,}' if reports else "not reported"
            totals.append(f"{name} {value} ({reports:,}/{requests:,} requests)")
        rows.append(Row(f"{label} · reported tokens", " · ".join(totals)))
    return rows


def binding_tooltip(bindings: Sequence[BindingType], action: str, *, context: str = "", description: str = "") -> str:
    """Describe an actual binding, with its focus scope when it is local."""
    matches = [
        binding if isinstance(binding, Binding) else Binding(binding[0], binding[1], binding[2] if len(binding) > 2 else "")
        for binding in bindings
        if (binding.action if isinstance(binding, Binding) else binding[1]) == action
    ]
    if not matches:
        return ""
    keys = " / ".join(
        binding.key_display or "+".join(part.title() for part in binding.key.split(",")[0].split("+"))
        for binding in matches
    )
    return f"{description or matches[0].description} · {keys}" + (f" · {context}" if context else "")


@dataclass(frozen=True)
class BindingEntry:
    binding: Binding
    scope: str
    group: str
    editable: bool
    app_binding: bool = False


_WORKSPACE_MENUS = {
    "Results", "Find / Replace", "AI", "Page Details", "Explorer", "Sidebar",
    "Page / Conversation lists", "dbt Files",
}


def _app_overlaps(command: BindingEntry, other: BindingEntry) -> bool:
    """Mirror DataPugApp.check_action gates, independent of the Settings section."""
    if other.app_binding:
        return True  # Textual replaces colliding keys on the same binding map.
    if command.binding.id in {"app_close_output", "app_close_result_tab"}:
        return other.group == "Results"
    if other.scope == "menus" and other.group not in _WORKSPACE_MENUS:
        return False  # A modal owns the keyboard.
    if command.scope == "global":
        return other.scope != "menus" or command.binding.priority
    if other.scope == "query_intellisense_closed":
        return True
    if not command.binding.priority:
        return False
    if other.scope == "query_intellisense_open" or other.group == "Lineage editor":
        return True

    # These editor commands dispatch from the app *before* the focused pane.
    # Include transient states (e.g. Cancel while busy), not just current focus.
    action = command.binding.action.partition("(")[0]
    if action == "cancel_operation":
        return True
    if action in {"run", "run_default", "run_selected", "run_or_chat", "compile"}:
        if other.group in {"AI", "Sidebar"}:
            return action in {"run_or_chat", "compile"}
        return other.group not in {"Lineage canvas", "Lineage code preview"}
    if other.group == "Find / Replace":
        return action in {"find_sql", "save_file", "format_sql", "query_sections"}
    return other.group == "Results" and action == "find_sql"


def _bindings_overlap(left: BindingEntry, right: BindingEntry) -> bool:
    if left.app_binding:
        return _app_overlaps(left, right)
    if right.app_binding:
        return _app_overlaps(right, left)
    if left.scope == right.scope:
        return left.group == right.group
    # Non-priority editing keys (including Tab to indent) remain fallbacks when
    # IntelliSense doesn't consume the key.
    if left.scope == "query_intellisense_open":
        return right.scope == "query_intellisense_closed" and right.binding.priority
    if right.scope == "query_intellisense_open":
        return left.scope == "query_intellisense_closed" and left.binding.priority
    return False


def binding_catalog() -> list[BindingEntry]:
    """Collect widget bindings organized by pane state scope."""
    from .ai import AIDiagnosticsScreen, AIPanel, DeleteOptionList
    from .app import AssistantSlot, DataPugApp, EditorSlot, ExplorerSlot, OutputSlot
    from .diff_view import (
        BranchCompareScreen,
        DbtBuildSelectorScreen,
        InitGitScreen,
        LineageDiffPopup,
        OrphanedReviewScreen,
    )
    from .editor_tools import FindBar
    from .lineage_canvas import DagView, LineageCanvas
    from .lineage_inspector import DbtLineage
    from .lineage_workspace import LineageAIPromptScreen, LineageActions, LineageCodePopup, LineageEditorWindow
    from .page_details import CopyPageScreen, PageDetails
    from .query_editor import QueryTextArea
    from .query_toolbar import QueryActions
    from .results import ExportModal, ResultsTable

    app_bindings = tuple(Binding.make_bindings(DataPugApp.BINDINGS))
    editor_app_bindings = tuple(b for b in app_bindings if b.id and b.id.startswith("editor_"))
    global_app_bindings = tuple(b for b in app_bindings if not (b.id and b.id.startswith("editor_")))

    sources: tuple[tuple[str, str, Sequence[BindingType]], ...] = (
        # 1. Query Editing — Intellisense Window Open
        ("query_intellisense_open", "IntelliSense", EditorPane.BINDINGS),
        # 2. Query Editing — Intellisense Window Closed
        ("query_intellisense_closed", "SQL editor", CompletionTextArea.BINDINGS),
        ("query_intellisense_closed", "SQL editor", QueryTextArea.BINDINGS),
        ("query_intellisense_closed", "SQL editor", EditorSlot.BINDINGS),
        ("query_intellisense_closed", "SQL editor", editor_app_bindings),
        # 3. Lineage
        ("lineage", "Lineage canvas", DagView.BINDINGS),
        ("lineage", "Lineage canvas", LineageCanvas.BINDINGS),
        ("lineage", "Lineage inspector", DbtLineage.BINDINGS),
        # 4. Menus
        ("menus", "Page Details", PageDetails.BINDINGS),
        ("menus", "Explorer", ExplorerSlot.BINDINGS),
        ("menus", "Sidebar", AssistantSlot.BINDINGS),
        ("menus", "Find / Replace", FindBar.BINDINGS),
        ("menus", "Results", ResultsTable.BINDINGS),
        ("menus", "Results", OutputSlot.BINDINGS),
        ("menus", "AI", AIPanel.BINDINGS),
        ("menus", "Page / Conversation lists", DeleteOptionList.BINDINGS),
        ("menus", "dbt Files", DbtFilesTree.BINDINGS),
        ("menus", "Settings", SettingsScreen.BINDINGS),
        ("menus", "Actions menu", QueryActions.BINDINGS),
        ("menus", "Add source", AddSourceModal.BINDINGS),
        ("menus", "Export", ExportModal.BINDINGS),
        ("menus", "dbt settings", DBTScreen.BINDINGS),
        ("menus", "Default rows", DefaultRowsScreen.BINDINGS),
        ("menus", "Value cache limit", ValueCacheLimitScreen.BINDINGS),
        ("menus", "AI provider", AIProviderScreen.BINDINGS),
        ("menus", "Post AI hooks", PostAIHooksScreen.BINDINGS),
        ("menus", "AI logs", AIDiagnosticsScreen.BINDINGS),
        ("menus", "Copy page", CopyPageScreen.BINDINGS),
        ("menus", "Lineage actions", LineageActions.BINDINGS),
        ("menus", "Lineage AI prompt", LineageAIPromptScreen.BINDINGS),
        ("menus", "Branch compare", BranchCompareScreen.BINDINGS),
        ("menus", "dbt build selector", DbtBuildSelectorScreen.BINDINGS),
        ("menus", "AI review recovery", OrphanedReviewScreen.BINDINGS),
        ("menus", "Initialize Git", InitGitScreen.BINDINGS),
        ("lineage", "Lineage code preview", LineageCodePopup.BINDINGS),
        ("lineage", "Lineage editor", LineageEditorWindow.BINDINGS),
        ("lineage", "Lineage diff inspector", LineageDiffPopup.BINDINGS),
        # 5. Global
        ("global", "Global", global_app_bindings),
        # Only what the framework still answers to: `IdeScreen` drops Textual's
        # tab/shift+tab focus keys, so listing them would be a lie.
        ("global", "Textual", TextualApp.BINDINGS),
    )
    entries: list[BindingEntry] = []
    seen_ids: set[str] = set()
    for scope, group, raw in sources:
        app_binding = scope == "global" or raw is editor_app_bindings
        for spec in raw:
            # make_bindings splits aliases; deduplicating by ID afterwards would
            # silently drop all but the first key from conflict checks and Default.
            if isinstance(spec, Binding):
                binding = spec
            elif len(spec) == 3:
                binding = Binding(*spec)
            else:
                continue  # Two-item bindings have no description.
            if not binding.description:
                continue
            if binding.id is not None:
                if binding.id in seen_ids:
                    continue
                seen_ids.add(binding.id)
                entries.append(BindingEntry(binding, scope, group, True, app_binding))
            else:
                # Multi-key aliases (`ctrl+c,super+c`) without an ID are framework defaults.
                if "," in str(binding.key):
                    continue
                entries.append(BindingEntry(binding, scope, group, False, app_binding))
    return entries


def binding_rows(completion_keys: dict[str, str], keybindings: dict[str, str] | None = None) -> list[Row]:
    """Describe effective shortcuts grouped by pane state scope."""
    overrides = keybindings or {}
    effective = {**completion_keys, **overrides}
    custom_count = (
        sum(1 for key, value in completion_keys.items()
            if key in DEFAULT_COMPLETION_KEYS and key_identity(value) != key_identity(DEFAULT_COMPLETION_KEYS[key]))
        + len(overrides)
    )
    rows: list[Row] = [
        Row(
            "Restore Defaults",
            f"{custom_count} customized · reset all keybindings to defaults"
            if custom_count else "All keybindings are at defaults",
            "restore-default-keys",
        )
    ]
    catalog = binding_catalog()
    for scope_key, scope_title in KEYBINDING_SCOPES:
        scope_entries = [entry for entry in catalog if entry.scope == scope_key]
        if not scope_entries:
            continue
        rows.append(Row(f"── {scope_title} ──", "", "section", scope_key))
        for entry in scope_entries:
            binding = entry.binding
            if entry.editable and binding.id is not None:
                active_key = effective.get(binding.id, binding.key)
                modified = key_identities(active_key) != key_identities(binding.key)
                detail = f"{binding.description} · {entry.group}" + (" · customized" if modified else "")
                rows.append(Row(key_label(active_key), detail, "edit-key", binding.id))
            else:
                rows.append(Row(binding.key_display or key_label(str(binding.key)),
                                f"{binding.description} · {entry.group}"))
    return rows


class SettingsScreen(ModalScreen[None]):
    """The `\\settings` menu; every change lands in the IDE behind it at once."""

    BINDINGS = [
        Binding("escape", "back", "Back", id="settings_back"),
        Binding("left", "sidebar", "Categories", show=False),
        Binding("right", "details", "Details", show=False),
    ]

    def __init__(self, ide: "DataPugApp", *, menu: str = "general", **kwargs) -> None:
        super().__init__(**kwargs)
        self.ide = ide
        self.menu = menu
        if self.menu not in MENUS:
            self.menu = "general"
        self.rows: list[Row] = []
        self._omp_check_status: str = "Select to check local OMP CLI and protocol v2"
        self._sandbox_check_status: str = "Select to inspect Docker/Podman sandbox backend"

    @property
    def session(self):
        """The session whose state the menu reads and writes."""
        return self.ide.session

    def compose(self) -> ComposeResult:
        with Vertical(id="settings"):
            yield Static("Settings", id="settings-title")
            with Horizontal(id="settings-workspace"):
                with Vertical(id="settings-sidebar-pane"):
                    yield Static("CATEGORIES", id="settings-nav-title")
                    yield OptionList(
                        *(Option(label, id=name) for name, label in MENUS.items()),
                        id="settings-sidebar",
                    )
                with Vertical(id="settings-content"):
                    yield Static("", id="settings-heading")
                    yield Static("", id="settings-description", markup=False)
                    with Horizontal(id="workspace-dbt-setting"):
                        yield Static("Enable dbt", id="workspace-dbt-label")
                        yield Switch(self.session.dbt_enabled, animate=False, id="workspace-dbt-enabled",
                                     tooltip="Enable dbt for this source workspace")
                    yield OptionList(id="settings-menu")
                    yield FormattingSettings(
                        self.session,
                        self.ide.active_sql_editor().dialect,
                        on_repo_change=self.ide._refresh_repo_formatting,
                    )
            yield Static("", id="settings-hint")

    def on_mount(self) -> None:
        sidebar = self.query_one("#settings-sidebar", OptionList)
        sidebar.highlighted = sidebar.get_option_index(self.menu)
        if self.menu == "theme":
            self.action_details()
        else:
            sidebar.focus()
        self._draw()

    # -- drawing ------------------------------------------------------------

    def _draw(self, highlight: int = 0) -> None:
        """Draw the current menu from live state, with one row highlighted.

        Named `_draw`, not `_render`: `Widget._render` is Textual's own hook for
        the visual a widget paints, and a screen has to leave it alone.
        """
        self.rows = self._row_source()
        formatting = self.query_one(FormattingSettings)
        formatting.display = self.menu == "formatting"
        if formatting.display:
            formatting.follow_active_dialect(self.ide.active_sql_editor().dialect)
            formatting.refresh_repo_status()
        self.query_one("#workspace-dbt-setting").display = self.menu == "workspace"
        switch = self.query_one("#workspace-dbt-enabled", Switch)
        with switch.prevent(Switch.Changed):
            switch.value = self.session.dbt_enabled
        menu = self.query_one("#settings-menu", OptionList)
        menu.display = bool(self.rows)
        menu.clear_options()
        menu.add_options(
            [Option(self._row_prompt(row), id=f"row-{index}", disabled=row.action == "section")
             for index, row in enumerate(self.rows)]
        )
        if self.rows:
            menu.highlighted = min(max(highlight, 0), len(self.rows) - 1)
        self.query_one("#settings-heading", Static).update(MENUS[self.menu])
        description_widget = self.query_one("#settings-description", Static)
        description_widget.display = self.menu != "formatting"
        hint = self.query_one("#settings-hint", Static)
        hint.display = description_widget.display
        if formatting.display:
            return
        descriptions = {
            "general": "Startup, software updates, result page size, and the active PostgreSQL workspace's manual query timeout.",
            "menus": "Show or hide workspace panes without changing your document.",
            "theme": "Choose a palette with Enter or a click. Colors change immediately and are saved for next time. "
                     "Nord is the default palette.",
            "values": "Completion uses bounded samples from query results and explicit distinct reads. "
                      "Only Ctrl+Space or explorer inspection can fetch missing values. "
                      "Values never go to disk and are cleared at exit. Changing these settings clears cached values.",
            "sources": "Connect PostgreSQL, Cloudflare D1 or a local Parquet file. SQL dialect and engine version follow the selected source.",
            "workspace": "Create an empty dbt project, or enable dbt to open an existing project. Disabling dbt keeps your drafts and settings.",
            "dbt-preferences": f"Model sections for dbt chat in {self.session.source.display}. Changes apply to new drafts only.",
            "autocomplete": "SQL completion preferences apply to all source dialects.",
            "ai_providers": (
                "Provider forms require Save & use to activate changes. Custom OpenAI-compatible endpoints "
                "and full /chat/completions URLs stay routed through DataPug's loopback forwarder; keys and "
                "headers never enter OMP config files, CLI arguments, or sandboxes. Effort controls model reasoning."
            ),
            "ai_runtime": (
                "OMP runs locally as a protocol v2 orchestrator with --no-tools isolation. "
                "Confined overlay (default) needs no Docker and provides full multi-file read/search/edit authoring. "
                "Container sandbox adds isolated shell execution and never silently falls back to the host. "
                "Trusted host is an explicit opt-in with local-account access (provider secrets remain scrubbed)."
            ),
            "ai_permissions": (
                "Permission toggles save immediately. Share schema metadata controls AI metadata lookups, not IDE indexing. "
                "Validate proposed SQL and Allow read-only SQL execution apply to native SQL checks only. "
                "Post AI dbt hooks require separate explicit authorization and still block protected targets. "
                "Disabling reads does not retract data already sent in an earlier chat."
            ),
            "ai_assistance": (
                "Automatically applied edits can create and update dbt project files, never function definitions or DB runs. "
                "AI completion while typing sends the current SQL window and permitted cached schema after a 750ms pause; "
                "it never samples rows or auto-applies; F4 or Ctrl+Shift+Space requests it manually. "
                "Auto-document page details sends only query text after a successful run on blank pages."
            ),
            "ai_usage": (
                "Per-workspace request, acceptance, and provider-reported token counts across Chat, Inline completion, "
                "and Utilities (including Dreams explanations). Unreported provider counts stay unknown, never zero."
            ),
            "keys": "Shortcuts are scoped by pane state: Query Editing (Intellisense Open / Closed), "
                    "Lineage, Menus, and Global. Select any editable shortcut to change it, or choose "
                    "Restore Defaults to reset all custom keybindings. Keys can be reused across non-overlapping scopes.",
        }
        description_widget.update(
            descriptions[self.menu] if self.menu == "dbt-preferences" else
            f"{descriptions[self.menu]}\nSettings: {self.session.settings_path}\n"
            "Credentials use the system keyring when remembered. Workspaces and chats remain plaintext."
            + (f"\n{self.session.credential_warning}" if self.session.credential_warning else "")
        )
        action = {
            "general": "enter / click toggle or edit",
            "menus": "enter / click toggle",
            "theme": "enter / click apply and save theme",
            "values": "enter / click toggle, edit or clear",
            "sources": "enter / click select, add, edit or clone",
            "workspace": "space toggle dbt · ↓ project actions · enter open or create",
            "dbt-preferences": "enter / click change choice",
            "autocomplete": "enter / click toggle",
            "ai_providers": "enter / click edit provider",
            "ai_runtime": "enter / click check, toggle or edit",
            "ai_permissions": "enter / click toggle or edit",
            "ai_assistance": "enter / click toggle or inspect",
            "ai_usage": "read-only workspace usage summary",
            "keys": "enter / click edit shortcut or restore defaults",
        }[self.menu]
        hint.update(f"↑↓ navigate · {action} · tab switch panel · esc back / close")

    def _row_prompt(self, row: Row) -> Content:
        if row.action != "theme":
            return prompt(row.label, row.detail)
        theme = THEMES[row.value]
        swatches = Content.assemble(*(
            ("  ", f"on {color}" if color else "") for color in
            (theme.background, theme.surface, theme.primary, theme.secondary, theme.accent)
        ))
        return Content.assemble(swatches, "  ", prompt(row.label, row.detail))

    def _row_source(self) -> list[Row]:
        if self.menu == "theme":
            return [
                Row(theme_label(name),
                    ("active · " if name == self.ide.theme else "") + ("dark" if theme.dark else "light"),
                    "theme", name)
                for name, theme in THEMES.items()
            ]
        if self.menu == "menus":
            return [
                Row(
                    title,
                    "visible" if self.ide.pane_visible(name) else "hidden",
                    "pane",
                    name,
                )
                for name, title in self.ide.PANE_TITLES.items()
            ]
        if self.menu == "values":
            return [
                Row("Cache column values", "on" if self.session.value_cache_enabled else "off", "value-cache"),
                Row("Values per column", str(self.session.value_cache_limit), "value-limit"),
                Row("Clear cache", f"{self.session.cached_value_columns} cached columns", "clear-values"),
            ]
        if self.menu == "keys":
            return binding_rows(self.session.completion_keys, self.session.keybindings)
        if self.menu == "formatting":
            return []
        if self.menu == "autocomplete":
            return [
                Row("IntelliSense", "on" if self.session.intellisense else "off", "intellisense"),
                Row("Automatically add FROM", "on" if self.session.completion_auto_from else "off", "completion-auto-from"),
                Row("Automatically add CTE FROM", "on" if self.session.completion_auto_cte_from else "off",
                    "completion-auto-cte-from"),
                Row("Qualify columns", "always" if self.session.completion_qualify_columns else "when needed",
                    "completion-qualify-columns"),
            ]
        if self.menu == "sources":
            actions = [Row("Add data source", "PostgreSQL, Cloudflare D1 or Local Parquet", "add-source")]
            if self.session.connection_templates():
                actions.append(Row("Edit connection…", "Update an existing workspace's connection", "edit-source"))
                actions.append(Row("Clone connection…", "Use a workspace's connection settings as a template", "clone-source"))
            return actions + [
                Row(
                    label,
                    "active" if source_id == self.session.active_id else
                    f"{len(self.session.sources[source_id].datasets)} tables" if source_id in self.session.sources else
                    "project only" if source_id.startswith("dbt:") else "select to reconnect",
                    "source",
                    source_id,
                )
                for label, source_id in self.session.source_options()
            ]
        if self.menu == "dbt-preferences":
            prefs = self.session.dbt_preferences
            return [Row(label, enabled if getattr(prefs, key) else default, "dbt-preference", key)
                    for label, key, default, enabled in _MODEL_SECTIONS]
        if self.menu == "workspace":
            options = self.session.dbt_target_settings(self.session.dbt_project_dir)
            is_postgres = (
                self.session.connection_templates().get(self.session.source_key(), {}).get("kind") == "postgres-live"
            )
            profile_detail = (
                "create a private PostgreSQL profiles.yml or add an output from this connection"
                if is_postgres and self.session.dbt_project_dir
                else "choose Project Home first, then generate a private PostgreSQL output"
                if is_postgres
                else "switch to a PostgreSQL workspace first"
            )
            using_uv_run = self.session.dbt_runtime_path.strip() == UV_RUN_DBT_RUNTIME
            runtime_detail = (
                "uv run dbt (Use uv run dbt is on)"
                if using_uv_run
                else self.session.dbt_runtime_path or "Auto-detect dbt Core"
            )
            existing = [
                Row("Open & Save Project Home", self.session.dbt_project_dir or "not configured", "dbt"),
                Row("Path to dbt Profiles", options.profiles_path or "dbt profile discovery", "dbt", "dbt-profiles-path"),
                Row("Create dbt profile / add output…", profile_detail, "dbt-manage-profile"),
                Row("dbt target for this workspace", options.override or "follow dbt default", "dbt", "dbt-target-override"),
                Row("Use uv run dbt", "on · runs dbt via uv in Project Home" if using_uv_run else "off", "dbt-use-uv-run"),
                Row("dbt Runtime Override", runtime_detail, "dbt", "dbt-runtime-path"),
                Row("Default sources YAML", self.session.dbt_sources_path or "sources.yml in the first model path",
                    "dbt", "dbt-sources-path"),
            ] if self.session.dbt_enabled else []
            if self.session.dbt_enabled and self.session.dbt_project_dir:
                cfg = self.session.cached_repo_formatting()
                mode = self.session.repo_formatter_mode
                if mode == "native":
                    fmt_detail = "Built-in DataPug only (repo config ignored)"
                elif cfg is not None and cfg.is_repo_managed:
                    status = (
                        "CLI trusted" if (cfg.executable and self.session.is_formatter_trusted(cfg.trust_fingerprint))
                        else "CLI found · needs trust" if cfg.executable
                        else "CLI not installed · style matched"
                    )
                    fmt_detail = f"{mode} · {cfg.summary} · {status}"
                else:
                    fmt_detail = f"{mode} · built-in DataPug (no .sqlfluff / sqlfmt detected)"
                existing.append(Row("Repo SQL Formatter", fmt_detail, "open-formatting"))
                trusted_fmts = self.session.trusted_formatter_fingerprints()
                if trusted_fmts:
                    existing.append(Row(
                        "Revoke trusted formatter CLIs",
                        f"{len(trusted_fmts)} trusted workspace fingerprint(s)",
                        "revoke-formatters",
                    ))
            return [Row("New dbt project", "create an empty project and open a query", "dbt-setup"), *existing]
        if self.menu == "ai_providers":
            config = self.session.ai_config
            rows = [
                Row("Providers", next((profile["name"] for profile in self.session.ai_providers
                                       if profile["id"] == self.session.active_ai_provider), "not configured"),
                    "ai", "ai-provider"),
                Row("Endpoint", config.base_url or "not configured", "ai", "ai-base-url"),
                Row("Model", config.model or "not configured", "ai", "ai-model"),
                Row("Max output tokens", str(config.max_output_tokens or "Auto"), "ai", "ai-max-output-tokens"),
                Row("Default effort", config.effort or "provider default", "ai", "ai-effort"),
                Row("Request streaming token usage", "on" if config.request_usage else "automatic for OpenAI only", "ai", "ai-request-usage"),
                Row("API key", "configured" if config.api_key else "not set", "ai", "ai-api-key"),
                Row("Request headers", "configured" if config.headers else "not set", "ai", "ai-headers"),
                Row("Maximum attempts", str(config.max_attempts), "ai", "ai-attempts"),
                Row("Request timeout", f"{config.timeout:g} seconds · provider idle & DB checks", "ai", "ai-timeout"),
            ]
            return rows
        if self.menu == "ai_runtime":
            mode = self.session.ai_execution_mode()
            roots = self.session.ai_additional_roots()
            return [
                Row("Check OMP runtime", self._omp_check_status, "ai-check-omp"),
                Row("OMP binary override", self.session.omp_bin or f"Managed OMP {OMP_VERSION} (bundled / auto-download)", "ai-omp-bin"),
                Row("Workspace execution mode", _EXECUTION_MODE_LABELS.get(mode, mode), "ai-execution-mode"),
                Row("Container sandbox backend", self._sandbox_check_status, "ai-recreate-sandbox"),
                Row(
                    "Sandbox & task limits",
                    f"{self.session.ai_sandbox_cpus} CPU · {self.session.ai_sandbox_memory_mb} MiB · "
                    f"{self.session.ai_sandbox_command_timeout}s cmd · "
                    + (
                        f"{self.session.ai_task_elapsed_seconds}s active task"
                        if self.session.ai_task_elapsed_seconds
                        else "unlimited active task"
                    ),
                    "ai-sandbox-limits",
                ),
                Row(
                    "Sandbox network access",
                    ("on · container may access network" if self.session.ai_sandbox_network()
                     else "off · --network none (default)"),
                    "ai-sandbox-network",
                ),
                Row(
                    "Isolated validation target",
                    self.session.ai_isolated_target() or "none configured",
                    "ai-isolated-target",
                ),
                Row(
                    "Additional file roots",
                    f"{len(roots)} granted root(s): {', '.join(roots[:3])}" if roots
                    else "none (linked dbt project and current drafts only)",
                    "ai-additional-roots",
                ),
            ]
        if self.menu == "ai_permissions":
            config = self.session.ai_config
            return [
                Row("Share schema metadata and allow refresh",
                    "on · AI tools, completion and doc descriptions may read schema"
                    if self.session.ai_allow_schema_refreshes else "off · schema metadata withheld from AI",
                    "ai-schema-refreshes"),
                Row("Allow Sample Data", "on" if self.session.ai_allow_sample_data else "off", "ai-sample-data"),
                Row("Sample records per read", f"{config.sample_rows} · bounds sample and check result rows",
                    "ai-sample-rows"),
                Row("Allow Query History in Chat", ("on" if self.session.chat_history_grant() is not None else "off")
                    + f" · {self.session.source.display} · up to 10 prior SQL texts, including literals; never inline",
                    "ai-query-history", self.session.source_key()),
                Row("Validate proposed SQL",
                    "on · plan/explain proposed native SQL" if self.session.ai_test_queries
                    else "off · offline lexical checks only",
                    "ai-test-queries"),
                Row("Allow read-only SQL execution",
                    "on · execute read-only native SQL checks" if self.session.ai_allow_query_execution
                    else "off · plan only",
                    "ai-query-execution"),
                Row("Authorize Post AI dbt hooks",
                    "on · configured hooks may request dbt execution on unprotected targets"
                    if self.session.ai_dbt_hooks_authorized else "off · save files only (separate from SQL checks)",
                    "ai-dbt-hooks-authorized"),
                Row(_POST_HOOKS_LABEL, " → ".join(self.session.ai_post_hooks) or "Save files only", "ai-post-hooks"),
            ]
        if self.menu == "ai_assistance":
            rows = [
                Row("Automatically Apply AI Edits", "on · includes dbt project files" if self.session.ai_auto_accept else
                    "off · review and Apply manually", "ai-auto-accept"),
                Row("AI completion while typing", "on · sends SQL/cached schema after pauses" if self.session.ai_completion else
                    "off · F4 / Ctrl+Shift+Space requests manually", "ai-completion"),
                Row("Auto-document page details",
                    "on · names and describes blank SQL pages after a successful run"
                    if self.session.ai_auto_document_pages else "off · manual Document with AI only",
                    "ai-auto-document-pages"),
                Row("Bundled skills & launcher preview",
                    f"{len(list_skills())} bundled skills · inspect task scopes & completion evidence",
                    "ai-skills-preview"),
            ]
            return rows
        if self.menu == "ai_usage":
            return [
                *ai_usage_rows(self.session.ai_usage()),
                *([Row("AI usage storage", "Workspace save failed; recent counters may be session-only.")]
                  if self.session.workspace_error else []),
            ]
        return [
            Row("Default rows returned", str(self.session.default_rows) if self.session.default_rows else
                "0 · safe 10,000-row preview cap", "default-rows"),
            Row("Entry screen", "on · shown at next startup" if self.session.entry_screen else
                "off · open workspace directly", "entry-screen"),
            (Row("Max query timeout", f"{self.session.query_timeout(self.session.source)} seconds · this PostgreSQL workspace",
                 "query-timeout") if self.session.has_query_timeout_setting() else
             Row("Max query timeout", "Select a PostgreSQL connection to set its timeout")),
            Row("Setup guide", "Sources, workspace, dbt, controls and optional AI", "setup-guide"),
            *(Row(label, "selected" if mode == self.session.update_mode else "", "update-mode", mode)
              for mode, label in _UPDATE_CHOICES),
        ]

    # -- acting -------------------------------------------------------------

    @on(OptionList.OptionHighlighted, "#settings-sidebar")
    def _category_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        name = event.option.id
        if name in MENUS and name != self.menu:
            self.menu = name
            self._draw()

    @on(OptionList.OptionSelected, "#settings-sidebar")
    def _category_selected(self, event: OptionList.OptionSelected) -> None:
        self.action_details()

    def action_sidebar(self) -> None:
        self.query_one("#settings-sidebar", OptionList).focus()

    def action_details(self) -> None:
        if self.menu == "formatting":
            self.query_one(FormattingSettings).focus_profile()
            return
        if self.menu == "workspace":
            self.query_one("#workspace-dbt-enabled", Switch).focus()
            return
        self.query_one("#settings-menu", OptionList).focus()

    @on(Switch.Changed, "#workspace-dbt-enabled")
    def _workspace_dbt_changed(self, event: Switch.Changed) -> None:
        self.ide.set_dbt_enabled(event.value)
        self._draw()

    def on_key(self, event: events.Key) -> None:
        if (self.menu == "workspace" and event.key == "down"
                and self.focused is self.query_one("#workspace-dbt-enabled", Switch)):
            event.stop()
            self.query_one("#settings-menu", OptionList).focus()

    @on(OptionList.OptionSelected, "#settings-menu")
    def _selected(self, event: OptionList.OptionSelected) -> None:
        """Carry out the row, then redraw keeping its place in the list."""
        if not 0 <= event.option_index < len(self.rows):
            return
        row = self.rows[event.option_index]
        if not row.action:
            return
        if row.action == "pane":
            self.ide.toggle_pane(row.value)
        elif row.action == "theme":
            self.ide.update_settings(theme=row.value)
        elif row.action == "intellisense":
            self.ide.update_settings(intellisense=not self.session.intellisense)
        elif row.action == "completion-auto-from":
            self.ide.update_settings(completion_auto_from=not self.session.completion_auto_from)
        elif row.action == "completion-auto-cte-from":
            self.ide.update_settings(completion_auto_cte_from=not self.session.completion_auto_cte_from)
        elif row.action == "completion-qualify-columns":
            self.ide.update_settings(completion_qualify_columns=not self.session.completion_qualify_columns)
        elif row.action == "entry-screen":
            self.ide.update_settings(entry_screen=not self.session.entry_screen)
        elif row.action == "update-mode" and row.value != self.session.update_mode:
            self.ide.update_settings(update_mode=row.value)
        elif row.action == "setup-guide":
            self.dismiss(None)
            self.ide.call_later(self.ide.action_setup_guide)
            return
        elif row.action == "ai-auto-accept":
            self.ide.update_settings(ai_auto_accept=not self.session.ai_auto_accept)
        elif row.action == "ai-completion":
            self.ide.update_settings(ai_completion=not self.session.ai_completion)
        elif row.action == "ai-auto-document-pages":
            self.ide.update_settings(ai_auto_document_pages=not self.session.ai_auto_document_pages)
        elif row.action == "ai-sample-data":
            self.ide.update_settings(ai_allow_sample_data=not self.session.ai_allow_sample_data)
        elif row.action == "ai-query-history":
            if row.value != self.session.source_key():
                self.ide.notify("The workspace changed; review the current history setting.", severity="warning")
            else:
                enabled = self.session.chat_history_grant() is None
                try:
                    self.session.set_chat_history_access(enabled)
                except ValueError as exc:
                    self.ide.notify(str(exc), title="History sharing is off in this session; could not save setting", severity="error")
                if not enabled:
                    self.ide.ai_chats.cancel_history_reads(row.value)
        elif row.action == "ai-schema-refreshes":
            self.ide.update_settings(ai_allow_schema_refreshes=not self.session.ai_allow_schema_refreshes)
        elif row.action == "ai-test-queries":
            self.ide.update_settings(ai_test_queries=not self.session.ai_test_queries)
        elif row.action == "ai-query-execution":
            self.ide.update_settings(ai_allow_query_execution=not self.session.ai_allow_query_execution)
        elif row.action == "ai-dbt-hooks-authorized":
            self.ide.update_settings(ai_dbt_hooks_authorized=not self.session.ai_dbt_hooks_authorized)
        elif row.action == "ai-post-hooks":
            self.app.push_screen(PostAIHooksScreen(self.ide), lambda _: self._draw(event.option_index))
            return
        elif row.action == "ai-sample-rows":
            self.app.push_screen(SampleRowsScreen(self.ide), lambda _: self._draw(event.option_index))
            return
        elif row.action == "ai-check-omp":
            self._omp_check_status = f"Checking / syncing OMP {OMP_VERSION} runtime…"
            self._draw(event.option_index)
            self.run_worker(self._check_omp_runtime_worker(event.option_index), exit_on_error=False)
            return
        elif row.action == "ai-omp-bin":
            self.app.push_screen(OmpBinScreen(self.ide), lambda _: self._draw(event.option_index))
            return
        elif row.action == "ai-execution-mode":
            self.app.push_screen(ExecutionModeScreen(self.ide), lambda _: self._draw(event.option_index))
            return
        elif row.action == "ai-recreate-sandbox":
            self._sandbox_check_status = "Checking container sandbox backend…"
            self._draw(event.option_index)
            self.run_worker(self._check_sandbox_worker(event.option_index), exit_on_error=False)
            return
        elif row.action == "ai-sandbox-limits":
            self.app.push_screen(SandboxLimitsScreen(self.ide), lambda _: self._draw(event.option_index))
            return
        elif row.action == "ai-sandbox-network":
            try:
                self.session.set_ai_sandbox_network(not self.session.ai_sandbox_network())
            except ValueError as exc:
                self.ide.notify(str(exc), severity="error")
            else:
                self.ide.ai_chats.providers_changed()
        elif row.action == "ai-isolated-target":
            self.app.push_screen(IsolatedTargetScreen(self.ide), lambda _: self._draw(event.option_index))
            return
        elif row.action == "ai-additional-roots":
            self.app.push_screen(AdditionalRootsScreen(self.ide), lambda _: self._draw(event.option_index))
            return
        elif row.action == "ai-skills-preview":
            self.app.push_screen(SkillsPreviewScreen(), lambda _: self._draw(event.option_index))
            return
        elif row.action == "value-cache":
            self.ide.update_settings(value_cache_enabled=not self.session.value_cache_enabled)
        elif row.action == "clear-values":
            self.ide.clear_value_cache()
        elif row.action == "value-limit":
            def limit_saved(_) -> None:
                self._draw(event.option_index)
                self.action_details()

            self.app.push_screen(ValueCacheLimitScreen(self.ide), limit_saved)
            return
        elif row.action == "default-rows":
            def rows_saved(_) -> None:
                self._draw(event.option_index)
                self.action_details()

            self.app.push_screen(DefaultRowsScreen(self.ide), rows_saved)
            return
        elif row.action == "query-timeout":
            def timeout_saved(_) -> None:
                self._draw(event.option_index)
                self.action_details()

            self.app.push_screen(QueryTimeoutScreen(self.ide), timeout_saved)
            return
        elif row.action == "restore-default-keys":
            if self.ide.update_settings(completion_keys=dict(DEFAULT_COMPLETION_KEYS), keybindings={}):
                self.ide.notify("Keybindings restored to defaults.")
            self._draw(highlight=0)
            self.action_details()
            return
        elif row.action in {"completion-key", "edit-key"}:
            entry = next(item for item in binding_catalog() if item.binding.id == row.value)

            def key_saved(_) -> None:
                self._draw(event.option_index)
                self.action_details()

            self.app.push_screen(CompletionKeyScreen(self.ide, entry.binding, entry=entry), key_saved)
            return
        elif row.action == "dbt-preference":
            prefs = asdict(self.session.dbt_preferences)
            prefs[row.value] = not prefs[row.value]
            self.ide._capture_workspace()
            self.ide._dbt_workspace_settings(dbt_preferences=prefs)
        elif row.action == "open-formatting":
            self.menu = "formatting"
            sidebar = self.query_one("#settings-sidebar", OptionList)
            sidebar.highlighted = sidebar.get_option_index("formatting")
            self._draw()
            self.action_details()
            return
        elif row.action == "revoke-formatters":
            try:
                self.session.revoke_trusted_formatters()
            except ValueError as exc:
                self.ide.notify(str(exc), severity="error")
            else:
                self.ide._sync_repo_formatting_ui()
                self.ide.notify("Revoked trusted repository formatter CLIs for this workspace.")
        elif row.action == "dbt-setup":
            self.dismiss(None)
            # Run on the app's message pump, not the closing Settings screen's.
            self.ide.call_later(self.ide.action_new_dbt_project)
            return
        elif row.action == "dbt-manage-profile":
            if self.session.connection_templates().get(self.session.source_key(), {}).get("kind") != "postgres-live":
                self.ide.notify(
                    "Switch to or connect a native PostgreSQL workspace first to create a dbt profile.",
                    severity="warning",
                    markup=False,
                )
                return

            def managed_opened(path) -> None:
                self._draw(event.option_index)
                if path:
                    self.ide.show_dbt_explorer()

            self.app.push_screen(
                DBTScreen(
                    self.ide,
                    focus_field="dbt-profiles-path" if self.session.dbt_project_dir else "dbt-project-dir",
                    open_profile_maker=True,
                ),
                managed_opened,
            )
            return
        elif row.action == "dbt-use-uv-run":
            home = self.session.dbt_project_dir
            if not home:
                self.ide.notify("Configure Project Home first, then enable Use uv run dbt.", severity="warning")
                self.app.push_screen(DBTScreen(self.ide, focus_field="dbt-project-dir"), lambda _: self._draw(event.option_index))
                return
            turning_on = self.session.dbt_runtime_path.strip() != UV_RUN_DBT_RUNTIME
            new_runtime = UV_RUN_DBT_RUNTIME if turning_on else ""
            try:
                if turning_on:
                    from pathlib import Path
                    find_dbt_runtime(Path(home), UV_RUN_DBT_RUNTIME)
                saved = self.ide.set_dbt_project_dir(
                    home,
                    target_settings=self.session.dbt_target_settings(home),
                    runtime_path=new_runtime,
                    sources_path=self.session.dbt_sources_path,
                )
            except (DbtError, OSError) as exc:
                self.ide.notify(str(exc), severity="error", markup=False)
                return
            if not saved:
                self.ide.notify("Could not save dbt runtime setting. Check workspace storage permissions.", severity="error")
                return
        elif row.action == "dbt":
            def project_opened(path) -> None:
                self._draw(event.option_index)
                if path:
                    self.ide.show_dbt_explorer()

            self.app.push_screen(DBTScreen(self.ide, focus_field=row.value or "dbt-project-dir"), project_opened)
            return
        elif row.action == "ai":
            self.app.push_screen(
                AIProviderScreen(self.ide, focus_field=row.value),
                lambda _: self._draw(event.option_index),
            )
            return
        elif row.action in {"add-source", "edit-source", "clone-source"}:
            self.ide.open_source_form(row.action)
            return
        elif row.action == "source":
            self.ide.select_source(row.value)
        self._draw(highlight=event.option_index)

    def action_back(self) -> None:
        """Return to categories without losing the page; Escape there closes."""
        if self.query_one("#settings-sidebar", OptionList).has_focus:
            self.dismiss(None)
        else:
            self.action_sidebar()

    async def _check_omp_runtime_worker(self, highlight: int) -> None:
        last_pct = -1

        def on_progress(pct: int) -> None:
            nonlocal last_pct
            clamped = max(0, min(100, int(pct)))
            if clamped == last_pct or not self.is_mounted:
                return
            last_pct = clamped

            def update_status() -> None:
                if not self.is_mounted:
                    return
                self._omp_check_status = f"Downloading OMP {OMP_VERSION} ({clamped}%)…"
                if self.menu == "ai_runtime":
                    self._draw(highlight)

            self.app.call_from_thread(update_status)

        info = await asyncio.to_thread(
            check_omp_runtime,
            self.session.omp_bin,
            data_dir=self.session.storage_path.parent,
            download=True,
            progress=on_progress,
        )
        if not self.is_mounted:
            return
        if info.available and info.compatible:
            origin = f" ({info.source})" if info.source else ""
            self._omp_check_status = f"Ready · omp {info.version}{origin} · {info.path}"
        elif info.available:
            self._omp_check_status = f"Incompatible · {info.error}"
        else:
            self._omp_check_status = info.error or f"Managed OMP {OMP_VERSION} unavailable"
        if self.menu == "ai_runtime":
            self._draw(highlight)

    async def _check_sandbox_worker(self, highlight: int) -> None:
        backend = await asyncio.to_thread(detect_sandbox_backend)
        if not self.is_mounted:
            return
        if backend.available:
            self._sandbox_check_status = f"Available · {backend.backend} ({backend.version})"
            recreate = getattr(self.ide.ai_chats, "recreate_sandboxes", None)
            if callable(recreate):
                recreate()
        else:
            self._sandbox_check_status = f"Unavailable ({backend.error}) · Tier 1 overlay remains usable"
        if self.menu == "ai_runtime":
            self._draw(highlight)


class CompletionKeyScreen(ModalScreen[None]):
    """Record one key for one scoped action; apply only on Save."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    CompletionKeyScreen { align: center middle; background: $background; }
    #completion-key-settings {
        width: 68; max-width: 100%; height: auto; max-height: 100%; padding: 1 2; border: round $accent;
    }
    #completion-key-settings Static { height: auto; margin-top: 1; }
    #completion-key-buttons { height: auto; margin-top: 1; }
    #completion-key-buttons Button { margin-right: 1; min-width: 10; }
    #completion-key-error { color: $error; }
    """

    def __init__(self, ide: "DataPugApp", binding: Binding, *, entry: BindingEntry | None = None) -> None:
        assert binding.id is not None
        super().__init__()
        self.ide = ide
        self.binding = binding
        self.binding_id = binding.id
        self.entry = entry or next(
            (item for item in binding_catalog() if item.binding.id == binding.id),
            BindingEntry(binding, "query_intellisense_open", "IntelliSense", True),
        )
        self.scope = self.entry.scope
        self._recording = True
        self._candidate: str | None = None

    def compose(self) -> ComposeResult:
        current = self.ide.session.keymap.get(self.binding_id, self.binding.key)
        scope_title = SCOPE_LABELS.get(self.scope, self.entry.group)
        with VerticalScroll(id="completion-key-settings"):
            yield Static(f"{self.binding.description} · {scope_title}", markup=False)
            yield Static(f"Current: {key_label(current)}  (Default: {key_label(self.binding.key)})", markup=False)
            yield Static("Press the new shortcut, then Save. After recording, Esc cancels.",
                         id="completion-key-choice", markup=False)
            yield Static("", id="completion-key-error", markup=False)
            with Horizontal(id="completion-key-buttons"):
                yield Button("Record key", id="completion-key-record", compact=True)
                yield Button("Default", id="completion-key-default", compact=True)
                yield Button("Save", id="completion-key-save", variant="primary", disabled=True, compact=True)
                yield Button("Cancel", id="completion-key-cancel", compact=True)

    def on_key(self, event: events.Key) -> None:
        if self._recording:
            event.stop()
            event.prevent_default()
            self._stage(event.key)

    @on(Button.Pressed, "#completion-key-record")
    def _record(self) -> None:
        self._recording = True
        self._candidate = None
        self.query_one("#completion-key-choice", Static).update("Press the new shortcut, then Save.")
        self.query_one("#completion-key-error", Static).update("")
        self.query_one("#completion-key-save", Button).disabled = True

    @on(Button.Pressed, "#completion-key-default")
    def _restore_default(self) -> None:
        self._stage(self.binding.key, allow_multiple=True)

    def _stage(self, key: str, *, allow_multiple: bool = False) -> None:
        self._recording = False
        self._candidate = None
        save = self.query_one("#completion-key-save", Button)
        choice = self.query_one("#completion-key-choice", Static)
        error = self.query_one("#completion-key-error", Static)
        label = key_label(key)
        choice.update(f"New shortcut: {label}")
        try:
            validate_binding_key(key, action=self.binding_id, scope=self.scope, allow_multiple=allow_multiple)
            conflict = self._conflicting_action(key)
            if conflict:
                raise ValueError(f"{label} is already used for {conflict}.")
        except ValueError as exc:
            error.update(str(exc))
            save.disabled = True
            self.query_one("#completion-key-record", Button).focus()
            return
        error.update("")
        self._candidate = key
        save.disabled = False
        save.focus()

    def _conflicting_action(self, key: str) -> str:
        """Compare effective shortcuts wherever the two actions can dispatch."""
        keys = key_identities(key)
        identities = set(keys)
        restoring = keys == key_identities(self.binding.key)
        effective = self.ide.session.keymap
        for other in binding_catalog():
            if other.binding.id == self.binding_id or not _bindings_overlap(self.entry, other):
                continue
            active_key = effective.get(other.binding.id, other.binding.key) if other.binding.id else other.binding.key
            # Preserve intentional defaults (Ctrl+F delegates to Results Find,
            # Ctrl+Enter to AI Send), but never ignore a conflicting override.
            if restoring and active_key == other.binding.key:
                continue
            if not identities.isdisjoint(key_identities(active_key)):
                return f"{other.binding.description} ({other.group})"

        if self.scope == "query_intellisense_closed" and not restoring:
            # Prevent remapping closed-editor actions onto built-in TextArea editing/navigation keys.
            for built_in in Binding.make_bindings((*TextArea.BINDINGS, *DraftTextArea.BINDINGS)):
                if not identities.isdisjoint(key_identities(built_in.key)):
                    return built_in.description or f"editor {built_in.action}"

        if (self.ide.ENABLE_COMMAND_PALETTE
                and (self.scope != "menus" or self.entry.group in _WORKSPACE_MENUS)
                and key_identity(self.ide.COMMAND_PALETTE_BINDING) in identities):
            return "the command palette"
        return ""

    @on(Button.Pressed, "#completion-key-save")
    def _save(self) -> None:
        if self._candidate is None:
            return
        if self.binding_id in DEFAULT_COMPLETION_KEYS:
            saved = self.ide.update_settings(
                completion_keys={**self.ide.session.completion_keys, self.binding_id: self._candidate},
            )
        else:
            updated = dict(self.ide.session.keybindings)
            if key_identities(self._candidate) == key_identities(self.binding.key):
                updated.pop(self.binding_id, None)
            else:
                updated[self.binding_id] = self._candidate
            saved = self.ide.update_settings(keybindings=updated)
        if saved:
            self.dismiss(None)

    @on(Button.Pressed, "#completion-key-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class PostAIHooksScreen(ModalScreen[None]):
    """Edit the order locally; only Save changes the durable configuration."""

    BINDINGS = [Binding("escape", "cancel", "Cancel"),
                Binding("shift+up", "move(-1)", "Move hook earlier"),
                Binding("shift+down", "move(1)", "Move hook later")]
    DEFAULT_CSS = """
    PostAIHooksScreen { align: center middle; background: $background; }
    #post-hooks { width: 76; max-width: 100%; height: auto; max-height: 100%; padding: 1 2; border: round $accent; }
    #post-hooks Static { height: auto; margin-bottom: 1; }
    #post-hooks-list { height: 7; }
    #post-hooks Horizontal { height: auto; }
    #post-hooks Button { min-width: 10; margin-right: 1; }
    """

    def __init__(self, ide: "DataPugApp") -> None:
        super().__init__()
        self.ide = ide
        self.hooks = list(ide.session.ai_post_hooks)

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="post-hooks"):
            yield Static(_POST_HOOKS_LABEL)
            yield Static("After files are saved, selected dbt commands run in numbered order. "
                         "With none selected, files are saved without running dbt.")
            yield Static("Hooks require Authorize Post AI dbt hooks in Settings → AI · Data & Execution "
                         "(independent of native SQL validation booleans). Compile can execute project macros; "
                         "run, build and test can affect the warehouse. Protected targets stay blocked.")
            choices = OptionList(id="post-hooks-list")
            choices.tooltip = "Enter or click to select or deselect a command"
            yield choices
            with Horizontal():
                yield Button("↑ Earlier", id="post-hooks-earlier", tooltip="Move the selected hook earlier (Shift+Up)")
                yield Button("↓ Later", id="post-hooks-later", tooltip="Move the selected hook later (Shift+Down)")
                yield Button("Clear", id="post-hooks-clear", tooltip="Deselect all commands")
            with Horizontal():
                yield Button("Save", id="post-hooks-save", variant="primary")
                yield Button("Cancel", id="post-hooks-cancel")

    def on_mount(self) -> None:
        self._draw_hooks()
        self.query_one(OptionList).focus()

    def _draw_hooks(self, highlight: str | None = None) -> None:
        menu = self.query_one(OptionList)
        menu.clear_options()
        menu.add_options([Option(f"{i}.  dbt {hook}", id=hook) for i, hook in enumerate(self.hooks, 1)]
                         + [Option(f"Off  dbt {hook}", id=hook) for hook in POST_AI_HOOKS if hook not in self.hooks])
        menu.highlighted = menu.get_option_index(highlight) if highlight else 0

    @on(OptionList.OptionSelected)
    def _toggle(self, event: OptionList.OptionSelected) -> None:
        hook = event.option.id
        if hook is None:
            return
        if hook in self.hooks:
            self.hooks.remove(hook)
        else:
            self.hooks.append(hook)
        self._draw_hooks(hook)

    def action_move(self, delta: int) -> None:
        index = self.query_one(OptionList).highlighted
        if index is not None and index < len(self.hooks) and 0 <= index + delta < len(self.hooks):
            hook = self.hooks.pop(index)
            self.hooks.insert(index + delta, hook)
            self._draw_hooks(hook)

    @on(Button.Pressed, "#post-hooks-earlier")
    def _earlier(self) -> None:
        self.action_move(-1)

    @on(Button.Pressed, "#post-hooks-later")
    def _later(self) -> None:
        self.action_move(1)

    @on(Button.Pressed, "#post-hooks-clear")
    def _clear(self) -> None:
        self.hooks.clear()
        self._draw_hooks()

    @on(Button.Pressed, "#post-hooks-save")
    def _save(self) -> None:
        if self.ide.update_settings(ai_post_hooks=self.hooks):
            self.dismiss(None)

    @on(Button.Pressed, "#post-hooks-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class DefaultRowsScreen(ModalScreen[None]):
    """Default query limit, persisted only on explicit Save."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    DefaultRowsScreen { align: center middle; background: $background; }
    #rows-settings { width: 76; max-width: 100%; height: auto; max-height: 100%; padding: 1 2; border: round $accent; }
    #rows-settings Static { height: auto; margin-top: 1; }
    #rows-settings-buttons { height: auto; margin-top: 1; }
    #rows-settings-buttons Button { margin-right: 1; min-width: 10; }
    #rows-settings-error { color: $error; }
    """

    def __init__(self, ide: "DataPugApp", **kwargs) -> None:
        super().__init__(**kwargs)
        self.ide = ide

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="rows-settings"):
            yield Static("Default rows returned")
            yield Static(
                "Page size for the results grid. Run preserves authored LIMIT and OFFSET; writes are not capped. "
                "Run pages reads by default on every source. Use Previous and Next below the grid. "
                "Deep offsets and sorts may still be expensive. AI samples keep their own limits.", markup=False,
            )
            yield Static("Whole number from 0 to 1,000,000; zero or values above 10,000 use the 10,000-row cap.")
            yield Input(str(self.ide.session.default_rows), type="integer", id="default-rows")
            yield Static("", id="rows-settings-error", markup=False)
            with Horizontal(id="rows-settings-buttons"):
                yield Button("Save", id="rows-settings-save", variant="primary")
                yield Button("Cancel", id="rows-settings-cancel", tooltip=binding_tooltip(self.BINDINGS, "cancel"))

    def on_mount(self) -> None:
        self.query_one("#default-rows", Input).focus()

    @on(Button.Pressed, "#rows-settings-save")
    def _save_rows(self) -> None:
        field = self.query_one("#default-rows", Input)
        try:
            value = int(field.value)
            if not 0 <= value <= 1_000_000:
                raise ValueError
        except ValueError:
            self.query_one("#rows-settings-error", Static).update(
                "Enter a whole number from 0 to 1,000,000 (0 uses the 10,000-row cap)."
            )
            field.focus()
            return
        try:
            self.ide.session.update_settings(default_rows=value)
        except ValueError as exc:
            self.query_one("#rows-settings-error", Static).update(str(exc))
            return
        self.dismiss(None)

    @on(Button.Pressed, "#rows-settings-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class QueryTimeoutScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    QueryTimeoutScreen { align: center middle; }
    #query-time-settings { width: 68; max-width: 100%; height: auto; max-height: 100%; padding: 1 2;
                           background: $surface; border: round $accent; }
    #query-time-settings Horizontal { height: auto; margin-top: 1; }
    #query-time-error { color: $error; height: auto; }
    """

    def __init__(self, ide: "DataPugApp") -> None:
        super().__init__()
        self.session = ide.session
        self.source = ide.session.source

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="query-time-settings"):
            yield Static(f"Max query timeout · {self.source.display}", markup=False)
            yield Static(f"Seconds per manual PostgreSQL statement (1–{MAX_QUERY_TIMEOUT:,})")
            yield Input(str(self.session.query_timeout(self.source)), type="integer", id="query-timeout")
            yield Static("Applies to Run, result pages and full CSV export. Server limits can be shorter.")
            yield Static("", id="query-time-error", markup=False)
            with Horizontal():
                yield Button("Save", id="query-time-save", variant="primary")
                yield Button("Cancel", id="query-time-cancel")

    def on_mount(self) -> None:
        self.query_one(Input).focus()

    @on(Button.Pressed, "#query-time-save")
    @on(Input.Submitted, "#query-timeout")
    def _save(self) -> None:
        field = self.query_one(Input)
        try:
            self.session.set_query_timeout(self.source, int(field.value or "0"))
        except ValueError as exc:
            self.query_one("#query-time-error", Static).update(str(exc))
            field.focus()
            return
        self.dismiss(None)

    @on(Button.Pressed, "#query-time-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class ValueCacheLimitScreen(ModalScreen[None]):
    """Bound per-column distinct reads, persisted only on explicit Save."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ValueCacheLimitScreen { align: center middle; background: $background; }
    #value-cache-settings { width: 76; max-width: 100%; height: auto; max-height: 100%; padding: 1 2; border: round $accent; }
    #value-cache-settings Static { height: auto; margin-top: 1; }
    #value-cache-settings-buttons { height: auto; margin-top: 1; }
    #value-cache-settings-buttons Button { margin-right: 1; min-width: 10; }
    #value-cache-settings-error { color: $error; }
    """

    def __init__(self, ide: "DataPugApp", **kwargs) -> None:
        super().__init__(**kwargs)
        self.ide = ide

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="value-cache-settings"):
            yield Static("Values per column")
            yield Static(
                "Limits distinct values read for each requested column in autocomplete and the schema explorer. "
                "Changing this limit clears cached values; new values are read only when needed, never across every column "
                "at startup. Values stay in memory, never on disk, and are cleared at exit.", markup=False,
            )
            yield Static("Whole number from 1 to 10,000.")
            yield Input(str(self.ide.session.value_cache_limit), type="integer", id="value-cache-limit")
            yield Static("", id="value-cache-settings-error", markup=False)
            with Horizontal(id="value-cache-settings-buttons"):
                yield Button("Save", id="value-cache-settings-save", variant="primary")
                yield Button("Cancel", id="value-cache-settings-cancel", tooltip=binding_tooltip(self.BINDINGS, "cancel"))

    def on_mount(self) -> None:
        self.query_one("#value-cache-limit", Input).focus()

    @on(Button.Pressed, "#value-cache-settings-save")
    def _save_limit(self) -> None:
        field = self.query_one("#value-cache-limit", Input)
        try:
            value = int(field.value)
            if not 1 <= value <= 10_000:
                raise ValueError
        except ValueError:
            self.query_one("#value-cache-settings-error", Static).update(
                "Enter a whole number from 1 to 10,000."
            )
            field.focus()
            return
        try:
            self.ide.session.update_settings(value_cache_limit=value)
        except ValueError as exc:
            self.query_one("#value-cache-settings-error", Static).update(str(exc))
            return
        self.ide.value_cache_changed()
        self.dismiss(None)

    @on(Button.Pressed, "#value-cache-settings-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class YoloAccountScreen(ModalScreen[bool]):
    """Account and billing stay on the provider's site; only an API key returns to DataPug."""

    AUTO_FOCUS = "#yolo-dashboard"
    BINDINGS = [
        Binding("escape", "back", "Back"),
        Binding("down,right", "app.focus_next", "Next", show=False, priority=True),
        Binding("up,left", "app.focus_previous", "Previous", show=False, priority=True),
    ]
    DEFAULT_CSS = """
    YoloAccountScreen { align: center middle; background: $background; }
    #yolo-account { width: 50; max-width: 100%; height: auto; max-height: 100%; padding: 0 1;
                    border: round $accent; background: $surface; }
    #yolo-account VerticalScroll { height: auto; max-height: 1fr; scrollbar-size-vertical: 1; }
    #yolo-account Static { height: auto; }
    #yolo-account Link { margin-bottom: 1; }
    #yolo-account Horizontal { height: auto; }
    #yolo-account Button { width: auto; min-width: 0; margin-right: 1; }
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="yolo-account") as panel:
            panel.border_title = "yolo-auto / Account & billing"
            with VerticalScroll(can_focus=False):
                yield Static("Sign in, manage billing and get an API key")
                yield Link("https://yolo-auto.com/app", id="yolo-dashboard")
                yield Static("Create an account")
                yield Link("https://yolo-auto.com/signup", id="yolo-signup")
                yield Static("View plans and pricing")
                yield Link("https://yolo-auto.com/pricing", id="yolo-plans")
            with Horizontal():
                yield Button("Enter API key", id="yolo-enter-key", variant="primary", compact=True)
                yield Button("Back", id="yolo-back", compact=True)

    @on(Button.Pressed, "#yolo-enter-key")
    def _enter_key(self) -> None:
        self.dismiss(True)

    @on(Button.Pressed, "#yolo-back")
    def action_back(self) -> None:
        self.dismiss(False)


def _parse_output_tokens(text: str) -> int | None:
    value = text.strip().lower()
    if value in ("", "auto"):
        return None
    match = re.fullmatch(r"([0-9]+)([km]?)", value)
    if match:
        digits = match[1].lstrip("0")
        if 0 < len(digits) <= len(str(ai_client.MAX_OUTPUT_TOKENS)):
            cap = int(digits) * {"": 1, "k": 1_000, "m": 1_000_000}[match[2]]
            if cap <= ai_client.MAX_OUTPUT_TOKENS:
                return cap
    raise ValueError(f"Max output tokens must be Auto or a whole number between 1 and "
                     f"{ai_client.MAX_OUTPUT_TOKENS:,}; K and M suffixes are accepted.")


class AIProviderScreen(ModalScreen[None]):
    """Named provider drafts; discovery is explicit and never commits settings."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    AIProviderScreen { align: center middle; background: $background; }
    #ai-settings { width: 90; max-width: 100%; height: auto; max-height: 100%; padding: 1 2; border: round $accent; }
    #ai-settings Static { height: auto; margin-top: 1; }
    #ai-settings-buttons, #ai-profile-buttons, #ai-model-buttons { height: auto; margin-top: 1; }
    #ai-settings Button { margin-right: 1; min-width: 10; }
    #ai-headers { height: 5; }
    #ai-settings-error { color: $error; }
    """

    def __init__(self, ide: "DataPugApp", *, project_setup: bool = False, focus_field: str = "ai-base-url", **kwargs) -> None:
        super().__init__(**kwargs)
        self.ide = ide
        self.project_setup = project_setup
        self.focus_field = "ai-setup-skip" if project_setup else focus_field
        self._profile_id = "" if project_setup else ide.session.active_ai_provider
        self._discovery_worker = None
        self._discovery_generation = 0
        self._provider_form_closed = False
        self._delete_pending = False

    def _provider_options(self) -> list[tuple[Content, str]]:
        return [(Content(profile["name"] + (" · active" if profile["id"] == self.ide.session.active_ai_provider else "")),
                 profile["id"]) for profile in self.ide.session.ai_providers]

    def _draft_name(self, base: str) -> str:
        names = {profile["name"].casefold() for profile in self.ide.session.ai_providers}
        name = base
        suffix = 2
        while name.casefold() in names:
            name = f"{base} {suffix}"
            suffix += 1
        return name

    def compose(self) -> ComposeResult:
        active_name = next((profile["name"] for profile in self.ide.session.ai_providers
                            if profile["id"] == self.ide.session.active_ai_provider), None)
        if self.project_setup:
            config, name = YOLO_AUTO_PRESET, self._draft_name("yolo-auto")
        else:
            config = self.ide.session.ai_config
            name = active_name or "Default"
        with VerticalScroll(id="ai-settings"):
            if self.project_setup:
                yield Button("Skip to workspace", id="ai-setup-skip", compact=True, tooltip="Keep current provider settings")
            else:
                yield Static("AI providers · OpenAI chat completions")
                yield Button("yolo-auto account & billing", id="ai-setup-yolo",
                             tooltip="Sign in, view plans or get a yolo-auto API key")
                yield Static(
                    "Save & use activates this provider in DataPug; Cancel discards the draft. "
                    "Only Populate models contacts the endpoint from this form, sending no SQL. "
                    "Remember stores API keys and header text in your system keyring; otherwise both stay session-only. "
                    "Header values are visible while editing. Use HTTPS for remote providers.", markup=False,
                )
            options = self._provider_options()
            if options or not self.project_setup:
                yield Static("Saved providers")
            providers = Select(options, value=self._profile_id or Select.NULL, prompt="New provider", id="ai-provider")
            providers.display = bool(options) or not self.project_setup
            yield providers
            if not self.project_setup:
                with Horizontal(id="ai-profile-buttons"):
                    yield Button("New provider", id="ai-provider-new")
                    yield Button("Delete provider", id="ai-provider-delete", disabled=not self._profile_id)
            yield Static("Provider name")
            yield Input(name, id="ai-provider-name")
            yield Static("Base URL (including /v1), or full /chat/completions URL")
            yield Input(config.base_url, placeholder="https://provider.example/v1", id="ai-base-url")
            yield Static("API key (token only; leave blank for header-only or unauthenticated providers)")
            yield Input(config.api_key, password=True, id="ai-api-key")
            yield Static("Request headers · one Name: value per line")
            yield DraftTextArea(config.headers, soft_wrap=True, tab_behavior="focus", id="ai-headers")
            yield Checkbox("Remember API key and headers in system keyring", value=self.ide.session.ai_remember_key,
                           id="ai-remember-credentials")
            yield Static(self.ide.session.credential_warning, markup=False)
            if self.project_setup:
                yield Static("Use HTTPS for remote providers. Header values are visible while editing. "
                             "Only Populate models contacts the endpoint. Esc skips setup.")
            actions = Vertical if self.project_setup else Horizontal
            with actions(id="ai-model-buttons"):
                yield Button("Populate models", id="ai-models-populate")
                yield Button("Cancel lookup", id="ai-models-cancel", disabled=True)
            yield Static("Model list not loaded.", id="ai-models-status", markup=False)
            yield Select([], prompt="Populate models to choose an ID", id="ai-model-list")
            yield Static("Model ID · choose above or enter manually")
            yield Input(config.model, placeholder="Exact provider model ID", id="ai-model")
            yield Static("Max output tokens")
            yield Input(str(config.max_output_tokens or ""), placeholder="Auto", id="ai-max-output-tokens",
                        tooltip="Auto omits any output token cap so the provider uses its full model limit. "
                                "Enter a whole number, 50K, 100k, 500k or 1m to set an explicit cap.")
            yield Static("Default effort")
            yield Select([(item or "Provider default", item) for item in ai_client.EFFORT_LEVELS],
                         value=config.effort, allow_blank=False, id="ai-effort")
            yield Checkbox("Request streaming token usage from compatible providers", value=config.request_usage,
                           id="ai-request-usage")
            yield Static("OpenAI usage is requested automatically. Leave unchecked for older compatible endpoints that reject stream_options. "
                         "Reported counts are otherwise recorded when supplied.", markup=False)
            yield Static("Maximum attempts (1–20; transient failures only)")
            yield Input(str(config.max_attempts), type="integer", id="ai-attempts")
            yield Static("1 initial attempt + remaining attempts as transient retries. Stateless utilities always use 1 attempt.", markup=False)
            yield Static("Request timeout in seconds (without stream progress, up to 3600)")
            yield Input(str(config.timeout), type="number", id="ai-timeout")
            yield Static("Active streams may take longer; keepalive comments do not count as progress. "
                         "Each context-tool DB check is capped at 300 seconds.", markup=False)
            yield Static("", id="ai-settings-error", markup=False)
            with actions(id="ai-settings-buttons"):
                yield Button("Save & use", id="ai-settings-save", variant="primary")
                yield Button("Import yolo key", id="ai-settings-import")
                if self.project_setup:
                    yield Button("yolo-auto account & billing", id="ai-setup-yolo")
                    yield Button("Custom endpoint", id="ai-provider-new")
                yield Button("Cancel", id="ai-settings-cancel", tooltip=binding_tooltip(self.BINDINGS, "cancel"))

    def on_mount(self) -> None:
        self.query_one(f"#{self.focus_field}").focus()

    def _read_config(self) -> AIConfig:
        output_tokens = _parse_output_tokens(self.query_one("#ai-max-output-tokens", Input).value)
        effort = self.query_one("#ai-effort", Select).value
        existing_sample_rows = (
            self.ide.session.ai_provider_config(self._profile_id).sample_rows
            if self._profile_id else self.ide.session.ai_config.sample_rows
        )
        try:
            return AIConfig(
                base_url=self.query_one("#ai-base-url", Input).value.strip(),
                model=self.query_one("#ai-model", Input).value.strip(),
                api_key=self.query_one("#ai-api-key", Input).value.strip(),
                headers=self.query_one("#ai-headers", TextArea).text,
                max_attempts=int(self.query_one("#ai-attempts", Input).value),
                timeout=float(self.query_one("#ai-timeout", Input).value),
                sample_rows=existing_sample_rows,
                effort=effort if isinstance(effort, str) else "",
                request_usage=self.query_one("#ai-request-usage", Checkbox).value,
                max_output_tokens=output_tokens,
            )
        except ValueError:
            raise ValueError("Enter a whole number for attempts and a number for the timeout.") from None

    def _connection_snapshot(self) -> tuple:
        return (self._profile_id, *(self.query_one("#" + field, Input).value for field in
                                  ("ai-base-url", "ai-api-key", "ai-timeout")),
                self.query_one("#ai-headers", TextArea).text)

    def _invalidate_discovery(self, *, clear_models: bool = True) -> None:
        self._discovery_generation += 1
        if self._discovery_worker is not None:
            self._discovery_worker.cancel()
            self._discovery_worker = None
        if self.is_mounted and not self._provider_form_closed:
            self.query_one("#ai-models-populate", Button).disabled = False
            self.query_one("#ai-models-cancel", Button).disabled = True
            if clear_models:
                with self.prevent(Select.Changed):
                    self.query_one("#ai-model-list", Select).set_options([])
                self.query_one("#ai-models-status", Static).update("Populate models to list this provider's models; manual IDs also work.")

    @on(Input.Changed, "#ai-base-url, #ai-api-key, #ai-timeout")
    @on(TextArea.Changed, "#ai-headers")
    def _connection_changed(self) -> None:
        self._invalidate_discovery()
        if self._delete_pending:
            self._delete_pending = False
            self.query_one("#ai-provider-delete", Button).label = "Delete provider"
        self.query_one("#ai-settings-error", Static).update("")

    def _load_profile(self, provider_id: str) -> None:
        if not provider_id:
            self._show_draft(self._draft_name("New provider"), AIConfig(), remember=self._new_remember())
            return
        profile = next(item for item in self.ide.session.ai_providers if item["id"] == provider_id)
        self._show_draft(profile["name"], self.ide.session.ai_provider_config(provider_id),
                         provider_id=provider_id, remember=profile["remember"])

    def _new_remember(self) -> bool:
        return self.ide.session.ai_remember_key if self.project_setup else True

    def _show_draft(self, name: str, config: AIConfig, *, provider_id: str = "", remember: bool) -> None:
        self._invalidate_discovery()
        self._profile_id = provider_id
        with self.prevent(Input.Changed, TextArea.Changed, Select.Changed):
            self.query_one("#ai-provider", Select).value = provider_id or Select.NULL
            self.query_one("#ai-provider-name", Input).value = name
            for field, value in (("ai-base-url", config.base_url), ("ai-api-key", config.api_key),
                                 ("ai-model", config.model),
                                 ("ai-max-output-tokens", config.max_output_tokens or ""),
                                 ("ai-attempts", config.max_attempts), ("ai-timeout", config.timeout)):
                self.query_one("#" + field, Input).value = str(value)
            self.query_one("#ai-effort", Select).value = config.effort
            self.query_one("#ai-request-usage", Checkbox).value = config.request_usage
            self.query_one("#ai-headers", TextArea).load_text(config.headers)
            self.query_one("#ai-remember-credentials", Checkbox).value = remember
        self._delete_pending = False
        if not self.project_setup:
            self.query_one("#ai-provider-delete", Button).label = "Delete provider"
            self.query_one("#ai-provider-delete", Button).disabled = not provider_id
        self.query_one("#ai-settings-error", Static).update("")

    @on(Select.Changed, "#ai-provider")
    def _provider_selected(self, event: Select.Changed) -> None:
        provider_id = event.value if isinstance(event.value, str) else ""
        if provider_id != self._profile_id:
            self._load_profile(provider_id)

    @on(Button.Pressed, "#ai-provider-new")
    def _new_provider(self) -> None:
        self._load_profile("")
        self.query_one("#ai-provider-name", Input).focus()

    @on(Button.Pressed, "#ai-setup-yolo")
    def _yolo_account(self) -> None:
        def continue_with_key(enter_key: bool | None) -> None:
            if enter_key:
                self._show_draft(self._draft_name("yolo-auto"), YOLO_AUTO_PRESET, remember=self._new_remember())
                self.query_one("#ai-api-key", Input).focus()

        self.app.push_screen(YoloAccountScreen(), continue_with_key)

    @on(Button.Pressed, "#ai-provider-delete")
    def _delete_provider(self) -> None:
        if not self._profile_id:
            return
        if not self._delete_pending:
            self._delete_pending = True
            self.query_one("#ai-provider-delete", Button).label = "Confirm delete"
            self.query_one("#ai-settings-error", Static).update("Delete this saved provider and its remembered credentials? Click Confirm delete.")
            return
        try:
            self.ide.session.delete_ai_provider(self._profile_id)
            self.ide.ai_chats.providers_changed()
        except ValueError as exc:
            self.query_one("#ai-settings-error", Static).update(str(exc))
            return
        with self.prevent(Select.Changed):
            self.query_one("#ai-provider", Select).set_options(self._provider_options())
        self._load_profile(self.ide.session.active_ai_provider)

    @on(Button.Pressed, "#ai-models-populate")
    def _populate_models(self) -> None:
        self._invalidate_discovery()
        try:
            config = self._read_config()
            config.validate_connection()
            if self._profile_id and any(not getattr(config, field) for field in
                                       self.ide.session.ai_provider_missing_secrets(self._profile_id)):
                raise CredentialError("Saved AI credentials are unavailable. Unlock the vault and reopen DataPug, or re-enter the key and headers before discovery.")
        except ValueError as exc:
            self.query_one("#ai-settings-error", Static).update(str(exc))
            return
        self.query_one("#ai-settings-error", Static).update("")
        self.query_one("#ai-models-status", Static).update("Loading models…")
        self.query_one("#ai-models-populate", Button).disabled = True
        self.query_one("#ai-models-cancel", Button).disabled = False
        self._discovery_worker = self.run_worker(
            self._discover(config, self._discovery_generation, self._connection_snapshot()), exit_on_error=False,
        )

    def _discovery_current(self, generation: int, snapshot: tuple) -> bool:
        return (not self._provider_form_closed and self.is_mounted and generation == self._discovery_generation
                and snapshot == self._connection_snapshot())

    async def _discover(self, config: AIConfig, generation: int, snapshot: tuple) -> None:
        try:
            models = await ai_client.discover_models(config)
            if not self._discovery_current(generation, snapshot):
                return
            with self.prevent(Select.Changed):
                choices = self.query_one("#ai-model-list", Select)
                choices.set_options(
                    (Content(f"{model_id} · Auto: {cap:,} tokens" if (cap := limits.chat_cap) is not None else model_id),
                     model_id) for model_id, limits in models.items()
                )
                current = self.query_one("#ai-model", Input).value
                choices.value = current if current in models else Select.NULL
            self.query_one("#ai-models-status", Static).update(f"{len(models)} models available. Choose one below or enter an ID manually.")
            choices.focus()
        except asyncio.CancelledError:
            raise
        except ai_client.AIError as exc:
            if self._discovery_current(generation, snapshot):
                self.query_one("#ai-models-status", Static).update("Discovery failed; manual model entry remains available.")
                self.query_one("#ai-settings-error", Static).update(str(exc))
        except Exception:
            if self._discovery_current(generation, snapshot):
                self.query_one("#ai-settings-error", Static).update("Unable to load models. Check the provider settings or enter a model ID manually.")
        finally:
            if self._discovery_current(generation, snapshot):
                self._discovery_worker = None
                self.query_one("#ai-models-populate", Button).disabled = False
                self.query_one("#ai-models-cancel", Button).disabled = True

    @on(Button.Pressed, "#ai-models-cancel")
    def _cancel_discovery(self) -> None:
        self._invalidate_discovery()
        self.query_one("#ai-models-status", Static).update("Model lookup cancelled. Manual model entry remains available.")

    @on(Select.Changed, "#ai-model-list")
    def _model_selected(self, event: Select.Changed) -> None:
        if isinstance(event.value, str):
            self.query_one("#ai-model", Input).value = event.value

    @on(Button.Pressed, "#ai-settings-save")
    def _save_ai(self) -> None:
        try:
            config = self._read_config()
            remember = self.query_one("#ai-remember-credentials", Checkbox).value
            self.ide.session.save_ai_provider(
                self.query_one("#ai-provider-name", Input).value.strip(), config,
                provider_id=self._profile_id or None, remember=remember,
            )
        except CredentialError as exc:
            self.query_one("#ai-settings-error", Static).update(
                f"{exc} Unlock your system keyring and retry, or uncheck Remember to use session-only credentials."
            )
            return
        except ValueError as exc:
            self.query_one("#ai-settings-error", Static).update(str(exc))
            return
        self.ide.ai_chats.providers_changed()
        self.ide.notify("Provider saved and selected; credentials use the system keyring." if remember else
                        "Provider saved and selected; credentials are session-only.", title="AI provider")
        self.action_cancel()

    @on(Button.Pressed, "#ai-settings-import")
    def _import_ai(self) -> None:
        try:
            config = import_yolo_config()
        except ValueError as exc:
            self.query_one("#ai-settings-error", Static).update(str(exc))
            return
        name = self._draft_name("yolo-auto" if self.project_setup else "YOLO")
        self._show_draft(name, config, remember=self._new_remember())
        self.query_one("#ai-settings-error", Static).update("Imported into a new draft only; Save & use commits it.")

    def on_unmount(self) -> None:
        self._provider_form_closed = True
        self._invalidate_discovery(clear_models=False)

    @on(Button.Pressed, "#ai-settings-cancel, #ai-setup-skip")
    def action_cancel(self) -> None:
        self._provider_form_closed = True
        self._invalidate_discovery(clear_models=False)
        self.dismiss(None)


class OmpBinScreen(ModalScreen[None]):
    """Configure an explicit OMP CLI executable override."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    OmpBinScreen { align: center middle; background: $background; }
    #omp-bin-box { width: 76; max-width: 100%; height: auto; max-height: 100%; padding: 1 2; border: round $accent; }
    #omp-bin-box Static { height: auto; margin-top: 1; }
    #omp-bin-box Horizontal { height: auto; margin-top: 1; }
    #omp-bin-box Button { margin-right: 1; min-width: 10; }
    #omp-bin-error { color: $error; }
    """

    def __init__(self, ide: "DataPugApp") -> None:
        super().__init__()
        self.ide = ide

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="omp-bin-box"):
            yield Static("OMP binary override")
            yield Static(
                f"Leave blank to use DataPug's managed OMP {OMP_VERSION} (bundled in release wheels or auto-downloaded and SHA-256 verified)."
            )
            yield Input(self.ide.session.omp_bin, placeholder=f"Managed OMP {OMP_VERSION} (blank) or absolute path to omp", id="omp-bin-input")
            yield Static("", id="omp-bin-error", markup=False)
            with Horizontal():
                yield Button("Save", id="omp-bin-save", variant="primary")
                yield Button("Cancel", id="omp-bin-cancel")

    def on_mount(self) -> None:
        self.query_one("#omp-bin-input", Input).focus()

    @on(Input.Submitted, "#omp-bin-input")
    @on(Button.Pressed, "#omp-bin-save")
    def _save(self) -> None:
        val = self.query_one("#omp-bin-input", Input).value.strip()
        if self.ide.update_settings(omp_bin=val):
            self.ide.ai_chats.providers_changed()
            self.dismiss(None)

    @on(Button.Pressed, "#omp-bin-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class ExecutionModeScreen(ModalScreen[None]):
    """Choose the workspace AI execution tier; revokes active workers on change."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ExecutionModeScreen { align: center middle; background: $background; }
    #exec-mode-box { width: 82; max-width: 100%; height: auto; max-height: 100%; padding: 1 2; border: round $accent; }
    #exec-mode-box Static { height: auto; margin-top: 1; }
    #exec-mode-box Horizontal { height: auto; margin-top: 1; }
    #exec-mode-box Button { margin-right: 1; min-width: 10; }
    #exec-mode-warning { color: $warning; }
    #exec-mode-error { color: $error; }
    """

    def __init__(self, ide: "DataPugApp") -> None:
        super().__init__()
        self.ide = ide

    def compose(self) -> ComposeResult:
        current = self.ide.session.ai_execution_mode()
        with VerticalScroll(id="exec-mode-box"):
            yield Static(f"Workspace execution mode · {self.ide.session.source.display}", markup=False)
            yield Static(
                "• Trusted host (default): host shell and dbt commands run without mid-turn approval prompts; provider keys stay scrubbed via loopback proxy.\n"
                "• Confined overlay: multi-file read/search/edit in isolated host overlay, no shell, explicit dbt command approval.\n"
                "• Container sandbox: isolated Docker/Podman worker over staged overlay (--cap-drop=ALL, --network none). Never falls back to host.",
                markup=False,
            )
            yield Select(
                [(_EXECUTION_MODE_LABELS[mode], mode) for mode in ("trusted_host", "overlay", "sandbox")],
                value=current,
                allow_blank=False,
                id="exec-mode-select",
            )
            yield Static(
                "WARNING: Trusted host commands run with your local OS account permissions and may modify files "
                "outside pre-Apply review or read local files/secrets.",
                id="exec-mode-warning",
                markup=False,
            )
            yield Static("", id="exec-mode-error", markup=False)
            with Horizontal():
                yield Button("Save", id="exec-mode-save", variant="primary")
                yield Button("Cancel", id="exec-mode-cancel")

    def on_mount(self) -> None:
        self._sync_warning()
        self.query_one("#exec-mode-select", Select).focus()

    @on(Select.Changed, "#exec-mode-select")
    def _sync_warning(self) -> None:
        val = self.query_one("#exec-mode-select", Select).value
        self.query_one("#exec-mode-warning").display = val == "trusted_host"

    @on(Button.Pressed, "#exec-mode-save")
    def _save(self) -> None:
        val = self.query_one("#exec-mode-select", Select).value
        if not isinstance(val, str):
            return
        try:
            self.ide.session.set_ai_execution_mode(val)
        except ValueError as exc:
            self.query_one("#exec-mode-error", Static).update(str(exc))
            return
        self.ide.ai_chats.providers_changed()
        self.dismiss(None)

    @on(Button.Pressed, "#exec-mode-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class SandboxLimitsScreen(ModalScreen[None]):
    """Configure container sandbox resource bounds and active task elapsed ceiling."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    SandboxLimitsScreen { align: center middle; background: $background; }
    #sandbox-limits-box { width: 76; max-width: 100%; height: auto; max-height: 100%; padding: 1 2; border: round $accent; }
    #sandbox-limits-box Static { height: auto; margin-top: 1; }
    #sandbox-limits-box Horizontal { height: auto; margin-top: 1; }
    #sandbox-limits-box Button { margin-right: 1; min-width: 10; }
    #sandbox-limits-error { color: $error; }
    """

    def __init__(self, ide: "DataPugApp") -> None:
        super().__init__()
        self.ide = ide

    def compose(self) -> ComposeResult:
        s = self.ide.session
        with VerticalScroll(id="sandbox-limits-box"):
            yield Static("Sandbox resource limits & task ceiling")
            yield Static("Container CPUs (1–64)")
            yield Input(str(s.ai_sandbox_cpus), type="integer", id="sandbox-cpus")
            yield Static("Container memory MiB (256–65536)")
            yield Input(str(s.ai_sandbox_memory_mb), type="integer", id="sandbox-memory")
            yield Static("Per-command timeout in seconds (5–3600)")
            yield Input(str(s.ai_sandbox_command_timeout), type="integer", id="sandbox-cmd-timeout")
            yield Static("Active agent task elapsed ceiling in seconds (0 = unlimited, or 60–86400; pauses during human prompts)")
            yield Input(str(s.ai_task_elapsed_seconds), type="integer", id="task-elapsed")
            yield Static("", id="sandbox-limits-error", markup=False)
            with Horizontal():
                yield Button("Save", id="sandbox-limits-save", variant="primary")
                yield Button("Cancel", id="sandbox-limits-cancel")

    def on_mount(self) -> None:
        self.query_one("#sandbox-cpus", Input).focus()

    @on(Button.Pressed, "#sandbox-limits-save")
    def _save(self) -> None:
        try:
            cpus = int(self.query_one("#sandbox-cpus", Input).value)
            mem = int(self.query_one("#sandbox-memory", Input).value)
            cmd_t = int(self.query_one("#sandbox-cmd-timeout", Input).value)
            task_t = int(self.query_one("#task-elapsed", Input).value)
        except ValueError:
            self.query_one("#sandbox-limits-error", Static).update("Enter whole numbers for all resource limits.")
            return
        if self.ide.update_settings(
            ai_sandbox_cpus=cpus,
            ai_sandbox_memory_mb=mem,
            ai_sandbox_command_timeout=cmd_t,
            ai_task_elapsed_seconds=task_t,
        ):
            self.ide.ai_chats.providers_changed()
            self.dismiss(None)

    @on(Button.Pressed, "#sandbox-limits-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class SampleRowsScreen(ModalScreen[None]):
    """Configure sample records per read under Data & Execution Permissions."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    SampleRowsScreen { align: center middle; background: $background; }
    #sample-rows-box { width: 72; max-width: 100%; height: auto; max-height: 100%; padding: 1 2; border: round $accent; }
    #sample-rows-box Static { height: auto; margin-top: 1; }
    #sample-rows-box Horizontal { height: auto; margin-top: 1; }
    #sample-rows-box Button { margin-right: 1; min-width: 10; }
    #sample-rows-error { color: $error; }
    """

    def __init__(self, ide: "DataPugApp") -> None:
        super().__init__()
        self.ide = ide

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="sample-rows-box"):
            yield Static("Sample records per read (1–1000)")
            yield Static(
                "Bounds returned rows for AI sample_table and test_query reads. "
                "Aggregates or unindexed scans can still inspect more rows on the database.",
                markup=False,
            )
            yield Input(str(self.ide.session.ai_config.sample_rows), type="integer", id="sample-rows-input")
            yield Static("", id="sample-rows-error", markup=False)
            with Horizontal():
                yield Button("Save", id="sample-rows-save", variant="primary")
                yield Button("Cancel", id="sample-rows-cancel")

    def on_mount(self) -> None:
        self.query_one("#sample-rows-input", Input).focus()

    @on(Input.Submitted, "#sample-rows-input")
    @on(Button.Pressed, "#sample-rows-save")
    def _save(self) -> None:
        try:
            value = int(self.query_one("#sample-rows-input", Input).value)
            if not 1 <= value <= 1000:
                raise ValueError
        except ValueError:
            self.query_one("#sample-rows-error", Static).update("Enter a whole number from 1 to 1000.")
            return
        from dataclasses import replace as _replace
        updated = _replace(self.ide.session.ai_config, sample_rows=value)
        if self.ide.update_settings(ai=updated):
            self.dismiss(None)

    @on(Button.Pressed, "#sample-rows-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class IsolatedTargetScreen(ModalScreen[None]):
    """Configure an isolated dbt validation target for this workspace."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    IsolatedTargetScreen { align: center middle; background: $background; }
    #iso-target-box { width: 72; max-width: 100%; height: auto; max-height: 100%; padding: 1 2; border: round $accent; }
    #iso-target-box Static { height: auto; margin-top: 1; }
    #iso-target-box Horizontal { height: auto; margin-top: 1; }
    #iso-target-box Button { margin-right: 1; min-width: 10; }
    #iso-target-error { color: $error; }
    """

    def __init__(self, ide: "DataPugApp") -> None:
        super().__init__()
        self.ide = ide

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="iso-target-box"):
            yield Static("Isolated validation target")
            yield Static("Optional disposable dbt target name for agent validation. Leave blank for none.")
            yield Input(self.ide.session.ai_isolated_target(), placeholder="e.g. dev_ai_scratch", id="iso-target-input")
            yield Static("", id="iso-target-error", markup=False)
            with Horizontal():
                yield Button("Save", id="iso-target-save", variant="primary")
                yield Button("Cancel", id="iso-target-cancel")

    def on_mount(self) -> None:
        self.query_one("#iso-target-input", Input).focus()

    @on(Input.Submitted, "#iso-target-input")
    @on(Button.Pressed, "#iso-target-save")
    def _save(self) -> None:
        val = self.query_one("#iso-target-input", Input).value.strip()
        try:
            self.ide.session.set_ai_isolated_target(val)
        except ValueError as exc:
            self.query_one("#iso-target-error", Static).update(str(exc))
            return
        self.dismiss(None)

    @on(Button.Pressed, "#iso-target-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class AdditionalRootsScreen(ModalScreen[None]):
    """Configure additional read-only file roots for this workspace."""

    BINDINGS = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    AdditionalRootsScreen { align: center middle; background: $background; }
    #add-roots-box { width: 80; max-width: 100%; height: auto; max-height: 100%; padding: 1 2; border: round $accent; }
    #add-roots-box Static { height: auto; margin-top: 1; }
    #add-roots-input { height: 8; }
    #add-roots-box Horizontal { height: auto; margin-top: 1; }
    #add-roots-box Button { margin-right: 1; min-width: 10; }
    #add-roots-error { color: $error; }
    """

    def __init__(self, ide: "DataPugApp") -> None:
        super().__init__()
        self.ide = ide

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="add-roots-box"):
            yield Static("Additional workspace file roots (one absolute path per line)")
            yield Static("Granted read-only outside the linked dbt project. No ancestor or home-directory scan.")
            yield DraftTextArea("\n".join(self.ide.session.ai_additional_roots()), id="add-roots-input")
            yield Static("", id="add-roots-error", markup=False)
            with Horizontal():
                yield Button("Save", id="add-roots-save", variant="primary")
                yield Button("Cancel", id="add-roots-cancel")

    def on_mount(self) -> None:
        self.query_one("#add-roots-input", TextArea).focus()

    @on(Button.Pressed, "#add-roots-save")
    def _save(self) -> None:
        lines = [line.strip() for line in self.query_one("#add-roots-input", TextArea).text.splitlines() if line.strip()]
        try:
            self.ide.session.set_ai_additional_roots(lines)
        except ValueError as exc:
            self.query_one("#add-roots-error", Static).update(str(exc))
            return
        self.ide.ai_chats.providers_changed()
        self.dismiss(None)

    @on(Button.Pressed, "#add-roots-cancel")
    def action_cancel(self) -> None:
        self.dismiss(None)


class SkillsPreviewScreen(ModalScreen[None]):
    """Read-only preview of bundled OMP agent skills and their launcher contracts."""

    BINDINGS = [Binding("escape", "close", "Close")]
    DEFAULT_CSS = """
    SkillsPreviewScreen { align: center middle; background: $background; }
    #skills-preview-box { width: 88; max-width: 100%; height: 85%; padding: 1 2; border: round $accent; }
    #skills-preview-box Static { height: auto; margin-bottom: 1; }
    #skills-preview-list { height: 1fr; }
    """

    def compose(self) -> ComposeResult:
        lines = []
        for skill in list_skills():
            lines.append(f"• {skill.name}")
            if skill.description:
                lines.append(f"  {skill.description}")
            lines.append("")
        with Vertical(id="skills-preview-box"):
            yield Static("Bundled AI skills · DataPug OMP launchers", markup=False)
            yield Static(
                "Skills guide agent investigation and verification. A skill cannot grant host capabilities, "
                "bypass permission settings, or execute SQL/dbt without host approval.",
                markup=False,
            )
            yield DraftTextArea("\n".join(lines).strip(), read_only=True, soft_wrap=True, id="skills-preview-list")
            yield Button("Close", id="skills-preview-close", variant="primary", compact=True)

    def on_mount(self) -> None:
        self.query_one("#skills-preview-close", Button).focus()

    @on(Button.Pressed, "#skills-preview-close")
    def action_close(self) -> None:
        self.dismiss(None)
