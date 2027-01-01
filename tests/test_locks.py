"""How the project and database locks behave when things go wrong.

Conflicts between real commands are covered by test_concurrent_operations.py.
"""

from __future__ import annotations

import errno
import os
import signal
import subprocess
import sys
import time

import psycopg
import pytest
from typer.testing import CliRunner

import igra.capture
import igra.locks
import igra.restore
from igra.adapter.postgres import DumpError, connect, database_lock
from igra.capture import CaptureError, create_snapshot
from igra.cli import app
from igra.config import DatabaseConfig, IgraConfig, save_config
from igra.files import UnsafePathError
from igra.locks import LockError, project_lock
from igra.restore import restore_snapshot
from igra.storage import list_snapshot_names
from tests.pg_server import TEST_DBNAME, TEST_PASSWORD, database_config

runner = CliRunner()


@pytest.fixture
def project(tmp_path, monkeypatch, test_db_config, test_db_password):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("IGRA_DB_PASSWORD", test_db_password)
    save_config(IgraConfig(database=test_db_config))
    with connect(test_db_config, test_db_password) as conn:
        create_snapshot("base", test_db_config, test_db_password, conn)
    return tmp_path


def assert_all_free(config, password) -> None:
    with (
        project_lock(exclusive=True),
        connect(config, password) as conn,
        database_lock(conn, exclusive=True),
    ):
        pass


def databases(config, password) -> dict[str, int]:
    with connect(config, password) as conn:
        return dict(conn.execute("SELECT datname, oid::int FROM pg_database").fetchall())


def end_other_sessions(config, password) -> None:
    """What an administrator, a restart or a network failure does to a session."""
    with connect(config, password) as conn:
        conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = %s AND pid <> pg_backend_pid()",
            (config.dbname,),
        )


# --- Lifetime ---------------------------------------------------------------

HOLDER = """
import subprocess, sys, time
from igra.adapter.postgres import connect, database_lock
from igra.config import DatabaseConfig
from igra.locks import project_lock
host, port, dbname, user, password = sys.argv[1:]
config = DatabaseConfig(host=host, port=port, dbname=dbname, user=user)
with project_lock(exclusive=True), connect(config, password) as c, database_lock(c, exclusive=True):
    child = subprocess.Popen(["sleep", "30"], stdout=subprocess.DEVNULL)
    print(child.pid, flush=True)
    time.sleep(30)
"""


def test_a_killed_process_leaves_no_lock_even_if_its_child_survives(
    project, test_db_config, test_db_password
):
    c = test_db_config
    args = [c.host, str(c.port), c.dbname, c.user, test_db_password]
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, *args], stdout=subprocess.PIPE, text=True
    )
    child = int(holder.stdout.readline())
    try:
        with pytest.raises(LockError), project_lock(exclusive=False):
            pass
        with (
            connect(c, test_db_password) as conn,
            pytest.raises(LockError),
            database_lock(conn, exclusive=False),
        ):
            pass
        holder.kill()
        holder.wait(timeout=5)
        os.kill(child, 0)  # still running
        deadline = time.monotonic() + 5
        while True:
            try:
                assert_all_free(c, test_db_password)
                break
            except LockError:
                assert time.monotonic() < deadline, "the lock was not released"
                time.sleep(0.02)
    finally:
        holder.kill()
        os.kill(child, signal.SIGKILL)
        holder.stdout.close()
        holder.wait(timeout=5)


@pytest.mark.parametrize("error", [DumpError("simulated"), KeyboardInterrupt()], ids=["error", "ctrl-c"])
def test_failed_capture_releases_locks_on_a_connection_that_stays_open(
    project, monkeypatch, test_db_config, test_db_password, error
):
    def fail(*args):
        raise error

    monkeypatch.setattr(igra.capture, "dump_database", fail)
    with connect(test_db_config, test_db_password) as conn:
        with pytest.raises((CaptureError, KeyboardInterrupt)):
            create_snapshot("new", test_db_config, test_db_password, conn)
        assert_all_free(test_db_config, test_db_password)


def test_lock_is_released_when_the_transaction_has_failed(
    project, test_db_config, test_db_password
):
    with connect(test_db_config, test_db_password) as conn:
        with pytest.raises(psycopg.Error), database_lock(conn, exclusive=True):
            conn.execute("SELECT * FROM no_such_table")
        assert_all_free(test_db_config, test_db_password)


def test_refused_by_the_database_lock_releases_the_project_lock(
    project, test_db_config, test_db_password
):
    with (
        connect(test_db_config, test_db_password) as conn,
        database_lock(conn, exclusive=True),
    ):
        for command in (["create", "new"], ["restore", "base", "--yes"]):
            result = runner.invoke(app, ["snapshot", *command])
            assert result.exit_code == 1
            assert "Another IGRA operation is using database" in result.output
            with project_lock(exclusive=True):
                pass
    assert list_snapshot_names() == ["base"]


