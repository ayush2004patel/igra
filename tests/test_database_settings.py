"""A restore keeps the target's settings and access rules (ARCHITECTURE.md 10.2)."""

from __future__ import annotations

import pytest
from typer.testing import CliRunner

import igra.adapter.postgres as adapter
from igra.adapter.postgres import connect
from igra.cli import app
from igra.config import IgraConfig, save_config
from tests.pg_server import TEST_PASSWORD, database_config

runner = CliRunner()

STATE = """
    SELECT d.oid::int, pg_get_userbyid(datdba), datconnlimit, pg_encoding_to_char(encoding),
        datcollate, datctype, dattablespace, shobj_description(d.oid, 'pg_database'),
        (SELECT array_agg(a::text ORDER BY a::text) FROM unnest(datacl) a),
        (SELECT array_agg(s ORDER BY s) FROM (
            SELECT setrole::text || ':' || unnest(setconfig) AS s
            FROM pg_db_role_setting WHERE setdatabase = d.oid) each_setting),
        has_database_privilege('public', d.oid, 'CONNECT')
    FROM pg_database d WHERE datname = 'kept'
"""


@pytest.fixture
def server(private_server, tmp_path, monkeypatch):
    """A server with a database 'kept'; yields a function that runs admin SQL."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("IGRA_DB_PASSWORD", TEST_PASSWORD)

    def execute(*statements: str):
        with private_server.admin_connection() as conn:
            conn.autocommit = True
            for statement in statements:
                cursor = conn.execute(statement)
            return cursor.fetchall() if cursor.description else None

    config = database_config(private_server).model_copy(update={"dbname": "kept"})
    execute("CREATE ROLE reader", 'CREATE ROLE "odd ""role"', "CREATE ROLE owners")
    execute("GRANT owners TO igra_dev")
    save_config(IgraConfig(database=config))
    execute.config = config
    execute.admin_password = private_server.admin_password
    yield execute
    for (name,) in execute("SELECT datname FROM pg_database WHERE datname LIKE 'kept%'"):
        execute(f'DROP DATABASE "{name}" WITH (FORCE)')
    execute('DROP ROLE reader, "odd ""role", owners')


def snapshot_and_restore(server):
    with connect(server.config, TEST_PASSWORD) as conn:
        conn.execute("SET default_transaction_read_only = off")
        conn.commit()
        conn.execute("CREATE TABLE public.t AS SELECT 'é' AS x")
        conn.commit()
    result = runner.invoke(app, ["snapshot", "create", "base"])
    assert result.exit_code == 0, result.output
    return lambda: runner.invoke(app, ["snapshot", "restore", "base", "--yes"])


def assert_kept(server, restore) -> None:
    before = server(STATE)[0]
    result = restore()
    after = server(STATE)[0]
    assert result.exit_code == 0, result.output
    assert after[0] != before[0]
    assert after[1:] == before[1:]


def test_untouched_defaults_stay_defaults(server):
    server("CREATE DATABASE kept OWNER igra_dev")
    assert_kept(server, snapshot_and_restore(server))
    assert server("SELECT datacl FROM pg_database WHERE datname = 'kept'") == [(None,)]


def test_everything_is_kept(server):
    server(
        "CREATE DATABASE kept OWNER igra_dev TEMPLATE template0 ENCODING 'LATIN1' LOCALE 'C'",
        "REVOKE ALL ON DATABASE kept FROM PUBLIC",
        'GRANT CONNECT ON DATABASE kept TO reader, "odd ""role"',
        "GRANT TEMPORARY ON DATABASE kept TO reader WITH GRANT OPTION",
        "ALTER DATABASE kept CONNECTION LIMIT 42",
        "COMMENT ON DATABASE kept IS 'it''s %s {} kept'",
        "ALTER DATABASE kept SET default_transaction_read_only = on",
        "ALTER DATABASE kept SET statement_timeout = '7s'",
        """ALTER DATABASE kept SET search_path = "$user", 'A, "b"', public""",
        "ALTER DATABASE kept SET datestyle = 'ISO, DMY'",
        "ALTER ROLE igra_dev IN DATABASE kept SET work_mem = '5MB'",
        "ALTER ROLE igra_dev IN DATABASE kept SET search_path = ''",
    )
    restore = snapshot_and_restore(server)
    assert_kept(server, restore)
    assert_kept(server, restore)  # and a second time


def test_superuser_keeps_superuser_settings(server, monkeypatch):
    server(
        "CREATE DATABASE kept OWNER igra_dev",
        "REVOKE CONNECT ON DATABASE kept FROM PUBLIC",
        "ALTER DATABASE kept SET log_statement = 'all'",
        "ALTER DATABASE kept SET my.setting = 'a=b, ''c'''",
    )
    restore = snapshot_and_restore(server)
    admin = server.config.model_copy(update={"user": "igra_harness_admin"})
    monkeypatch.setattr("igra.cli.load_config", lambda: IgraConfig(database=admin))
    monkeypatch.setenv("IGRA_DB_PASSWORD", server.admin_password)
    assert_kept(server, restore)


def test_other_owner_is_kept(server):
    """The connecting role is only a member of the owning role."""
    server(
        "CREATE DATABASE kept OWNER owners",
        "REVOKE ALL ON DATABASE kept FROM PUBLIC",
        "GRANT CREATE ON DATABASE kept TO reader",
        "ALTER ROLE owners CREATEDB",
        "GRANT CREATE ON SCHEMA public TO PUBLIC",
    )
    assert_kept(server, snapshot_and_restore(server))


def test_setting_the_role_may_not_apply_stops_the_restore(server):
    server(
        "CREATE DATABASE kept OWNER igra_dev",
        "ALTER DATABASE kept SET log_statement = 'all'",  # superusers only
    )
    restore = snapshot_and_restore(server)
    before = server(STATE)
    result = restore()
    assert result.exit_code == 1
    assert "untouched" in result.output
    assert "log_statement" in result.output
    assert server(STATE) == before
    assert server("SELECT 1 FROM pg_database WHERE datname ~ 'scratch|prev'") == []


def test_access_revoked_while_the_swap_waits_is_noticed(server, monkeypatch):
    server("CREATE DATABASE kept OWNER igra_dev")
    restore = snapshot_and_restore(server)
    real = adapter._copy_settings

    def copy_then_revoke(*args):
        real(*args)
        server("REVOKE CONNECT ON DATABASE kept FROM PUBLIC")

    monkeypatch.setattr(adapter, "_copy_settings", copy_then_revoke)
    result = restore()
    assert result.exit_code == 1, result.output
    assert server(STATE)[0][-1] is False
