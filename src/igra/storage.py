"""Snapshot storage: manages .igra/snapshots/<name>/ on disk.

Per ARCHITECTURE.md section 5:
    .igra/snapshots/<snapshot-name>/
        dump.pgcustom
        metadata.json
        checksum.sha256

Per the approved Week 1 decision: snapshot name collisions are rejected
outright (exit code 2 at the CLI layer) - no --force/overwrite in Week 1.

Snapshot names come from the user, so they are never trusted as paths
(ARCHITECTURE.md section 5.1). Snapshot contents are read and written
through open_snapshot(); the *_path helpers only name locations.
"""

from __future__ import annotations

import os
import re
import shutil
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import BinaryIO

from igra.config import IGRA_DIR_NAME
from igra.files import PRIVATE_DIR, UnsafePathError, is_symlink, open_directory, open_file

SNAPSHOTS_DIR_NAME = "snapshots"
DUMP_FILE_NAME = "dump.pgcustom"
METADATA_FILE_NAME = "metadata.json"
CHECKSUM_FILE_NAME = "checksum.sha256"

_NEW_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_UNFINISHED_NAME = re.compile(r"\.tmp-[0-9a-f]{12}")  # never a valid new name
_MAX_NAME_BYTES = 255  # one path component, on Linux and macOS


class SnapshotAlreadyExistsError(Exception):
    """Raised when a snapshot with the given name already exists."""


class SnapshotNotFoundError(Exception):
    """Raised when a requested snapshot does not exist."""


class SnapshotMovedError(Exception):
    """Raised when a snapshot directory was moved or replaced during an operation."""


class SnapshotFiles:
    """The files of one snapshot, reached through its open directory.

    Replacing the snapshot directory after it was opened has no effect here.
    """

    def __init__(self, dir_fd: int) -> None:
        self._dir_fd = dir_fd
        self._identity = _identity(os.fstat(dir_fd))
        self._files: list[BinaryIO] = []

    def open(self, file_name: str) -> BinaryIO:
        """Open an existing file. It is closed together with the snapshot."""
        return self._keep(open_file(file_name, self._dir_fd))

    def create(self, file_name: str) -> BinaryIO:
        """Create a file that must not exist yet, and open it for writing."""
        return self._keep(open_file(file_name, self._dir_fd, create=True))

    def _keep(self, file: BinaryIO) -> BinaryIO:
        self._files.append(file)
        return file

    def is_at(self, name: str, dir_fd: int) -> bool:
        """Whether `name` inside dir_fd is still this same directory."""
        return _identity(os.stat(name, dir_fd=dir_fd, follow_symlinks=False)) == self._identity

    def _refuse_links(self) -> None:
        with os.scandir(self._dir_fd) as entries:
            for entry in entries:
                if entry.is_symlink():
                    raise UnsafePathError(
                        f"The snapshot contains a symbolic link, '{entry.name}', "
                        "which IGRA does not use."
                    )

    def _close(self) -> None:
        for file in self._files:
            file.close()
        os.close(self._dir_fd)


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def validate_snapshot_name(name: str) -> None:
    """Refuse any name that is not a single path component.

    Looser than validate_new_snapshot_name, so that snapshots made by
    earlier versions stay usable.
    """
    if name in ("", ".", "..") or "/" in name or "\0" in name:
        raise UnsafePathError(f"Invalid snapshot name {name!r}: it must be a name, not a path.")
    if len(os.fsencode(name)) > _MAX_NAME_BYTES:
        raise UnsafePathError("Invalid snapshot name: it is too long.")


def validate_new_snapshot_name(name: str) -> None:
    if not _NEW_NAME.fullmatch(name):
        raise UnsafePathError(
            f"Invalid snapshot name {name!r}: use 1-100 ASCII letters, digits, '.', '_' "
            "or '-', starting with a letter or digit."
        )


def snapshots_root(project_dir: Path | None = None) -> Path:
    base = project_dir or Path.cwd()
    return base / IGRA_DIR_NAME / SNAPSHOTS_DIR_NAME


def snapshot_dir(name: str, project_dir: Path | None = None) -> Path:
    validate_snapshot_name(name)
    return snapshots_root(project_dir) / name


def dump_path(name: str, project_dir: Path | None = None) -> Path:
    return snapshot_dir(name, project_dir) / DUMP_FILE_NAME


def metadata_path(name: str, project_dir: Path | None = None) -> Path:
    return snapshot_dir(name, project_dir) / METADATA_FILE_NAME


def checksum_path(name: str, project_dir: Path | None = None) -> Path:
    return snapshot_dir(name, project_dir) / CHECKSUM_FILE_NAME


