"""Durable filesystem primitives shared by the stores.

The relay keeps its state as plain files so that a person can read a thread
with ``ls`` and ``cat``. These helpers make sure a reader never sees a partial
file and that a writer never replaces a file it did not mean to replace.

POSIX only: ``fcntl`` locks and hard links are required.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import secrets
from collections.abc import Iterator
from pathlib import Path

_FILE_MODE = 0o600
_DIR_MODE = 0o700


def ensure_dir(path: Path) -> Path:
    path.mkdir(mode=_DIR_MODE, parents=True, exist_ok=True)
    return path


def _fsync_dir(directory: Path) -> None:
    """Persist a rename or link; skipped on filesystems that refuse it."""
    with contextlib.suppress(OSError):
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write_temp(target: Path, text: str) -> Path:
    temp = target.with_name(f".{target.name}.{secrets.token_hex(6)}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, _FILE_MODE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return temp


def write_atomic(target: Path, text: str) -> None:
    """Replace ``target`` with ``text``; readers see the old or the new file."""
    ensure_dir(target.parent)
    temp = _write_temp(target, text)
    try:
        temp.replace(target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    _fsync_dir(target.parent)


def create_exclusive(target: Path, text: str) -> None:
    """Create ``target`` with ``text``; raise ``FileExistsError`` if it exists.

    The content is written to a temporary file and then hard-linked into
    place. ``link`` fails if the name is taken, so an existing file is never
    overwritten, and the new file appears fully written.
    """
    ensure_dir(target.parent)
    temp = _write_temp(target, text)
    try:
        os.link(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    _fsync_dir(target.parent)


@contextlib.contextmanager
def exclusive_lock(target: Path) -> Iterator[None]:
    """Hold an exclusive lock on ``<target>.lock`` for a read-modify-write of ``target``."""
    ensure_dir(target.parent)
    fd = os.open(target.with_name(target.name + ".lock"), os.O_WRONLY | os.O_CREAT, _FILE_MODE)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def append_line(target: Path, line: str) -> None:
    """Append one newline-terminated line under an exclusive lock."""
    if "\n" in line:
        raise ValueError("append_line takes a single line without a newline")
    ensure_dir(target.parent)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, _FILE_MODE)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
