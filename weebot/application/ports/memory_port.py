"""MemoryPort — abstract storage for persistent cross-session memory."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from weakref import WeakKeyDictionary


class MemoryPort(ABC):
    """Port for persistent memory storage.

    Implementations store §-delimited entries in named files.
    """

    @property
    def write_lock(self) -> asyncio.Lock:
        """Hold it from ``read_entries`` to ``write_entries``: tool calls run side by side.

        One per event loop: a contended lock belongs to the loop that first waited on it.
        """
        locks = self.__dict__.setdefault("_write_locks", WeakKeyDictionary())
        return locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())

    @abstractmethod
    async def read_entries(self, file: str) -> list[str]:
        """Return all entries in *file*, or empty list if file doesn't exist."""
        ...

    @abstractmethod
    async def write_entries(self, file: str, entries: list[str]) -> None:
        """Overwrite *file* with *entries*, joining with the § delimiter."""
        ...

    @abstractmethod
    async def read_snapshot(self) -> str:
        """Return a formatted snapshot of all memory files for system prompt injection.

        Returns an empty string if no memory files contain data.
        """
        ...