@contextmanager
def _open_root(project_dir: Path | None, *, create: bool = False) -> Iterator[int]:
    base = project_dir or Path.cwd()
    with open_directory(base, IGRA_DIR_NAME, SNAPSHOTS_DIR_NAME, create=create) as fd:
        yield fd


@contextmanager
def open_snapshot(name: str, project_dir: Path | None = None) -> Iterator[SnapshotFiles]:
    """Open an existing snapshot, refusing links on the way to it or inside it."""
    validate_snapshot_name(name)
    base = project_dir or Path.cwd()
    try:
        with open_directory(base, IGRA_DIR_NAME, SNAPSHOTS_DIR_NAME, name) as fd:
            snapshot = SnapshotFiles(os.dup(fd))
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise SnapshotNotFoundError(f"No snapshot named '{name}' exists.") from exc
    try:
        snapshot._refuse_links()
        yield snapshot
    finally:
        snapshot._close()


def require_in_place(
    name: str, snapshot: SnapshotFiles, project_dir: Path | None = None
) -> None:
    """Check that an open snapshot is still the one stored under `name`."""
    try:
        with open_snapshot(name, project_dir) as current:
            in_place = current._identity == snapshot._identity
    except SnapshotNotFoundError:
        in_place = False
    if not in_place:
        raise SnapshotMovedError("The snapshot directory was moved or replaced meanwhile.")


def snapshot_exists(name: str, project_dir: Path | None = None) -> bool:
    try:
        with open_snapshot(name, project_dir):
            return True
    except SnapshotNotFoundError:
        return False


def list_snapshot_names(project_dir: Path | None = None) -> list[str]:
    """Return every snapshot name, including links, which open_snapshot refuses."""
    try:
        with _open_root(project_dir) as root_fd, os.scandir(root_fd) as entries:
            return sorted(
                e.name
                for e in entries
                if (e.is_symlink() or e.is_dir()) and not _UNFINISHED_NAME.fullmatch(e.name)
            )
    except FileNotFoundError:
        return []


def create_unfinished_snapshot(name: str, project_dir: Path | None = None) -> str:
    """Create a hidden directory in which to build snapshot `name`.

    Returns the directory's own name. It becomes the snapshot only through
    publish_snapshot, so an interrupted capture never looks like one. Also
    removes what killed captures left behind: the caller must hold the
    exclusive project lock. Raises SnapshotAlreadyExistsError if the name is
    taken.
    """
    validate_new_snapshot_name(name)
    with _open_root(project_dir, create=True) as root_fd:
        if name in os.listdir(root_fd):
            raise SnapshotAlreadyExistsError(f"A snapshot named '{name}' already exists.")
        for entry in os.listdir(root_fd):
            if _UNFINISHED_NAME.fullmatch(entry):
                with suppress(UnsafePathError, SnapshotNotFoundError, OSError):
                    delete_snapshot_directory(entry, project_dir)
        unfinished = f".tmp-{uuid.uuid4().hex[:12]}"
        os.mkdir(unfinished, PRIVATE_DIR, dir_fd=root_fd)
    return unfinished


def publish_snapshot(
    unfinished: str, name: str, snapshot: SnapshotFiles, project_dir: Path | None = None
) -> None:
    """Give a complete snapshot its name, in one step."""
    require_in_place(unfinished, snapshot, project_dir)
    with _open_root(project_dir) as root_fd:
        os.rename(unfinished, name, src_dir_fd=root_fd, dst_dir_fd=root_fd)
    require_in_place(name, snapshot, project_dir)


def delete_snapshot_directory(name: str, project_dir: Path | None = None) -> None:
    """Delete a snapshot directory entirely.

    Used both for normal `igra snapshot delete` and for cleaning up a
    partially-written snapshot after a failed capture (ARCHITECTURE.md
    section 13).
    """
    # Opening it repeats every check immediately before deleting.
    with open_snapshot(name, project_dir) as snapshot:
        try:
            with _open_root(project_dir) as root_fd:
                _delete_checked(name, snapshot, root_fd)
        except FileNotFoundError as exc:
            raise SnapshotNotFoundError(f"Snapshot '{name}' no longer exists.") from exc


def _delete_checked(name: str, snapshot: SnapshotFiles, root_fd: int) -> None:
    try:
        if not snapshot.is_at(name, root_fd):
            raise UnsafePathError(f"'{name}' was replaced meanwhile; nothing was deleted.")
        # Relative to the open directory, and never follows links.
        shutil.rmtree(name, dir_fd=root_fd)
    except OSError as exc:
        if is_symlink(name, root_fd):
            raise UnsafePathError(
                f"'{name}' was replaced by a symbolic link; it was not followed."
            ) from exc
        raise
