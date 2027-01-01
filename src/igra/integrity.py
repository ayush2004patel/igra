"""Snapshot integrity: SHA-256 checksum generation and verification.

Per DATA-MODEL.md section 5 (IntegrityRecord) and ARCHITECTURE.md section 8:
computed at capture time, recomputed and compared before any restore.
Never trusted blindly.
"""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from pydantic import BaseModel

from igra.files import open_binary

CHECKSUM_ALGORITHM = "sha256"
_CHUNK_SIZE = 65536  # 64KB - avoids loading large dumps fully into memory


class IntegrityRecord(BaseModel):
    algorithm: str
    checksum: str
    computed_at: datetime


class IntegrityError(Exception):
    """Raised when a checksum verification fails."""


def compute_checksum(file_path: Path | BinaryIO) -> str:
    """Compute the SHA-256 hex digest of the given file, reading in chunks."""
    hasher = hashlib.sha256()
    with open_binary(file_path, "rb") as f:
        while chunk := f.read(_CHUNK_SIZE):
            hasher.update(chunk)
    return hasher.hexdigest()


def build_integrity_record(file_path: Path | BinaryIO) -> IntegrityRecord:
    """Compute a checksum and wrap it as an IntegrityRecord, timestamped now."""
    return IntegrityRecord(
        algorithm=CHECKSUM_ALGORITHM,
        checksum=compute_checksum(file_path),
        computed_at=datetime.now(UTC),
    )


def save_integrity_record(record: IntegrityRecord, path: Path | BinaryIO) -> None:
    """Write the checksum to disk as plain text: '<algorithm>:<checksum>'.

    Kept as a simple plain-text format (not JSON) so it can also be
    inspected/verified with standard shell tools if needed.
    """
    with open_binary(path, "wb") as f:
        f.write(f"{record.algorithm}:{record.checksum}\n".encode())


def load_integrity_record(path: Path | BinaryIO) -> IntegrityRecord:
    """Read a checksum file written by save_integrity_record.

    computed_at is not stored in the plain-text format (only algorithm
    and checksum are persisted); this returns the record with
    computed_at set to the file's own modification time as a best-effort
    approximation, since the original computation time is not recoverable
    from this file alone.
    """
    with open_binary(path, "rb") as f:
        content = f.read().decode(errors="replace").strip()
        modified = os.fstat(f.fileno()).st_mtime
    algorithm, _, checksum = content.partition(":")
    if not algorithm or not checksum:
        raise IntegrityError(f"Malformed checksum file: {content!r}")
    mtime = datetime.fromtimestamp(modified, tz=UTC)
    return IntegrityRecord(algorithm=algorithm, checksum=checksum, computed_at=mtime)


def verify_checksum(file_path: Path | BinaryIO, record: IntegrityRecord) -> bool:
    """Return True if file_path's current checksum matches the record."""
    if record.algorithm != CHECKSUM_ALGORITHM:
        raise IntegrityError(
            f"Unsupported checksum algorithm: {record.algorithm!r}"
        )
    actual = compute_checksum(file_path)
    return actual == record.checksum
