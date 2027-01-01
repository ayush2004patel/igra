"""Project lock: keeps conflicting IGRA operations off the same snapshot files.

Per ARCHITECTURE.md section 5.3. Locks are always taken in the same order,
project lock first and database lock (adapter/postgres.py) second, and never
waited for, so IGRA operations cannot deadlock.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from igra.config import IGRA_DIR_NAME
from igra.files import open_directory, open_file

LOCK_FILE_NAME = "lock"


class LockError(Exception):
    """A lock is held by another operation, was lost, or cannot be used."""


@contextmanager
def project_lock(*, exclusive: bool, project_dir: Path | None = None) -> Iterator[None]:
    """Hold this project's lock, or raise LockError immediately.

    The operating system releases it when the process ends for any reason.
    Child processes do not inherit it.
    """
    base = project_dir or Path.cwd()
    with (
        open_directory(base, IGRA_DIR_NAME, create=True) as dir_fd,
        _open_lock_file(dir_fd) as file,
    ):
        try:
            fcntl.flock(file, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockError(
                "Another IGRA operation is running in this project. Try again when it finishes."
            ) from exc
        except OSError as exc:
            raise LockError(f"Could not lock this project's .igra directory: {exc}") from exc
        if not _is_current(file, dir_fd):
            raise LockError("Another process replaced .igra/lock. Try again.")
        yield


def _open_lock_file(dir_fd: int) -> BinaryIO:
    # Only ever created or opened for reading: nothing is written to it, so a
    # lock file that is a hard link to another file cannot damage that file.
    try:
        try:
            return open_file(LOCK_FILE_NAME, dir_fd)
        except FileNotFoundError:
            try:
                return open_file(LOCK_FILE_NAME, dir_fd, create=True)
            except FileExistsError:  # another operation created it first
                return open_file(LOCK_FILE_NAME, dir_fd)
    except OSError as exc:
        raise LockError(f"Could not open .igra/{LOCK_FILE_NAME}: {exc}") from exc


def _is_current(file: BinaryIO, dir_fd: int) -> bool:
    """Whether the locked file is still the one other operations will open."""
    try:
        current = os.stat(LOCK_FILE_NAME, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return os.path.samestat(os.fstat(file.fileno()), current)
