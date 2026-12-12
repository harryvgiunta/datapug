"""Manual graph positions, separate from project files and executable workspace state."""
from __future__ import annotations

from hashlib import sha256
from os.path import normcase, normpath
from pathlib import Path

from datapug.storage import _JSONStore


def _positions(value: object) -> dict:
    if not isinstance(value, dict) or len(value) > 40_000:
        raise ValueError('Invalid lineage layout')
    for key, pair in value.items():
        if (not isinstance(key, str) or not key or not isinstance(pair, list) or len(pair) != 2
                or any(type(n) not in (int, float) or not -100_000_000 <= n <= 100_000_000 for n in pair)):
            raise ValueError('Invalid lineage card position')
    return value


class LineagePositions(_JSONStore):
    """Only moved cards have entries. Never use a node or project name as a filename."""

    def __init__(self, directory: Path, source: str, home: str) -> None:
        identity = f'{source}\0{normcase(normpath(home))}'
        digest = sha256(identity.encode('utf-8')).hexdigest()
        super().__init__(directory, f'lineage-{digest}', {}, _positions)

    def load(self) -> dict[str, tuple[float, float]]:
        return {key: (x, y) for key, (x, y) in self.document.items()}

    def save(self, positions: dict[str, tuple[float, float]]) -> None:
        self._save({key: [x, y] for key, (x, y) in positions.items()})
