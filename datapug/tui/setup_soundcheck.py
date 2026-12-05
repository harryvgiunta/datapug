"""A silent, practice-only soundcheck for the setup guide."""
from __future__ import annotations

from typing import TYPE_CHECKING

from textual import events
from textual.binding import Binding, BindingsMap
from textual.message import Message
from textual.widgets import Static

from datapug.keybindings import key_identity, key_label
from .palette import EditorPane
from .query_editor import QueryTextArea
from .results import ResultsTable

if TYPE_CHECKING:
    from .app import DataPugApp


_NAVIGATION_KEYS = frozenset(map(key_identity, ("tab", "shift+tab", "escape")))
# Action preferences, not chords: every printed note comes from a live binding.
_BAND = (
    ("Kazoo", "BWAAAP!", ("completion_accept", "completion_next", "completion_previous", "settings")),
    ("Triangle", "TING!", ("complete_local", "app.result_page(1)", "select_row", "narrow_column")),
    ("Drum", "BA-DUM!", ("run", "run_or_chat", "compile", "find_sql")),
)


class KeyRehearsal(Static, can_focus=True):
    """Translate chords into their normal meanings without invoking any action."""

    class EnsembleReady(Message):
        """All three instruments were played for the first time in this guide."""

    def __init__(self) -> None:
        super().__init__(id="guide-rehearsal", markup=False)
        self._fanfare = False
        self._meanings: dict[str, list[str]] = {}
        self._notes: dict[str, Binding] = {}
        self._played: dict[str, Binding] = {}

    @property
    def virtuoso(self) -> bool:
        return len(self._played) == len(_BAND)

    def load_keys(self, ide: DataPugApp, *, fanfare: bool) -> str:
        self._fanfare = fanfare
        self._meanings.clear()
        by_action: dict[str, list[Binding]] = {}
        for scope, bindings in (("Workspace", ide.BINDINGS), ("SQL editor", EditorPane.BINDINGS),
                                ("SQL editor", QueryTextArea.BINDINGS),
                                ("Results grid", ResultsTable.BINDINGS)):
            effective = BindingsMap(bindings)
            effective.apply_keymap(ide.session.completion_keys)
            for chord, actions in effective.key_to_bindings.items():
                for binding in actions:
                    if not binding.description:
                        continue
                    meanings = self._meanings.setdefault(key_identity(chord), [])
                    meaning = f"{scope}: {binding.description}"
                    if meaning not in meanings:
                        meanings.append(meaning)
                    by_action.setdefault(binding.action, []).append(binding)

        self._notes.clear()
        used = set(_NAVIGATION_KEYS)
        for instrument, _, actions in _BAND:
            # A settings change may move a credited chord onto a different action.
            # Never ask for an already-played chord to earn a second instrument.
            taken = used | {key_identity(note.key) for name, note in self._played.items() if name != instrument}
            for action in actions:
                note = next((b for b in by_action.get(action, ()) if key_identity(b.key) not in taken), None)
                if note is not None:
                    self._notes[instrument] = note
                    used.add(key_identity(note.key))
                    break

        self._show_feedback("")
        if fanfare:
            return "\n".join(f"{name}: {key_label(note.key)} / {note.description}"
                             for name, note in self._notes.items())
        return "  |  ".join(f"{key_label(note.key)}: {note.description}" for note in self._notes.values())

    def _show_feedback(self, feedback: str) -> None:
        if not self._fanfare:
            self.update(feedback or "Shortcut rehearsal (practice only)")
            return
        score = "  ".join(f"[{'x' if name in self._played else ' '}] {name}" for name, _, _ in _BAND)
        cue = "Luna's Golden Baton!" if self.virtuoso else f"{len(self._played)}/3 - Play any order."
        self.update("\n".join(part for part in (score, cue, feedback) if part))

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
        if self._fanfare:
            for name, sound, _ in _BAND:
                note = self._notes.get(name)
                if note is not None and key_identity(note.key) == identity:
                    feedback = f"{name}: {sound}  {feedback}"
                    if name not in self._played:
                        self._played[name] = note
                        if self.virtuoso:
                            self.post_message(self.EnsembleReady())
                    break
        self._show_feedback(feedback)
