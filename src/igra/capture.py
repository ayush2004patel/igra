"""Snapshot capture: orchestrates dump + metadata + checksum generation.

Per ARCHITECTURE.md section 4 (Capture) and section 13 (Error Handling):
if any stage fails, no partial snapshot is left behind - the snapshot
directory is deleted and the original error is propagated.
"""

from __future__ import annotations

import os

import psycopg

from igra.adapter.postgres import (
    DatabaseLock,
    DumpError,
    consistent_view,
    database_lock,
    dump_database,
)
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
    create_unfinished_snapshot,
    delete_snapshot_directory,
    open_snapshot,
    publish_snapshot,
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

    Per ARCHITECTURE.md sections 5.2 and 7.1: the three files are built in a
    hidden directory that gets the snapshot's name only once all of them are
    complete. On failure or Ctrl-C it is deleted.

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
        unfinished = create_unfinished_snapshot(name)
    except SnapshotAlreadyExistsError as exc:
        raise CaptureError(str(exc)) from exc

    try:
        with open_snapshot(unfinished) as snapshot:
            try:
                metadata = _fill_snapshot(name, snapshot, config, password, conn)
                lock.require_held()
                publish_snapshot(unfinished, name, snapshot)
            except UnsafePathError:
                # The directory was replaced; what is there now is not ours to delete.
                raise
            except DumpError as exc:
                note = _discard(unfinished, snapshot)
                raise CaptureError(f"Snapshot capture failed during dump: {exc}{note}") from exc
            except Exception as exc:
                note = _discard(unfinished, snapshot)
                raise CaptureError(f"Snapshot capture failed: {exc}{note}") from exc
            except KeyboardInterrupt:
                _discard(unfinished, snapshot)
                raise
    except SnapshotNotFoundError as exc:
        raise CaptureError(f"Snapshot capture failed: {exc}") from exc
    return metadata


def _fill_snapshot(
    name: str,
    snapshot: SnapshotFiles,
    config: DatabaseConfig,
    password: str,
    conn: psycopg.Connection,
) -> SnapshotMetadata:
    dump_target = snapshot.create(DUMP_FILE_NAME)
    with consistent_view(conn, config, password) as snapshot_id:
        dump_database(config, password, dump_target, snapshot_id)
        metadata = build_metadata(
            name=name,
            config=config,
            conn=conn,
            dump_size_bytes=os.fstat(dump_target.fileno()).st_size,
        )
    save_metadata(metadata, snapshot.create(METADATA_FILE_NAME))
    integrity_record = build_integrity_record(snapshot.open(DUMP_FILE_NAME))
    save_integrity_record(integrity_record, snapshot.create(CHECKSUM_FILE_NAME))
    return metadata


def _discard(name: str, snapshot: SnapshotFiles) -> str:
    """Delete a failed capture, unless something else now has its name."""
    try:
        require_in_place(name, snapshot)
    except SnapshotMovedError:
        return " The snapshot directory was moved or replaced, so its files were not removed."
    delete_snapshot_directory(name)
    return ""
