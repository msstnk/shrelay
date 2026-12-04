"""Per-path locks for file writes."""
from __future__ import annotations

import contextlib
import threading
from pathlib import Path
from typing import Iterator


class PathLockManager:
    """Per-path mutexes keyed by resolved path string, with reference counting."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._entries: dict[str, tuple[threading.Lock, int]] = {}

    @contextlib.contextmanager
    def acquire(self, resolved_path: Path) -> Iterator[None]:
        key = str(resolved_path)
        with self._guard:
            entry = self._entries.get(key)
            if entry is None:
                lock = threading.Lock()
                self._entries[key] = (lock, 1)
            else:
                lock, count = entry
                self._entries[key] = (lock, count + 1)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()
            with self._guard:
                cur_lock, count = self._entries[key]
                if count <= 1:
                    del self._entries[key]
                else:
                    self._entries[key] = (cur_lock, count - 1)
