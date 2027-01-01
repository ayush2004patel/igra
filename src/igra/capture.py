"""Snapshot capture: orchestrates dump + metadata + checksum generation.

Per ARCHITECTURE.md section 4 (Capture) and section 13 (Error Handling):
if any stage fails, no partial snapshot is left behind - the snapshot
directory is deleted and the original error is propagated.
"""

from __future__ import annotations

import os

import psycopg

from igra.adapter.postgres import DatabaseLock, DumpError, database_lock, dump_database
from igra.config import DatabaseConfig
from igra.files import UnsafePathError
from igra.integrity import build_integrity_record, save_integrity_record
from igra.locks import project_lock
from igra.metadata import SnapshotMetadata, build_metadata, save_metadata
from igra.storage import (
    CHECKSUM_FILE_NAME,
    DUMP_FILE_NAME,
    METADATA_FILE_NAME,
    SnapshotAlreadyExistsError,
    SnapshotFiles,
    SnapshotMovedError,
    SnapshotNotFoundError,
    create_snapshot_directory,
    delete_snapshot_directory,
    open_snapshot,
    require_in_place,
)


class CaptureError(Exception):
    """Raised when snapshot capture fails at any stage."""


def create_snapshot(
    name: str,
    config: DatabaseConfig,
    password: str,
    conn: psycopg.Connection,
) -> SnapshotMetadata:
    """Capture the current database state as a new named snapshot.

    Stages, per ARCHITECTURE.md section 4:
        1. Create snapshot directory (fails fast if name collides)
        2. pg_dump -Fc -> dump.pgcustom
        3. Build and save metadata.json
        4. Compute and save checksum.sha256

    On failure at any stage after directory creation, the partial
    snapshot directory is deleted before the error is raised - the
    project directory is never left with a misleadingly "complete"
    but actually broken snapshot.

    Raises LockError, before creating anything, if a conflicting operation
    is running in this project or on this database.
    """
    with project_lock(exclusive=True), database_lock(conn, exclusive=False) as lock:
        return _create_locked_snapshot(name, config, password, conn, lock)


def _create_locked_snapshot(
    name: str,
    config: DatabaseConfig,
    password: str,
    conn: psycopg.Connection,
    lock: DatabaseLock,
) -> SnapshotMetadata:
    try:
        create_snapshot_directory(name)
    except SnapshotAlreadyExistsError as exc:
        raise CaptureError(str(exc)) from exc

    try:
        with open_snapshot(name) as snapshot:
            return _fill_snapshot(name, snapshot, config, password, conn, lock)
    except SnapshotNotFoundError as exc:
        raise CaptureError(f"Snapshot capture failed: {exc}") from exc


def _fill_snapshot(
    name: str,
    snapshot: SnapshotFiles,
    config: DatabaseConfig,
    password: str,
    conn: psycopg.Connection,
    lock: DatabaseLock,
) -> SnapshotMetadata:
    try:
        dump_target = snapshot.create(DUMP_FILE_NAME)
        dump_database(config, password, dump_target)

        metadata = build_metadata(
            name=name,
            config=config,
            conn=conn,
            dump_size_bytes=os.fstat(dump_target.fileno()).st_size,
        )
        save_metadata(metadata, snapshot.create(METADATA_FILE_NAME))

        integrity_record = build_integrity_record(snapshot.open(DUMP_FILE_NAME))
        save_integrity_record(integrity_record, snapshot.create(CHECKSUM_FILE_NAME))
        lock.require_held()
        require_in_place(name, snapshot)

    except UnsafePathError:
        # The directory was replaced; what is there now is not ours to delete.
        raise
    except DumpError as exc:
        note = _discard(name, snapshot)
        raise CaptureError(f"Snapshot capture failed during dump: {exc}{note}") from exc
    except Exception as exc:
        note = _discard(name, snapshot)
        raise CaptureError(f"Snapshot capture failed: {exc}{note}") from exc

    return metadata


def _discard(name: str, snapshot: SnapshotFiles) -> str:
    """Delete a failed capture, unless something else now has its name."""
    try:
        require_in_place(name, snapshot)
    except SnapshotMovedError:
        return " The snapshot directory was moved or replaced, so its files were not removed."
    delete_snapshot_directory(name)
    return ""
