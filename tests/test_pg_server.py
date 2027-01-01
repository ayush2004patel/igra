"""Guard tests: the suite must refuse any server not proven disposable."""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from tests import pg_server as harness
from tests.pg_server import (
    ENV_HOST,
    ENV_PORT,
    ENV_TOKEN,
    MARKER_PREFIX,
    MarkedServer,
    PrivateServer,
    UnsafeServerError,
    disposable_server,
    marked_server_from_env,
)

TOKEN = "0123456789abcdef"


@pytest.fixture(scope="module")
def private_server():
    """A separate private cluster, so these tests never alter the suite's server."""
    try:
        harness.find_server_bindir()
    except UnsafeServerError as exc:
        pytest.skip(str(exc))
    with disposable_server({}) as server:
        yield server


@pytest.fixture
def unmarked(private_server):
    """The private server, seen as if it were somebody's existing server."""
    yield MarkedServer(private_server.host, private_server.port, TOKEN)
    _set_marker(private_server, None)


def _set_marker(server: PrivateServer, marker: str | None) -> None:
    value = "NULL" if marker is None else f"'{marker}'"
    with server.admin_connection() as conn:
        conn.execute(f"COMMENT ON DATABASE postgres IS {value}")


def _env(server: MarkedServer) -> dict[str, str]:
    return {ENV_HOST: server.host, ENV_PORT: str(server.port), ENV_TOKEN: server.token}


def test_unmarked_server_is_refused_before_any_change(unmarked, monkeypatch):
    def must_not_run(server):
        raise AssertionError("an unverified server was modified")

    monkeypatch.setattr(harness, "_seed", must_not_run)
    with pytest.raises(UnsafeServerError, match="disposable marker"), disposable_server(_env(unmarked)):
        pass


def test_wrong_token_is_refused(unmarked, private_server):
    _set_marker(private_server, MARKER_PREFIX + "another-token-entirely")
    with pytest.raises(UnsafeServerError, match="disposable marker"):
        unmarked.verify()


def test_matching_marker_is_accepted(unmarked, private_server):
    _set_marker(private_server, MARKER_PREFIX + TOKEN)
    with disposable_server(_env(unmarked)) as server:
        assert server == unmarked


def test_marked_server_holding_other_databases_is_refused(unmarked, private_server):
    _set_marker(private_server, MARKER_PREFIX + TOKEN)
    with private_server.admin_connection() as conn:
        conn.autocommit = True
        conn.execute("CREATE DATABASE somebodys_real_data")
        try:
            with pytest.raises(UnsafeServerError, match="somebodys_real_data"), disposable_server(_env(unmarked)):
                pass
        finally:
            conn.execute("DROP DATABASE somebodys_real_data")


def test_private_server_with_another_data_directory_is_refused(private_server, tmp_path):
    with pytest.raises(UnsafeServerError, match="not the one this test session started"):
        replace(private_server, data_dir=tmp_path).verify()


def test_unreachable_server_is_refused():
    with pytest.raises(UnsafeServerError, match="Could not verify"):
        MarkedServer("127.0.0.1", harness._free_port(), TOKEN).verify()


def test_no_settings_means_no_existing_server():
    assert marked_server_from_env({}) is None


@pytest.mark.parametrize("missing", [ENV_HOST, ENV_PORT, ENV_TOKEN])
def test_incomplete_settings_are_refused(missing):
    env = {ENV_HOST: "127.0.0.1", ENV_PORT: "5432", ENV_TOKEN: TOKEN}
    del env[missing]
    with pytest.raises(UnsafeServerError, match=missing):
        marked_server_from_env(env)


@pytest.mark.parametrize(("name", "value"), [(ENV_TOKEN, "short"), (ENV_PORT, "abc")])
def test_invalid_settings_are_refused(name, value):
    env = {ENV_HOST: "127.0.0.1", ENV_PORT: "5432", ENV_TOKEN: TOKEN, name: value}
    with pytest.raises(UnsafeServerError, match=name):
        marked_server_from_env(env)


def test_missing_server_binaries_give_a_clear_error(monkeypatch):
    monkeypatch.setattr(harness.shutil, "which", lambda name: None)
    monkeypatch.setattr(Path, "glob", lambda self, pattern: iter(()))
    with pytest.raises(UnsafeServerError, match="No disposable PostgreSQL server"), disposable_server({}):
        pass


def test_private_cluster_is_removed_afterwards(private_server):
    with disposable_server({}) as server:
        assert server.data_dir.is_dir()
        assert server.port != private_server.port
    assert not server.data_dir.parent.exists()
    with pytest.raises(UnsafeServerError):
        server.verify()


def test_libpq_environment_is_cleared():
    assert [name for name in os.environ if name.startswith("PG")] == []
