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


def _open_locked(path: str | Path) -> int:
    """Open *path* for append and lock it; if another process rotated the
    file while this one waited for the lock, reopen the new file instead."""
    while True:
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            same = os.fstat(fd).st_ino == os.stat(str(path)).st_ino
        except FileNotFoundError:
            same = False
        if same:
            return fd
        _close_locked(fd)


def _close_locked(fd: int) -> None:
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _rotate(path: Path, backups: int) -> None:
    """``path.N-1 -> path.N`` ... ``path -> path.1``; the oldest is dropped."""
    for n in range(backups - 1, 0, -1):
        older = path.with_name(f"{path.name}.{n}")
        if older.exists():
            os.replace(older, path.with_name(f"{path.name}.{n + 1}"))
    os.replace(path, path.with_name(f"{path.name}.1"))


def append_line(
    path: str | Path,
    line: str,
    *,
    max_bytes: int | None = None,
    backups: int = 0,
) -> None:
    """Append *line* plus a newline to *path* as one locked write.

    With *max_bytes* (OBS-4, D-107), a file that would grow past it is
    rotated first, under the same lock, keeping *backups* old files. A
    single line larger than the limit still goes in whole. A writer that was
    waiting on the old file's lock reopens the new file, so it neither writes
    to the backup nor rotates a second time.
    """
    data = (line.rstrip("\n") + "\n").encode("utf-8")
    target = Path(path)
    with _THREAD_LOCK:
        fd = _open_locked(target)
        try:
            if max_bytes and backups > 0:
                size = os.fstat(fd).st_size
                if size > 0 and size + len(data) > max_bytes:
                    _rotate(target, backups)
                    _close_locked(fd)
                    fd = _open_locked(target)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                view = view[written:]
        finally:
            _close_locked(fd)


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
