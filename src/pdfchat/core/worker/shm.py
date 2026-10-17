"""Shared-memory slots the engine process writes rendered pixels into.

Large images skip the pipe: the engine copies pixels into a slot and replies with a small
:class:`ShmImage`; the client copies them out and frees the slot.
"""

import contextlib
import sys
import threading
from dataclasses import dataclass
from multiprocessing import shared_memory


@dataclass(frozen=True, slots=True)
class ShmImage:
    """A render result left in slot ``slot`` instead of being sent through the pipe."""

    width: int
    height: int
    stride: int
    slot: int
    nbytes: int


class SlotPool:
    """Equally sized segments owned (created and finally unlinked) by the client process."""

    def __init__(self, count: int, size: int) -> None:
        self.size = size
        self._segments: list[shared_memory.SharedMemory] = []
        try:
            for _ in range(count):
                self._segments.append(shared_memory.SharedMemory(create=True, size=size))
        except OSError:
            self.close()
            raise
        self._free = list(range(count))
        self._lock = threading.Lock()

    @property
    def names(self) -> list[str]:
        return [segment.name for segment in self._segments]

    def acquire(self) -> int | None:
        """Reserve a free slot, or return ``None`` when all are in use."""
        with self._lock:
            return self._free.pop() if self._free else None

    def release(self, slot: int) -> None:
        with self._lock:
            self._free.append(slot)

    def read(self, slot: int, nbytes: int) -> bytes:
        return bytes(self._segments[slot].buf[:nbytes])

    def close(self) -> None:
        for segment in self._segments:
            segment.close()
            with contextlib.suppress(FileNotFoundError):
                segment.unlink()
        self._segments.clear()


def attach(name: str) -> shared_memory.SharedMemory:
    """Open a segment created by another process without taking ownership of it."""
    if sys.version_info >= (3, 13):
        return shared_memory.SharedMemory(name=name, track=False)
    # Before 3.13 attaching also registers the segment with the resource tracker, which would
    # then unlink it when this process exits while the creator is still using it.
    from multiprocessing import resource_tracker

    register = resource_tracker.register
    resource_tracker.register = lambda *args, **kwargs: None
    try:
        return shared_memory.SharedMemory(name=name)
    finally:
        resource_tracker.register = register
