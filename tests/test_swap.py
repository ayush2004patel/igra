"""The database swap: what the target is after every kind of failure.

Per ARCHITECTURE.md sections 10.1 and 11.1, and TESTING.md section 7. The
target is identified by its OID: 'untouched' means that the original
database still has the target's name.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time

import psycopg
import pytest
from typer.testing import CliRunner

import igra.adapter.postgres as adapter
import igra.restore
from igra.adapter.postgres import DatabaseLock, RestoreError, connect, database_lock
from igra.cli import app
from igra.config import IgraConfig, save_config
from igra.locks import LockError
from igra.storage import METADATA_FILE_NAME, snapshot_dir
from tests.pg_server import TEST_DBNAME, TEST_PASSWORD, database_config

runner = CliRunner()


class Target:
    """The target database as seen from outside IGRA."""

    def __init__(self, server) -> None:
        self.server = server
        self.config = database_config(server)
        self.original_oid = self.oid()

    def databases(self) -> dict[str, int]:
        with self.server.admin_connection() as conn:
            return dict(conn.execute("SELECT datname, oid::int FROM pg_database").fetchall())

    def oid(self) -> int:
        return self.databases()[TEST_DBNAME]

    def leftovers(self) -> list[str]:
        return [name for name in self.databases() if name.startswith("igra_scratch_")]

    def previous(self) -> list[str]:
        return [name for name in self.databases() if "_prev_" in name]

    def admin(self) -> psycopg.Connection:
        """A superuser session inside the target, which IGRA may not terminate."""
        return psycopg.connect(
            host=self.server.host,
            port=self.server.port,
            user="igra_harness_admin",
            password=self.server.admin_password,
            dbname=TEST_DBNAME,
        )

    def kill(self, pid: int) -> None:
        with self.server.admin_connection() as conn:
            conn.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))

    def assert_untouched(self) -> None:
        assert self.oid() == self.original_oid
        assert self.previous() == []
        assert self.leftovers() == []

    def assert_replaced(self) -> None:
        databases = self.databases()
        assert databases[TEST_DBNAME] != self.original_oid
        assert [databases[name] for name in self.previous()] == [self.original_oid]
        assert self.leftovers() == []


@pytest.fixture
def target(private_server, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("IGRA_DB_PASSWORD", TEST_PASSWORD)
    save_config(IgraConfig(database=database_config(private_server)))
    assert runner.invoke(app, ["snapshot", "create", "base"]).exit_code == 0
    target = Target(private_server)
    yield target
    with private_server.admin_connection() as conn:
        conn.autocommit = True
        for name in target.previous() + target.leftovers():
            conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def restore():
    return runner.invoke(app, ["snapshot", "restore", "base", "--yes"])


def after(monkeypatch, name: str, action) -> None:
    """Run `action` once the restore stage `name` has done its work."""
    real = getattr(igra.restore, name)

    def wrapper(*args, **kwargs):
        value = real(*args, **kwargs)
        action()
        return value

    monkeypatch.setattr(igra.restore, name, wrapper)


def interrupt() -> None:
    raise KeyboardInterrupt


# --- Failures before the commit ----------------------------------------------


def test_success_keeps_and_names_the_previous_database(target):
    result = restore()
    assert result.exit_code == 0, result.output
    target.assert_replaced()
    assert f'DROP DATABASE "{target.previous()[0]}";' in result.output


def test_failure_of_the_second_rename_undoes_the_first(target, monkeypatch):
    def drop_scratch():
        with target.server.admin_connection() as conn:
            conn.autocommit = True
            for name in target.leftovers():
                conn.execute(f'DROP DATABASE "{name}" WITH (FORCE)')

    after(monkeypatch, "validate_restored_database", drop_scratch)
    result = restore()
    target.assert_untouched()
    assert result.exit_code == 1
    assert "untouched" in result.output
    assert "does not exist" in result.output


def test_session_that_cannot_be_terminated(target):
    with target.admin() as conn:
        conn.execute("SELECT 1")
        started = time.monotonic()
        result = restore()
        assert time.monotonic() - started < 15
        conn.execute("SELECT 1")  # it survived
    target.assert_untouched()
    assert result.exit_code == 1
    assert "untouched" in result.output


KILLED_BEFORE_COMMIT = """
import os, signal, psycopg
from igra.config import load_config
from igra.restore import restore_snapshot
psycopg.Connection.commit = lambda self: os.kill(os.getpid(), signal.SIGKILL)
restore_snapshot("base", load_config().database, os.environ["IGRA_DB_PASSWORD"])
"""


def test_process_killed_between_the_renames_and_the_commit(target):
    process = subprocess.run([sys.executable, "-c", KILLED_BEFORE_COMMIT], check=False)
    assert process.returncode == -9
    deadline = time.monotonic() + 5
    while True:
        try:
            with connect(target.config, TEST_PASSWORD) as conn, database_lock(conn, exclusive=True):
                break
        except (LockError, adapter.ConnectionError_):
            assert time.monotonic() < deadline
            time.sleep(0.05)
    assert target.oid() == target.original_oid
    assert target.previous() == []


# --- Lock handoff --------------------------------------------------------------


@pytest.mark.parametrize("check", [1, 2, 3], ids=["before-swap", "first", "second"])
def test_lock_lost_before_a_confirmation_stops_the_swap(target, monkeypatch, check):
    real = DatabaseLock.require_held
    calls = []

    def lose_then_check(self):
        calls.append(1)
        if len(calls) == check:
            target.kill(self._conn.info.backend_pid)
        real(self)

    monkeypatch.setattr(DatabaseLock, "require_held", lose_then_check)
    result = restore()
    assert len(calls) == check
    target.assert_untouched()
    assert result.exit_code == 1
    assert "lock on the database was lost" in result.output


def test_lock_lost_after_the_last_confirmation_is_already_covered(target, monkeypatch):
    real = DatabaseLock.require_held
    calls = []

    def check_then_lose(self):
        real(self)
        calls.append(1)
        if len(calls) == 3:
            target.kill(self._conn.info.backend_pid)

    monkeypatch.setattr(DatabaseLock, "require_held", check_then_lose)
    assert restore().exit_code == 0
    target.assert_replaced()


def test_rename_that_finished_without_any_confirmation_is_undone(target, monkeypatch):
    real = DatabaseLock.hand_over

    def too_late(self, pid, ended):
        target.kill(self._conn.info.backend_pid)
        deadline = time.monotonic() + 5
        while not ended():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        real(self, pid, ended)

    monkeypatch.setattr(DatabaseLock, "hand_over", too_late)
    result = restore()
    target.assert_untouched()
    assert result.exit_code == 1


def test_nothing_is_terminated_or_released_before_the_target_is_locked(target):
    """Otherwise clients and captures could get in between the two locks."""
    with (
        connect(target.config, TEST_PASSWORD) as client,
        connect(target.config, TEST_PASSWORD) as renaming,
        connect(target.config, TEST_PASSWORD) as conn,
        database_lock(conn, exclusive=True) as lock,
    ):
        deadline = time.monotonic() + 0.3
        with pytest.raises(LockError, match="could not be locked"):
            lock.hand_over(renaming.info.backend_pid, lambda: time.monotonic() > deadline)
        client.execute("SELECT 1")
        lock.require_held()


def test_no_session_can_enter_once_the_first_confirmation_is_made(target, monkeypatch):
    real = DatabaseLock._terminate_other_sessions
    entered = []

    def try_to_enter(self):
        try:
            with psycopg.connect(
                host=target.config.host, port=target.config.port, dbname=TEST_DBNAME,
                user=target.config.user, password=TEST_PASSWORD, options="-c lock_timeout=200",
                connect_timeout=2,
            ):
                entered.append(1)
        except psycopg.OperationalError:
            pass
        return real(self)

    monkeypatch.setattr(DatabaseLock, "_terminate_other_sessions", try_to_enter)
    result = restore()
    assert result.exit_code == 0, result.output
    assert entered == []


def test_reconnecting_clients_and_competing_captures(target):
    """Restores always succeed, and never end a session that holds IGRA's lock."""
    stop = threading.Event()
    interrupted: list[str] = []
    completed: list[int] = []

    def client():
        while not stop.is_set():
            try:
                with connect(target.config, TEST_PASSWORD) as conn:
                    while not stop.is_set():
                        conn.execute("SELECT 1")
                        time.sleep(0.005)
            except (adapter.ConnectionError_, psycopg.Error):
                pass

    def capture():
        while not stop.is_set():
            locked = False
            try:
                with (
                    connect(target.config, TEST_PASSWORD) as conn,
                    database_lock(conn, exclusive=False) as lock,
                ):
                    locked = True
                    time.sleep(0.01)
                    lock.require_held()
                    completed.append(1)
            except (adapter.ConnectionError_, psycopg.Error, LockError) as exc:
                if locked:
                    interrupted.append(repr(exc))
            time.sleep(0.05)

    threads = [threading.Thread(target=client) for _ in range(8)]
    threads += [threading.Thread(target=capture) for _ in range(2)]
    for thread in threads:
        thread.start()
    outcomes = []
    try:
        deadline = time.monotonic() + 30
        while len(outcomes) < 8 and time.monotonic() < deadline:
            result = restore()
            if "Another IGRA operation" not in result.output:  # a capture was running
                outcomes.append((result.exit_code, result.output))
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=10)
    assert [code for code, _ in outcomes] == [0] * 8, outcomes
    assert interrupted == []
    assert completed
    assert target.leftovers() == []


