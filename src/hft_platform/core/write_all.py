"""Blocking writes for off-loop persistence workers."""

from collections.abc import Callable


def write_all(fd: int, payload: bytes, write: Callable[[int, memoryview], int]) -> None:
    """Advance only by confirmed bytes. A zero-progress write cannot produce a durable record."""
    remaining = memoryview(payload)
    while remaining:
        count = write(fd, remaining)
        if type(count) is not int or not 0 < count <= len(remaining):
            raise OSError("invalid write length")
        remaining = remaining[count:]
