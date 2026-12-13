"""Cursor persistence helpers."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Protocol, runtime_checkable


@runtime_checkable
class CursorStore(Protocol):
    """Protocol for cursor persistence. Implement this to store cursors your way."""

    def get(self, key: str = "_default") -> int: ...
    def set(self, cursor: int, key: str = "_default") -> None: ...


class FileCursorStore:
    """File-based cursor persistence with atomic writes.

    Usage::

        store = FileCursorStore("~/.local/share/valt/cursors.json")
        for page in client.sync.iter_pull(cursor=store.get("example")):
            process(page.entries)
            store.set(page.next_cursor, "example")
    """

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path).expanduser()

    def get(self, key: str = "_default") -> int:
        """Return the stored cursor for *key*, or ``0`` if not set."""
        if not self._path.exists():
            return 0
        data = json.loads(self._path.read_text())
        return int(data.get(key, 0))

    def set(self, cursor: int, key: str = "_default") -> None:
        """Persist *cursor* for *key* atomically."""
        data: dict[str, int] = {}
        if self._path.exists():
            data = json.loads(self._path.read_text())
        data[key] = cursor
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=self._path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(data, f)
            os.replace(tmp_path, self._path)
        except Exception:
            os.unlink(tmp_path)
            raise