# --- The commit itself ---------------------------------------------------------


def lose_connection_during_commit(monkeypatch, *, committed: bool, error: BaseException) -> None:
    real = psycopg.Connection.commit

    def commit(self):
        if committed:
            real(self)
        self.close()
        raise error

    monkeypatch.setattr(psycopg.Connection, "commit", commit)


LOST = psycopg.OperationalError("server closed the connection unexpectedly")


@pytest.mark.parametrize("error", [LOST, KeyboardInterrupt()], ids=["lost", "ctrl-c"])
def test_commit_that_succeeded_unnoticed_is_reported_as_replaced(target, monkeypatch, error):
    lose_connection_during_commit(monkeypatch, committed=True, error=error)
    result = restore()
    monkeypatch.undo()
    target.assert_replaced()
    assert result.exit_code == 0, result.output
    assert "replaced" in result.output


@pytest.mark.parametrize(
    ("error", "code"), [(LOST, 1), (KeyboardInterrupt(), 130)], ids=["lost", "ctrl-c"]
)
def test_commit_that_never_happened_is_reported_as_untouched(target, monkeypatch, error, code):
    lose_connection_during_commit(monkeypatch, committed=False, error=error)
    result = restore()
    monkeypatch.undo()
    target.assert_untouched()
    assert result.exit_code == code, result.output
    assert "unknown" not in result.output


