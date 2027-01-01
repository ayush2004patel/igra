"""A snapshot describes one moment, appears whole or not at all, and is private.

Per ARCHITECTURE.md sections 5.2 and 7.1.
"""

from __future__ import annotations

import os
import signal
import stat
import subprocess
import sys
import threading
import time

import psycopg
import pytest
from typer.testing import CliRunner

import igra.capture
from igra.adapter.postgres import DumpError, connect, drop_database
from igra.cli import app
from igra.storage import list_snapshot_names, snapshots_root

runner = CliRunner()


@pytest.fixture
def db(igra_project, monkeypatch, test_db_config, test_db_password):
    """Run SQL against the target; undo everything afterwards."""
    monkeypatch.setenv("IGRA_DB_PASSWORD", test_db_password)

    def execute(*statements: str):
        with connect(test_db_config, test_db_password) as conn:
            conn.autocommit = True
            for statement in statements:
                cursor = conn.execute(statement)
            return cursor.fetchall() if cursor.description else None

    execute(
        "CREATE TABLE extra AS SELECT generate_series(1, 100) AS n",
        "CREATE FUNCTION f() RETURNS int LANGUAGE sql AS 'SELECT 1'",
        "CREATE VIEW v AS SELECT 1 AS n",
        "CREATE MATERIALIZED VIEW m AS SELECT count(*) FROM extra",
    )
    execute.connect = lambda: connect(test_db_config, test_db_password)
    yield execute
    execute(
        "DROP MATERIALIZED VIEW m",
        "DROP TABLE IF EXISTS extra, added",
        "DROP VIEW v",
        "DROP FUNCTION f",
    )
    for (name,) in execute("SELECT datname FROM pg_database WHERE datname ~ '_prev_'"):
        drop_database(test_db_config, test_db_password, name)


def create(name: str = "s"):
    return runner.invoke(app, ["snapshot", "create", name])


def during_dump(monkeypatch, action, *, before: bool) -> None:
    real = igra.capture.dump_database

    def wrapper(*args):
        if before:
            action()
        real(*args)
        if not before:
            action()

    monkeypatch.setattr(igra.capture, "dump_database", wrapper)


def unfinished() -> list[str]:
    return [p.name for p in snapshots_root().iterdir() if p.name.startswith(".")]


# --- One moment ------------------------------------------------------------------


@pytest.mark.parametrize("before", [True, False], ids=["before-dump", "after-dump"])
def test_writes_during_capture_do_not_spoil_the_snapshot(db, monkeypatch, before):
    during_dump(
        monkeypatch,
        lambda: db("INSERT INTO extra VALUES (101)", "DELETE FROM extra WHERE n <= 10"),
        before=before,
    )
    assert create().exit_code == 0
    assert db("SELECT count(*) FROM extra") == [(91,)]
    result = runner.invoke(app, ["snapshot", "restore", "s", "--yes"])
    assert result.exit_code == 0, result.output
    assert db("SELECT count(*), min(n), max(n) FROM extra") == [(100, 1, 100)]


def test_continuous_writes(db):
    stop = threading.Event()

    def write():
        with db.connect() as conn:
            while not stop.is_set():
                conn.execute("INSERT INTO extra VALUES (0)")
                conn.commit()

    thread = threading.Thread(target=write)
    thread.start()
    try:
        results = [create(f"s{n}") for n in range(3)]
    finally:
        stop.set()
        thread.join()
    for n, result in enumerate(results):
        assert result.exit_code == 0, result.output
        restored = runner.invoke(app, ["snapshot", "restore", f"s{n}", "--yes"])
        assert restored.exit_code == 0, restored.output


@pytest.mark.parametrize(
    "statement",
    [
        "CREATE OR REPLACE FUNCTION f() RETURNS int LANGUAGE sql AS 'SELECT 2'",
        "CREATE OR REPLACE VIEW v AS SELECT 2 AS n",
        "CREATE TABLE added (n int)",
        "COMMENT ON TABLE extra IS 'x'; CREATE INDEX ON extra (n)",
    ],
    ids=["function", "view", "new-table", "index"],
)
def test_schema_change_during_capture_is_refused(db, monkeypatch, statement):
    during_dump(monkeypatch, lambda: db(*statement.split("; ")), before=True)
    result = create()
    assert result.exit_code != 0
    assert "schema changed" in result.output
    assert list_snapshot_names() == []
    assert unfinished() == []


