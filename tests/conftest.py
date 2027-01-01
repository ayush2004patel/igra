"""Shared pytest fixtures: a verified, disposable PostgreSQL server.

Per TESTING.md section 3: tests never use a developer's real server.
See tests/pg_server.py for how the server is created and verified.
"""

from __future__ import annotations

import os

import pytest
from typer.testing import CliRunner

from igra.cli import app
from igra.config import DatabaseConfig
from tests.pg_server import (
    TEST_DBNAME,
    TEST_PASSWORD,
    TEST_USER,
    UnsafeServerError,
    database_config,
    disposable_server,
    find_server_bindir,
)


def pytest_configure() -> None:
    # libpq reads PG* variables, and PGHOSTADDR overrides even an explicit
    # host. Drop them so nothing can redirect a test to another server.
    for name in list(os.environ):
        if name.startswith("PG") or name == "IGRA_DB_PASSWORD":
            del os.environ[name]


@pytest.fixture(scope="session")
def _session_server():
    try:
        with disposable_server() as server:
            yield server
    except UnsafeServerError as exc:
        pytest.fail(str(exc), pytrace=False)


@pytest.fixture
def pg_server(_session_server):
    """The disposable server, with its identity re-verified for every test."""
    try:
        _session_server.verify()
    except UnsafeServerError as exc:
        pytest.fail(str(exc), pytrace=False)
    return _session_server


@pytest.fixture(scope="module")
def private_server():
    """A separate private cluster, for tests that change server-wide state."""
    try:
        find_server_bindir()
    except UnsafeServerError as exc:
        pytest.skip(str(exc))
    with disposable_server({}) as server:
        yield server


@pytest.fixture
def test_db_config(pg_server) -> DatabaseConfig:
    return database_config(pg_server)


@pytest.fixture
def test_db_password() -> str:
    return TEST_PASSWORD


@pytest.fixture
def igra_project(pg_server, tmp_path, monkeypatch):
    """A fresh project directory, initialized against the disposable server."""
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(
        app,
        [
            "init",
            "--host", pg_server.host,
            "--port", str(pg_server.port),
            "--dbname", TEST_DBNAME,
            "--user", TEST_USER,
        ],
    )
    assert result.exit_code == 0, result.output
    return tmp_path
