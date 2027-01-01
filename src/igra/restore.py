"""Snapshot restore: orchestrates the staged, validated restore workflow.

Per ARCHITECTURE.md sections 10-11: this is explicitly NOT atomic.
Every stage is checked before proceeding; on any failure before the
final swap is committed, the target database is left untouched.

Sequence (ARCHITECTURE.md section 10):
    1. Verify checksum of dump.pgcustom
    2. Create a scratch database
    3. pg_restore into the scratch database
    4. Validate the scratch database against snapshot metadata
    5. Verify the checksum again, in case the dump was edited meanwhile
    6. In one transaction, rename the target to a previous-name and the
       scratch database to the target's name
    On failure or Ctrl-C at any of the above: drop scratch DB
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

import psycopg

from igra.adapter.postgres import (
    ConnectionError_,
    DatabaseLock,
    RestoreError,
    SwapUnknownError,
    connect,
    create_database,
    database_lock,
    drop_database,
    restore_database,
    swap_databases,
)
from igra.config import DatabaseConfig
from igra.integrity import IntegrityError, load_integrity_record, verify_checksum
from igra.locks import LockError, project_lock
from igra.metadata import load_metadata
from igra.storage import (
    CHECKSUM_FILE_NAME,
    DUMP_FILE_NAME,
    METADATA_FILE_NAME,
    SnapshotFiles,
    open_snapshot,
)
from igra.validation import validate_restored_database

FAILURE_STAGE_CHECKSUM = "checksum"
FAILURE_STAGE_SCRATCH_RESTORE = "scratch_restore"
FAILURE_STAGE_VALIDATION = "validation"
FAILURE_STAGE_REPLACEMENT = "replacement"

TARGET_STATE_UNTOUCHED = "untouched"
TARGET_STATE_REPLACED = "replaced"
TARGET_STATE_UNKNOWN = "unknown"

_MAX_IDENTIFIER_BYTES = 63


@dataclass
class RestoreResult:
    """Per DATA-MODEL.md section 8."""

    snapshot_name: str
    checksum_verified: bool = False
    scratch_restore_succeeded: bool = False
    validation_passed: bool = False
    replacement_completed: bool = False
    failure_stage: str | None = None
    failure_reason: str | None = None
    previous_database: str | None = None
    warnings: list[str] = field(default_factory=list)
    target_database_state: str = TARGET_STATE_UNTOUCHED


class RestoreInterrupted(KeyboardInterrupt):
    """Ctrl-C before the swap was committed. The target is unchanged."""

    def __init__(self, warnings: list[str]) -> None:
        super().__init__()
        self.warnings = warnings


def _scratch_db_name() -> str:
    return f"igra_scratch_{uuid.uuid4().hex[:12]}"


def _prev_db_name(target_dbname: str) -> str:
    """A unique name that says what it is a copy of and fits PostgreSQL's limit."""
    timestamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
    suffix = f"_prev_{timestamp}_{uuid.uuid4().hex[:6]}"
    kept = target_dbname.encode()[: _MAX_IDENTIFIER_BYTES - len(suffix)]
    return kept.decode(errors="ignore") + suffix


def restore_snapshot(
    name: str, config: DatabaseConfig, password: str
) -> RestoreResult:
    """Restore the target database to the state captured in snapshot `name`.

    Never described or implemented as atomic (ARCHITECTURE.md section 11).
    Returns a RestoreResult reflecting exactly which stage was reached,
    regardless of success or failure.

    Raises ConnectionError_ if the target cannot be reached, and LockError
    if a conflicting operation is running. Nothing has changed then.
    Raises RestoreInterrupted on Ctrl-C before the swap was committed.
    """
    # Each file is opened once and used through the whole restore, so the
    # bytes given to pg_restore are the bytes whose checksum was verified.
    with (
        project_lock(exclusive=False),
        open_snapshot(name) as snapshot,
        connect(config, password) as conn,
        database_lock(conn, exclusive=True) as lock,
    ):
        return _restore_opened_snapshot(name, snapshot, config, password, lock)