@pytest.mark.parametrize(
    "statement", ["TRUNCATE extra", "ALTER TABLE extra ADD COLUMN x int", "DROP TABLE customers"]
)
def test_captured_tables_cannot_be_changed(db, monkeypatch, statement):
    def attempt():
        with pytest.raises(psycopg.errors.LockNotAvailable):
            db("SET lock_timeout = '200ms'", statement)

    during_dump(monkeypatch, attempt, before=True)
    result = create()
    assert result.exit_code == 0, result.output


def test_unrelated_activity_is_not_a_schema_change(db, monkeypatch):
    def activity():
        db(
            "CREATE TEMPORARY TABLE t (id serial PRIMARY KEY, x text DEFAULT 'a')",
            "REFRESH MATERIALIZED VIEW m",
            "ANALYZE",
            "VACUUM extra",
        )

    during_dump(monkeypatch, activity, before=True)
    result = create()
    assert result.exit_code == 0, result.output


def test_schema_change_waiting_for_the_capture_does_not_hang_it(db, monkeypatch):
    """pg_dump then waits behind the change, which waits for the capture."""
    threads = []

    def queue_change():
        threads.append(
            threading.Thread(target=db, args=("ALTER TABLE extra ADD COLUMN later int",))
        )
        threads[0].start()
        deadline = time.monotonic() + 5
        while db("SELECT count(*) FROM pg_locks WHERE NOT granted") == [(0,)]:
            assert time.monotonic() < deadline
            time.sleep(0.02)

    during_dump(monkeypatch, queue_change, before=True)
    started = time.monotonic()
    result = create()
    threads[0].join(timeout=5)
    assert time.monotonic() - started < 20
    assert result.exit_code != 0
    assert list_snapshot_names() == []


# --- All or nothing ----------------------------------------------------------------

STAGES = [
    "dump_database", "build_metadata", "save_metadata", "build_integrity_record",
    "save_integrity_record", "publish_snapshot",
]  # fmt: skip


@pytest.mark.parametrize("error", [DumpError("simulated"), OSError("full"), KeyboardInterrupt()])
@pytest.mark.parametrize("stage", STAGES)
def test_interrupted_capture_leaves_nothing(igra_project, monkeypatch, stage, error):
    monkeypatch.setenv("IGRA_DB_PASSWORD", "igra_dev_pass")

    def fail(*args, **kwargs):
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(igra.capture, stage, fail)
        assert create().exit_code != 0
    assert list_snapshot_names() == []
    assert unfinished() == []
    assert create().exit_code == 0


KILLED = """
import os, signal, igra.capture
from igra.cli import app
igra.capture.save_integrity_record = lambda *args: os.kill(os.getpid(), signal.SIGKILL)
app(["snapshot", "create", "s"])
"""


def test_killed_capture_is_invisible_and_cleaned_up(igra_project, monkeypatch):
    monkeypatch.setenv("IGRA_DB_PASSWORD", "igra_dev_pass")
    process = subprocess.run([sys.executable, "-c", KILLED], check=False)
    assert process.returncode == -signal.SIGKILL
    assert len(unfinished()) == 1
    assert list_snapshot_names() == []
    assert create().exit_code == 0
    assert list_snapshot_names() == ["s"]
    assert unfinished() == []


def test_existing_snapshot_is_never_replaced(igra_project, monkeypatch):
    monkeypatch.setenv("IGRA_DB_PASSWORD", "igra_dev_pass")
    assert create().exit_code == 0
    before = (snapshots_root() / "s").stat().st_ino
    assert create().exit_code == 2
    assert (snapshots_root() / "s").stat().st_ino == before


# --- Permissions ---------------------------------------------------------------------


@pytest.mark.parametrize("umask", [0o000, 0o002, 0o022])
def test_files_are_private_under_any_umask(tmp_path, monkeypatch, test_db_config, umask):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("IGRA_DB_PASSWORD", "igra_dev_pass")
    previous = os.umask(umask)
    try:
        c = test_db_config
        args = ["--host", c.host, "--port", str(c.port), "--dbname", c.dbname, "--user", c.user]
        assert runner.invoke(app, ["init", *args]).exit_code == 0
        assert create().exit_code == 0
    finally:
        os.umask(previous)
    paths = [tmp_path / ".igra", *(tmp_path / ".igra").rglob("*")]
    assert len(paths) == 8
    for path in paths:
        expected = 0o700 if path.is_dir() else 0o600
        assert stat.S_IMODE(path.stat().st_mode) == expected, path
