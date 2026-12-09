"""Persistent key IDs, scope definitions, and one-chord validation for keymaps."""
from __future__ import annotations

import re

from textual.keys import KEY_ALIASES, key_to_character

DEFAULT_COMPLETION_KEYS = {
    "completion_toggle": "escape",
    "completion_previous": "up",
    "completion_next": "down",
    "completion_accept": "tab",
}

KEYBINDING_SCOPES = (
    ("query_intellisense_open", "Query Editing · Intellisense Window Open"),
    ("query_intellisense_closed", "Query Editing · Intellisense Window Closed"),
    ("lineage", "Lineage"),
    ("menus", "Menus"),
    ("global", "Global"),
)
SCOPE_LABELS = dict(KEYBINDING_SCOPES)

_KEY_CHORD = re.compile(r"(?:(?:ctrl|alt|shift|super|meta|hyper)\+){0,6}[a-zA-Z0-9_]{1,48}")
_BINDING_ID = re.compile(r"[a-z][a-z0-9_]{1,63}")
_ALIASES = {alias: key for key, aliases in KEY_ALIASES.items() for alias in aliases}
_KEY_LABELS = {
    "escape": "Esc",
    "up": "Up Arrow",
    "down": "Down Arrow",
    "left": "Left Arrow",
    "right": "Right Arrow",
    "slash": "/",
    "plus": "+",
    "equals": "=",
    "minus": "-",
}


def key_identity(key: str) -> str:
    """Compare terminal aliases without changing the key actually recorded."""
    return _ALIASES.get(key, key)


def key_identities(keys: str) -> tuple[str, ...]:
    """Return canonical identities for a single or comma-separated key chord string."""
    return tuple(key_identity(part.strip()) for part in keys.split(",") if part.strip())


def key_label(key: str) -> str:
    if "," in key:
        return " / ".join(key_label(part.strip()) for part in key.split(",") if part.strip())
    return _KEY_LABELS.get(key, "+".join(part.replace("_", " ").title() for part in key.split("+")))


def is_typing_key(key: str) -> bool:
    character = key_to_character(key)
    return character is not None and character.isprintable()


def validate_key_chord(key: object, *, allow_multiple: bool = False) -> None:
    if not isinstance(key, str) or not key:
        raise ValueError("Choose one key or modified shortcut, such as Ctrl+G.")
    parts = [part.strip() for part in key.split(",")] if allow_multiple else [key]
    if not parts or any(not _KEY_CHORD.fullmatch(part) for part in parts):
        raise ValueError("Choose one key or modified shortcut, such as Ctrl+G.")


def validate_completion_key(key: object, *, action: str) -> None:
    validate_key_chord(key)
    assert isinstance(key, str)
    if action == "completion_toggle" and is_typing_key(key):
        raise ValueError("Use a non-typing shortcut to toggle IntelliSense, even when the suggestion list is closed.")
    if key_identity(key) == "escape" and action != "completion_toggle":
        raise ValueError("Esc is reserved for the IntelliSense toggle or cancelling an AI suggestion.")


def validate_binding_key(key: object, *, action: str, scope: str, allow_multiple: bool = False) -> None:
    if action in DEFAULT_COMPLETION_KEYS:
        validate_completion_key(key, action=action)
        return
    validate_key_chord(key, allow_multiple=allow_multiple)
    assert isinstance(key, str)
    if scope in {"query_intellisense_closed", "global"}:
        parts = [part.strip() for part in key.split(",")] if allow_multiple else [key]
        if any(is_typing_key(part) for part in parts):
            raise ValueError(f"Use a non-typing shortcut for {SCOPE_LABELS[scope]} actions.")


def completion_keymap(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or not value.keys() <= DEFAULT_COMPLETION_KEYS.keys():
        raise ValueError("Invalid IntelliSense shortcut IDs.")
    keys = DEFAULT_COMPLETION_KEYS | value
    for action, key in keys.items():
        validate_completion_key(key, action=action)
    if len({key_identity(key) for key in keys.values()}) != len(keys):
        raise ValueError("Choose a different key for each IntelliSense action.")
    return keys


def normalize_keybindings(value: object) -> dict[str, str]:
    """Validate persisted overrides for scoped non-completion keybindings."""
    if not isinstance(value, dict):
        raise ValueError("keybindings must be an object.")
    normalized: dict[str, str] = {}
    for binding_id, key in value.items():
        if not isinstance(binding_id, str) or not _BINDING_ID.fullmatch(binding_id):
            raise ValueError("Invalid keybinding ID.")
        if binding_id in DEFAULT_COMPLETION_KEYS:
            raise ValueError("IntelliSense keys belong in completion_keys.")
        validate_key_chord(key, allow_multiple=True)
        assert isinstance(key, str)
        normalized[binding_id] = key
    return normalized
