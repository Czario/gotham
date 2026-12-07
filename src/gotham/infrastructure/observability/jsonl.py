"""Process-safe JSONL appends and incremental reads (CONC-3, D-105).

Several workers (processes) and threads append to the same ledger files.
Each line goes to the file in one ``O_APPEND`` write under an exclusive
``flock``, so lines never interleave, whatever the platform does with large
writes. Readers take only complete lines, so a line being written by another
process is read on the next call, once its newline is there.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows: in-process lock only
    fcntl = None  # type: ignore[assignment]

_THREAD_LOCK = threading.Lock()


def append_line(path: str | Path, line: str) -> None:
    """Append *line* plus a newline to *path* as one locked write."""
    data = (line.rstrip("\n") + "\n").encode("utf-8")
    with _THREAD_LOCK:
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
        finally:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def read_complete_lines(path: str | Path, offset: int) -> tuple[list[str], int]:
    """Complete lines added to *path* after byte *offset*, and the new offset.

    A trailing line without its newline is left for the next call. A file
    shorter than *offset* (replaced or truncated) is read from the start.
    """
    target = Path(path)
    try:
        size = target.stat().st_size
    except FileNotFoundError:
        return [], 0
    if size < offset:
        offset = 0
    if size == offset:
        return [], offset
    with target.open("rb") as fh:
        fh.seek(offset)
        chunk = fh.read(size - offset)
    end = chunk.rfind(b"\n")
    if end < 0:
        return [], offset
    complete = chunk[: end + 1]
    lines = complete.decode("utf-8", errors="replace").splitlines()
    return lines, offset + len(complete)
