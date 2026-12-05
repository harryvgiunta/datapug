"""Practice workspace shortcuts without dispatching them."""
from __future__ import annotations

from typing import TYPE_CHECKING

from textual import events
from textual.binding import BindingsMap
from textual.widgets import Static

from datapug.keybindings import key_identity, key_label
from .palette import EditorPane
from .query_editor import QueryTextArea
from .results import ResultsTable

if TYPE_CHECKING:
    from .app import DataPugApp


_NAVIGATION_KEYS = frozenset(map(key_identity, ("tab", "shift+tab", "escape", "ctrl+q")))


class KeyRehearsal(Static, can_focus=True):
    """Translate chords into their normal meanings without invoking any action."""

    def __init__(self) -> None:
        super().__init__(id="guide-rehearsal", markup=False)
        self._meanings: dict[str, list[str]] = {}

    def load_keys(self, ide: DataPugApp) -> str:
        self._meanings.clear()
        examples: dict[str, str] = {}
        for scope, bindings in (("Workspace", ide.BINDINGS), ("SQL editor", EditorPane.BINDINGS),
                                ("SQL editor", QueryTextArea.BINDINGS),
                                ("Results grid", ResultsTable.BINDINGS)):
            effective = BindingsMap(bindings)
            effective.apply_keymap(ide.session.completion_keys)
            for chord, actions in effective.key_to_bindings.items():
                identity = key_identity(chord)
                for binding in actions:
                    if not binding.description:
                        continue
                    meanings = self._meanings.setdefault(identity, [])
                    meaning = f"{scope}: {binding.description}"
                    if meaning not in meanings:
                        meanings.append(meaning)
                    if (binding.action in {"run", "complete_local", "completion_accept", "completion_next"}
                            and identity not in _NAVIGATION_KEYS):
                        examples.setdefault(binding.action, f"{key_label(chord)}: {binding.description}")
        self.update("Press a shortcut to practice")
        return "  |  ".join(examples.values())

    def check_consume_key(self, key: str, character: str | None) -> bool:
        # Also exclude parent priority bindings, checked before the focused on_key.
        return key_identity(key) not in _NAVIGATION_KEYS

    def on_key(self, event: events.Key) -> None:
        identity = key_identity(event.key)
        if identity in _NAVIGATION_KEYS:
            return
        event.stop()
        event.prevent_default()
        meanings = self._meanings.get(identity)
        feedback = (f"{key_label(event.key)} (practice only)\n" + "\n".join(meanings) if meanings
                    else "No matching workspace, editor or results binding")
        self.update(feedback)
