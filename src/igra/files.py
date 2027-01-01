"""Filesystem access that cannot be redirected outside the project.

Checking a path and then using it leaves a gap in which a directory can be
replaced by a symbolic link. Instead, each directory below the project is
opened without following links, and everything inside it is reached through
that open directory (ARCHITECTURE.md section 5.1).
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import BinaryIO

# Snapshots contain the database's data, so only the owner may read them.
PRIVATE_DIR = 0o700
PRIVATE_FILE = 0o600


class UnsafePathError(Exception):
    """A name or path could lead outside the snapshot directory."""


def is_symlink(name: str, dir_fd: int) -> bool:
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
    except OSError:
        return False


def _open_no_follow(name: str, flags: int, dir_fd: int) -> int:
    try:
        return os.open(name, flags | os.O_NOFOLLOW, PRIVATE_FILE, dir_fd=dir_fd)
    except OSError as exc:
        # The error for a link differs between platforms, so look instead.
        if is_symlink(name, dir_fd):
            raise UnsafePathError(f"'{name}' is a symbolic link, which IGRA does not use.") from exc
        raise


@contextmanager
def open_directory(base: Path, *parts: str, create: bool = False) -> Iterator[int]:
    """Yield a descriptor for base/parts..., refusing links in any of parts."""
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(part, PRIVATE_DIR, dir_fd=fd)
            child = _open_no_follow(part, os.O_RDONLY | os.O_DIRECTORY, fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def open_file(name: str, dir_fd: int, *, create: bool = False) -> BinaryIO:
    """Open a regular file directly inside dir_fd, refusing links.

    With create, the file must not exist yet. Existing files are never
    written to: one could be a hard link to a file outside the project.
    """
    if create:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    else:
        flags = os.O_RDONLY | os.O_NONBLOCK  # do not hang if it is a named pipe
    fd = _open_no_follow(name, flags, dir_fd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise UnsafePathError(f"'{name}' is not a regular file.")
    # Reads are unbuffered so that subprocesses given this file see the same position.
    return os.fdopen(fd, "wb") if create else os.fdopen(fd, "rb", buffering=0)


@contextmanager
def open_binary(file: Path | BinaryIO, mode: str) -> Iterator[BinaryIO]:
    """Open a path, or rewind and reuse a file that is already open."""
    if isinstance(file, Path):
        with open(file, mode) as opened:
            yield opened
    else:
        file.seek(0)
        yield file
        file.flush()