def test_failed_restore_releases_both_locks(
    project, monkeypatch, test_db_config, test_db_password
):
    def fail(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(igra.restore, "create_database", fail)
    with pytest.raises(KeyboardInterrupt):
        restore_snapshot("base", test_db_config, test_db_password)
    assert_all_free(test_db_config, test_db_password)


# --- Losing the database lock ----------------------------------------------


def test_restore_that_lost_its_lock_leaves_the_target_untouched(
    project, monkeypatch, test_db_config, test_db_password
):
    before = databases(test_db_config, test_db_password)
    real = igra.restore.validate_restored_database

    def lose_lock(*args):
        end_other_sessions(test_db_config, test_db_password)
        return real(*args)

    def must_not_run(*args):
        raise AssertionError("started the swap without the lock")

    monkeypatch.setattr(igra.restore, "validate_restored_database", lose_lock)
    monkeypatch.setattr(igra.restore, "terminate_connections", must_not_run)
    result = restore_snapshot("base", test_db_config, test_db_password)
    assert (result.failure_stage, result.target_database_state) == ("replacement", "untouched")
    assert databases(test_db_config, test_db_password) == before


def test_capture_that_lost_its_lock_leaves_no_snapshot(
    project, monkeypatch, test_db_config, test_db_password
):
    real = igra.capture.build_integrity_record

    def lose_lock(*args):  # after the last query the capture itself makes
        end_other_sessions(test_db_config, test_db_password)
        return real(*args)

    monkeypatch.setattr(igra.capture, "build_integrity_record", lose_lock)
    with (
        connect(test_db_config, test_db_password) as conn,
        pytest.raises(CaptureError, match="lock on the database was lost"),
    ):
        create_snapshot("new", test_db_config, test_db_password, conn)
    assert list_snapshot_names() == ["base"]


def test_require_held_notices_a_released_lock(project, test_db_config, test_db_password):
    with (
        connect(test_db_config, test_db_password) as conn,
        database_lock(conn, exclusive=False) as lock,
    ):
        lock.require_held()
        conn.execute("SELECT pg_advisory_unlock_all()")
        with pytest.raises(LockError, match="lost"):
            lock.require_held()


def test_lock_session_timeouts(project, test_db_config, test_db_password):
    with (
        connect(test_db_config, test_db_password) as conn,
        database_lock(conn, exclusive=True),
    ):
        assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
        settings = dict(conn.execute("SELECT name, setting FROM pg_settings").fetchall())
    assert settings["idle_in_transaction_session_timeout"] == "0"
    assert settings.get("idle_session_timeout", "0") == "0"
    idle, interval, count = (
        int(settings[f"tcp_keepalives_{name}"]) for name in ("idle", "interval", "count")
    )
    if idle:  # zero where the server's platform does not support it
        assert idle + interval * count == 60
    assert settings.get("tcp_user_timeout", "0") in ("0", "60000")


def test_unknown_or_refused_settings_do_not_prevent_locking(
    project, monkeypatch, test_db_config, test_db_password
):
    settings = {"no_such_setting": "1", "tcp_keepalives_idle": "not-a-number"}
    monkeypatch.setattr("igra.adapter.postgres._LOCK_SESSION_SETTINGS", settings)
    with (
        connect(test_db_config, test_db_password) as conn,
        database_lock(conn, exclusive=True) as lock,
    ):
        lock.require_held()


# --- Identity and permissions ------------------------------------------------


@pytest.fixture
def reader(private_server, tmp_path, monkeypatch):
    """A role that can only connect to the target and read it."""
    monkeypatch.chdir(tmp_path)
    with private_server.admin_connection() as conn:
        conn.execute("CREATE ROLE igra_reader LOGIN PASSWORD 'reader'")
        conn.execute("REVOKE CONNECT ON DATABASE postgres FROM PUBLIC")
    owner = database_config(private_server)
    with connect(owner, TEST_PASSWORD) as conn:
        conn.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO igra_reader")
        conn.execute("GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO igra_reader")
        conn.commit()
    yield owner.model_copy(update={"user": "igra_reader"})
    with connect(owner, TEST_PASSWORD) as conn:
        conn.execute("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM igra_reader")
        conn.execute("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM igra_reader")
        conn.commit()
    with private_server.admin_connection() as conn:
        conn.execute("GRANT CONNECT ON DATABASE postgres TO PUBLIC")
        conn.execute("DROP ROLE igra_reader")


def test_create_needs_no_access_beyond_reading_the_target(reader):
    with connect(reader, "reader") as conn:
        create_snapshot("new", reader, "reader", conn)
    assert list_snapshot_names() == ["new"]


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_lock_is_shared_by_every_role_and_host_name(private_server, reader, host):
    owner = database_config(private_server).model_copy(update={"host": host})
    with (
        connect(reader, "reader") as first,
        connect(owner, TEST_PASSWORD) as second,
        database_lock(first, exclusive=False),
    ):
        with pytest.raises(LockError), database_lock(second, exclusive=True):
            pass
        with database_lock(second, exclusive=False):
            pass


@pytest.mark.parametrize(
    ("limit", "undo"),
    [
        (
            f"REVOKE CONNECT ON DATABASE {TEST_DBNAME} FROM PUBLIC, igra_dev",
            f"GRANT CONNECT ON DATABASE {TEST_DBNAME} TO PUBLIC, igra_dev",
        ),
        (
            f"ALTER DATABASE {TEST_DBNAME} CONNECTION LIMIT 0",
            f"ALTER DATABASE {TEST_DBNAME} CONNECTION LIMIT -1",
        ),
    ],
    ids=["no-connect-permission", "no-free-connection"],
)
def test_restore_needs_a_connection_to_the_target(
    private_server, tmp_path, monkeypatch, limit, undo
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("IGRA_DB_PASSWORD", TEST_PASSWORD)
    config: DatabaseConfig = database_config(private_server)
    save_config(IgraConfig(database=config))
    with connect(config, TEST_PASSWORD) as conn:
        create_snapshot("base", config, TEST_PASSWORD, conn)
    maintenance = config.model_copy(update={"dbname": "postgres"})
    before = databases(maintenance, TEST_PASSWORD)
    with private_server.admin_connection() as conn:
        conn.execute(limit)
    try:
        result = runner.invoke(app, ["snapshot", "restore", "base", "--yes"])
    finally:
        with private_server.admin_connection() as conn:
            conn.execute(undo)
    assert result.exit_code == 3, result.output
    assert "Could not connect" in result.output
    assert databases(maintenance, TEST_PASSWORD) == before


# --- The lock file -------------------------------------------------------------

LOCKING_COMMANDS = {
    "create": ["create", "new"],
    "delete": ["delete", "base", "--yes"],
    "restore": ["restore", "base", "--yes"],
    "diff": ["diff", "base", "base"],
}


@pytest.mark.parametrize("dangling", [False, True], ids=["link", "dangling-link"])
@pytest.mark.parametrize("command", LOCKING_COMMANDS)
def test_linked_lock_file_is_refused(project, tmp_path_factory, command, dangling):
    target = tmp_path_factory.mktemp("victim") / "file"
    if not dangling:
        target.write_text("precious")
    (project / ".igra" / "lock").unlink()
    (project / ".igra" / "lock").symlink_to(target)
    result = runner.invoke(app, ["snapshot", *LOCKING_COMMANDS[command]])
    assert result.exit_code == 2, result.output
    assert "symbolic link" in result.output
    assert target.exists() is not dangling
    assert dangling or target.read_text() == "precious"
    assert list_snapshot_names() == ["base"]


def test_hard_linked_lock_file_keeps_its_content(project, tmp_path_factory):
    victim = tmp_path_factory.mktemp("victim") / "file"
    victim.write_text("precious")
    (project / ".igra" / "lock").unlink()
    (project / ".igra" / "lock").hardlink_to(victim)
    for command in ("diff", "create", "delete"):
        assert runner.invoke(app, ["snapshot", *LOCKING_COMMANDS[command]]).exit_code == 0
    assert victim.read_text() == "precious"


def test_named_pipe_as_lock_file_is_refused_without_hanging(project):
    (project / ".igra" / "lock").unlink()
    os.mkfifo(project / ".igra" / "lock")
    with pytest.raises(UnsafePathError, match="regular file"), project_lock(exclusive=True):
        pass


@pytest.mark.parametrize("recreated", [False, True])
def test_lock_file_replaced_while_it_was_being_locked_is_refused(project, monkeypatch, recreated):
    real = igra.locks.fcntl.flock

    def replace_then_lock(*args):
        (project / ".igra" / "lock").rename(project / "old-lock")
        if recreated:
            (project / ".igra" / "lock").touch()
        return real(*args)

    monkeypatch.setattr(igra.locks.fcntl, "flock", replace_then_lock)
    with pytest.raises(LockError, match="replaced"), project_lock(exclusive=True):
        pass


def test_filesystem_without_locks_is_reported(project, monkeypatch):
    def unsupported(*args):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(igra.locks.fcntl, "flock", unsupported)
    result = runner.invoke(app, ["snapshot", "create", "new"])
    assert result.exit_code == 1
    assert "Could not lock" in result.output
    assert list_snapshot_names() == ["base"]


def test_operations_never_delete_or_write_the_lock_file(project):
    before = (project / ".igra" / "lock").stat()
    assert runner.invoke(app, ["snapshot", "create", "new"]).exit_code == 0
    assert runner.invoke(app, ["snapshot", "delete", "new", "--yes"]).exit_code == 0
    after = (project / ".igra" / "lock").stat()
    assert (after.st_ino, after.st_size) == (before.st_ino, 0)