def _restore_opened_snapshot(
    name: str,
    snapshot: SnapshotFiles,
    config: DatabaseConfig,
    password: str,
    lock: DatabaseLock,
) -> RestoreResult:
    result = RestoreResult(snapshot_name=name, failure_stage=FAILURE_STAGE_CHECKSUM)
    scratch_name = _scratch_db_name()
    previous_name = _prev_db_name(config.dbname)
    scratch_may_exist = False
    try:
        # --- Stage 1: checksum verification ---
        dump_file = snapshot.open(DUMP_FILE_NAME)
        record = load_integrity_record(snapshot.open(CHECKSUM_FILE_NAME))
        if not verify_checksum(dump_file, record):
            raise IntegrityError("The dump does not match its checksum.")
        metadata = load_metadata(snapshot.open(METADATA_FILE_NAME))
        result.checksum_verified = True

        # --- Stage 2 + 3: create scratch DB, pg_restore into it ---
        result.failure_stage = FAILURE_STAGE_SCRATCH_RESTORE
        scratch_may_exist = True
        create_database(config, password, scratch_name)
        restore_database(config, password, scratch_name, dump_file)
        result.scratch_restore_succeeded = True

        # --- Stage 4: validation ---
        result.failure_stage = FAILURE_STAGE_VALIDATION
        scratch_config = config.model_copy(update={"dbname": scratch_name})
        with connect(scratch_config, password) as conn:
            validation = validate_restored_database(conn, metadata)
        if not validation.passed:
            raise RestoreError(validation.summary())
        result.validation_passed = True

        # The open dump can still be edited in place, so what pg_restore
        # read is only known to be right if it is right afterwards too.
        if not verify_checksum(dump_file, record):
            result.failure_stage = FAILURE_STAGE_CHECKSUM
            result.checksum_verified = False
            raise IntegrityError("The dump changed while it was being restored.")

        # --- Stage 5: protected replacement ---
        # Checked before the swap so that a lost lock never disturbs the
        # target's sessions. The swap confirms it again, twice.
        result.failure_stage = FAILURE_STAGE_REPLACEMENT
        lock.require_held()
        swap_databases(config, password, scratch_name, previous_name, lock)

    except SwapUnknownError as exc:
        # The scratch database may be the target now, so it is not dropped.
        result.target_database_state = TARGET_STATE_UNKNOWN
        result.failure_reason = (
            f"The connection was lost during the swap and the outcome could not be "
            f"verified: {exc}\nNothing was deleted. List the server's databases to check:\n"
            f"  '{previous_name}' exists: the restore took effect, and this is the "
            f"previous database.\n"
            f"  '{scratch_name}' exists: '{config.dbname}' was not changed, and this "
            f"is a leftover copy."
        )
        return result
    except KeyboardInterrupt as exc:
        if scratch_may_exist:
            _drop_scratch(config, password, scratch_name, result.warnings)
        raise RestoreInterrupted(result.warnings) from exc
    except (
        RestoreError,
        ConnectionError_,
        IntegrityError,
        LockError,
        psycopg.Error,
        OSError,
        ValueError,  # unreadable metadata
    ) as exc:
        if scratch_may_exist:
            _drop_scratch(config, password, scratch_name, result.warnings)
        result.failure_reason = str(exc).strip()
        return result

    result.failure_stage = None
    result.replacement_completed = True
    result.target_database_state = TARGET_STATE_REPLACED
    result.previous_database = previous_name
    return result


def _drop_scratch(
    config: DatabaseConfig, password: str, dbname: str, warnings: list[str]
) -> None:
    """Drop the scratch database, or name it in a warning. Never raises, so
    it cannot hide the failure that made the cleanup necessary."""
    try:
        drop_database(config, password, dbname)
    except RestoreError as exc:
        warnings.append(f"The temporary database '{dbname}' could not be removed: {exc}")