def test_commit_still_in_progress_is_waited_for(target, monkeypatch):
    real = psycopg.Connection.commit
    timers = []

    def commit(self):
        real_close = self.close
        self.close = lambda: None  # the server keeps working on it

        def finish():
            real(self)
            real_close()

        timers.append(threading.Timer(1, finish))
        timers[0].start()
        raise LOST

    monkeypatch.setattr(psycopg.Connection, "commit", commit)
    result = restore()
    timers[0].join()
    monkeypatch.undo()
    assert result.exit_code == 0, result.output
    target.assert_replaced()


@pytest.mark.parametrize("committed", [True, False])
def test_outcome_that_cannot_be_verified_is_unknown(target, monkeypatch, committed):
    lose_connection_during_commit(monkeypatch, committed=committed, error=LOST)
    real = adapter._swap_was_committed

    def server_is_gone(config, *args):
        monkeypatch.setattr(adapter, "_COMMIT_CHECK_SECONDS", 0.5)
        return real(config.model_copy(update={"port": 1}), *args)

    monkeypatch.setattr(adapter, "_swap_was_committed", server_is_gone)
    result = restore()
    monkeypatch.undo()
    assert result.exit_code == 5, result.output
    assert "unknown" in result.output
    # Nothing was deleted, and the advice printed is right in both cases.
    existing = target.previous() if committed else target.leftovers()
    assert len(existing) == 1
    assert f"'{existing[0]}' exists" in result.output


# --- Earlier stages and cleanup --------------------------------------------------


@pytest.mark.parametrize(
    "stage", ["create_database", "restore_database", "validate_restored_database"]
)
def test_ctrl_c_removes_the_scratch_database(target, monkeypatch, stage):
    after(monkeypatch, stage, interrupt)
    result = restore()
    target.assert_untouched()
    assert result.exit_code == 130
    assert "was not changed" in result.output


def test_ctrl_c_while_the_rename_waits(target, monkeypatch):
    monkeypatch.setattr(DatabaseLock, "_terminate_other_sessions", lambda self: interrupt())
    started = time.monotonic()
    result = restore()
    assert time.monotonic() - started < 4  # cancelled, not timed out
    target.assert_untouched()
    assert result.exit_code == 130


def test_validation_failure(target):
    path = snapshot_dir("base") / METADATA_FILE_NAME
    path.write_text(path.read_text().replace('"row_count": 3', '"row_count": 4'))
    result = restore()
    target.assert_untouched()
    assert result.exit_code == 1
    assert "expected 4, got 3" in result.output


def test_unreadable_metadata(target):
    (snapshot_dir("base") / METADATA_FILE_NAME).write_text("{ broken")
    result = restore()
    target.assert_untouched()
    assert result.exit_code == 4


def test_dump_edited_while_it_was_being_restored(target, monkeypatch):
    dump = snapshot_dir("base") / "dump.pgcustom"

    def edit():
        with open(dump, "r+b") as file:
            file.seek(-1, os.SEEK_END)
            file.write(b"X")

    after(monkeypatch, "restore_database", edit)
    result = restore()
    target.assert_untouched()
    assert result.exit_code == 4
    assert "changed while it was being restored" in result.output


@pytest.mark.parametrize("error", [RestoreError("simulated"), KeyboardInterrupt()])
def test_scratch_database_that_cannot_be_dropped_is_named(target, monkeypatch, error):
    def fail():
        raise error

    def cannot_drop(*args):
        raise RestoreError("simulated")

    after(monkeypatch, "restore_database", fail)
    monkeypatch.setattr(igra.restore, "drop_database", cannot_drop)
    result = restore()
    assert len(target.leftovers()) == 1
    assert target.leftovers()[0] in result.output
    assert target.oid() == target.original_oid
