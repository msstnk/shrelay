"""Per-path locks for file writes."""
from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import AsyncIterator


class PathLockManager:
    """Per-path mutexes keyed by resolved path string, with reference counting.

    All lock holders are async handlers, so the mutexes are
    asyncio.Lock objects: acquiring a contended lock suspends the
    caller instead of blocking the event-loop thread. (The previous
    threading.Lock version deadlocked the whole daemon when a second
    request for the same path arrived while the first was suspended
    at an await with the lock held.)
    """

    def __init__(self) -> None:
        self._entries: dict[str, tuple[asyncio.Lock, int]] = {}

    @contextlib.asynccontextmanager
    async def acquire(self, resolved_path: Path) -> AsyncIterator[None]:
        key = str(resolved_path)
        entry = self._entries.get(key)
        if entry is None:
            lock = asyncio.Lock()
            self._entries[key] = (lock, 1)
        else:
            lock, count = entry
            self._entries[key] = (lock, count + 1)
        try:
            await lock.acquire()
            try:
                yield
            finally:
                lock.release()
        finally:
            cur_lock, count = self._entries[key]
            if count <= 1:
                del self._entries[key]
            else:
                self._entries[key] = (cur_lock, count - 1)
