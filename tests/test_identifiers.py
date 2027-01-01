"""Names and passwords with special characters, per remediation ticket 2.6."""

from __future__ import annotations

import pytest
from psycopg import sql
from typer.testing import CliRunner

import igra.restore
from igra.adapter.postgres import connect
from igra.cli import app
from igra.config import IgraConfig, save_config
from tests.pg_server import TEST_PASSWORD, database_config

runner = CliRunner()

PASSWORD = r"""sp ace 'quote' "double" \back\ host=elsewhere é%s"""
DATABASE_NAMES = [
    "d" * 63,
    "é" * 31,
    'quo"te \'single\' %s',
    "dbname=postgres",
    "-Fp",
    "postgresql://localhost/postgres",
]


@pytest.fixture
def server(private_server, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("IGRA_DB_PASSWORD", PASSWORD)
    alter = sql.SQL("ALTER ROLE igra_dev PASSWORD {}")
    with private_server.admin_connection() as conn:
        conn.execute(alter.format(PASSWORD))
    yield private_server
    with private_server.admin_connection() as conn:
        conn.execute(alter.format(TEST_PASSWORD))


@pytest.mark.parametrize("dbname", DATABASE_NAMES)
def test_create_and_restore(server, dbname):
    config = database_config(server).model_copy(update={"dbname": dbname})
    name = sql.Identifier(dbname)
    with server.admin_connection() as conn:
        conn.autocommit = True
        conn.execute(sql.SQL("CREATE DATABASE {} OWNER igra_dev").format(name))
        before = {row[0] for row in conn.execute("SELECT datname FROM pg_database")}
    save_config(IgraConfig(database=config))
    try:
        with connect(config, PASSWORD) as conn:
            conn.execute('CREATE SCHEMA "sch""ema %s"')
            conn.execute('CREATE TABLE "sch""ema %s"."ta""ble; %s" AS SELECT 1 AS n')
            conn.commit()
        result = runner.invoke(app, ["snapshot", "create", "base"])
        assert result.exit_code == 0, result.output
        with connect(config, PASSWORD) as conn:
            conn.execute('DELETE FROM "sch""ema %s"."ta""ble; %s"')
            conn.commit()
        for _ in range(2):  # in quick succession, often within the same second
            result = runner.invoke(app, ["snapshot", "restore", "base", "--yes"])
            assert result.exit_code == 0, result.output
        with connect(config, PASSWORD) as conn:
            rows = conn.execute('SELECT n FROM "sch""ema %s"."ta""ble; %s"').fetchall()
        assert rows == [(1,)]
    finally:
        with server.admin_connection() as conn:
            conn.autocommit = True
            now = {row[0] for row in conn.execute("SELECT datname FROM pg_database")}
            previous = now - before
            for other in previous | {dbname}:
                conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(other)))
    assert len(previous) == 2
    assert all("_prev_" in other for other in previous)


@pytest.mark.parametrize("dbname", ["app", *DATABASE_NAMES])
def test_previous_names_are_unique_and_fit(dbname):
    names = {igra.restore._prev_db_name(dbname) for _ in range(50)}
    assert len(names) == 50
    for name in names:
        assert len(name.encode()) <= 63
        assert name.startswith(dbname[:15])


def test_wrong_password_is_not_shown(server, monkeypatch):
    save_config(IgraConfig(database=database_config(server)))
    monkeypatch.setenv("IGRA_DB_PASSWORD", "wrong 'sEcReT")
    for command in (["status"], ["snapshot", "create", "base"]):
        result = runner.invoke(app, command)
        assert result.exit_code == 3, result.output
        assert "sEcReT" not in result.output
