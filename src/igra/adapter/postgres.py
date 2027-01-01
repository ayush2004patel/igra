"""PostgreSQL adapter: the only component that talks to PostgreSQL directly.

Per ARCHITECTURE.md section 12, the State Engine (and higher layers) must
never construct SQL or call psycopg directly - everything goes through here.
"""

from __future__ import annotations

import csv
import os
import subprocess
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo

from igra.config import DatabaseConfig
from igra.files import open_binary
from igra.locks import LockError

# Advisory locks are local to one database, so this constant is enough: the
# lock is taken inside the target database and identifies it by itself,
# however the connection was made. The value is "IGRA" in ASCII.
_LOCK_KEY = 0x49475241

# A lock must outlive idle periods, and be released about 60 seconds after
# the network is lost: keepalives cover an idle connection (30 + 3 x 10 s),
# tcp_user_timeout one with unacknowledged data. Settings that the server
# does not have or cannot apply are skipped.
_LOCK_SESSION_SETTINGS = {
    "idle_session_timeout": "0",
    "idle_in_transaction_session_timeout": "0",
    "tcp_keepalives_idle": "30",
    "tcp_keepalives_interval": "10",
    "tcp_keepalives_count": "3",
    "tcp_user_timeout": "60000",
}

# The client side of the same rule: IGRA stops waiting for a lost server.
_CONNECTION_SETTINGS = {
    "keepalives_idle": 30,
    "keepalives_interval": 10,
    "keepalives_count": 3,
    "tcp_user_timeout": 60000,
}

# How long to look for the outcome of a swap whose commit was not confirmed.
_COMMIT_CHECK_SECONDS = 30.0

MAINTENANCE_DBNAME = "postgres"


class ConnectionError_(Exception):
    """Raised when IGRA cannot connect to the configured database."""


class DumpError(Exception):
    """Raised when pg_dump fails or produces no usable output."""


@dataclass
class TableRowCount:
    schema_name: str
    table_name: str
    row_count: int


def _maintenance(config: DatabaseConfig) -> DatabaseConfig:
    """The same server, through a database that is neither target nor scratch."""
    return config.model_copy(update={"dbname": MAINTENANCE_DBNAME})


def _client_target(config: DatabaseConfig, dbname: str) -> str:
    """Connection string for pg_dump and pg_restore, without the password.

    A bare database name would be misread if it contains '=' or starts
    with '-', so it is always passed as a quoted parameter.
    """
    return make_conninfo(host=config.host, port=config.port, user=config.user, dbname=dbname)


@contextmanager
def connect(config: DatabaseConfig, password: str) -> Iterator[psycopg.Connection]:
    """Open a connection to the configured PostgreSQL database.

    Raises ConnectionError_ with a clear message on failure - never lets
    a raw psycopg exception leak past this boundary.
    """
    try:
        conn = psycopg.connect(
            host=config.host,
            port=config.port,
            dbname=config.dbname,
            user=config.user,
            password=password,
            **_CONNECTION_SETTINGS,
        )
    except psycopg.Error as exc:
        raise ConnectionError_(
            f"Could not connect to PostgreSQL at {config.host}:{config.port}/"
            f"{config.dbname} as user '{config.user}': {exc}"
        ) from exc
    try:
        yield conn
    finally:
        conn.close()


class DatabaseLock:
    """A held database lock. It lasts exactly as long as its session."""

    def __init__(self, conn: psycopg.Connection, mode: str) -> None:
        self._conn = conn
        self._mode = mode

    def require_held(self) -> None:
        """Raise LockError unless this session still holds the lock.

        A session cannot lose the lock and get it back unnoticed, so success
        means that it was held without interruption since it was taken.
        """
        try:
            with self._conn.transaction():
                row = self._conn.execute(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' "
                    "AND pid = pg_backend_pid() AND classid = 0 AND objid = %s "
                    "AND objsubid = 1 AND mode = %s AND granted",
                    (_LOCK_KEY, self._mode),
                ).fetchone()
        except psycopg.Error as exc:
            raise LockError(f"The lock on the database was lost: {exc}") from exc
        if row is None or row[0] == 0:
            raise LockError("The lock on the database was lost.")

    def hand_over(self, rename_pid: int, rename_ended: Callable[[], bool]) -> None:
        """Pass protection of the target to the session that is renaming it.

        Per ARCHITECTURE.md section 10.1. That session's rename first takes
        PostgreSQL's own lock on the database, which keeps new sessions out,
        and then waits for the existing ones to end. This session ends all
        the others and confirms its lock once it is the only one left. Only
        then does it close, which is what lets the rename proceed.
        """
        while not self._is_locked_by(rename_pid):
            if rename_ended():
                raise LockError("The target database could not be locked for the swap.")
            time.sleep(0.01)
        self.require_held()
        while self._terminate_other_sessions():
            if rename_ended():
                raise LockError("Other sessions did not leave the target database.")
            time.sleep(0.02)
        self.require_held()
        self._conn.close()

    def _is_locked_by(self, pid: int) -> bool:
        rows = self._query(
            "SELECT 1 FROM pg_locks WHERE locktype = 'object' AND granted "
            "AND classid = 'pg_database'::regclass AND mode = 'AccessExclusiveLock' "
            "AND objid = (SELECT oid FROM pg_database WHERE datname = current_database()) "
            "AND pid = %s",
            (pid,),
        )
        return bool(rows)

    def _terminate_other_sessions(self) -> bool:
        """Ask every other session on this database to end; whether any was left.

        Autovacuum has no user and cannot be terminated by ordinary roles;
        the waiting rename cancels it by itself.
        """
        rows = self._query(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datid = (SELECT oid FROM pg_database WHERE datname = current_database()) "
            "AND pid <> pg_backend_pid() AND usesysid IS NOT NULL",
        )
        return bool(rows)

    def _query(self, query: str, params: tuple[object, ...] = ()) -> list[tuple]:
        try:
            with self._conn.transaction():
                return self._conn.execute(query, params).fetchall()
        except psycopg.OperationalError as exc:
            raise LockError(f"The lock on the database was lost: {exc}") from exc


@contextmanager
def database_lock(conn: psycopg.Connection, *, exclusive: bool) -> Iterator[DatabaseLock]:
    """Hold IGRA's lock on the database conn is connected to, or raise LockError.

    Captures share it; a restore needs it exclusively. Needs no privilege
    beyond being connected. conn must be a direct connection, not one
    multiplexed by a transaction-pooling proxy.
    """
    suffix = "" if exclusive else "_shared"
    try:
        _prepare_lock_session(conn)
        with conn.transaction():
            row = conn.execute(f"SELECT pg_try_advisory_lock{suffix}(%s)", (_LOCK_KEY,)).fetchone()
    except psycopg.Error as exc:
        raise LockError(f"Could not lock the database: {exc}") from exc
    if row is None or not row[0]:
        raise LockError(
            f"Another IGRA operation is using database '{conn.info.dbname}'. "
            "Try again when it finishes."
        )
    try:
        yield DatabaseLock(conn, "ExclusiveLock" if exclusive else "ShareLock")
    finally:
        # If this fails the session is gone, and the lock with it.
        with suppress(psycopg.Error):
            if conn.info.transaction_status == psycopg.pq.TransactionStatus.INERROR:
                conn.rollback()
            with conn.transaction():
                conn.execute(f"SELECT pg_advisory_unlock{suffix}(%s)", (_LOCK_KEY,))


def _prepare_lock_session(conn: psycopg.Connection) -> None:
    for name, value in _LOCK_SESSION_SETTINGS.items():
        with suppress(psycopg.Error), conn.transaction():
            conn.execute(
                "SELECT set_config(name, %s, false) FROM pg_settings WHERE name = %s",
                (value, name),
            )


def get_server_version(conn: psycopg.Connection) -> str:
    """Return the connected server's PostgreSQL version string."""
    with conn.cursor() as cur:
        cur.execute("SHOW server_version;")
        row = cur.fetchone()
        return row[0] if row else "unknown"


def list_user_tables(conn: psycopg.Connection) -> list[tuple[str, str]]:
    """Return (schema_name, table_name) for all user tables.

    Excludes PostgreSQL's own internal schemas (pg_catalog, information_schema).
    """
    query = """
        SELECT table_schema, table_name
        FROM information_schema.tables
        WHERE table_type = 'BASE TABLE'
          AND table_schema NOT IN ('pg_catalog', 'information_schema')
        ORDER BY table_schema, table_name;
    """
    with conn.cursor() as cur:
        cur.execute(query)
        return [(row[0], row[1]) for row in cur.fetchall()]


def get_table_row_counts(conn: psycopg.Connection) -> list[TableRowCount]:
    """Return row counts for every user table.

    Uses a direct COUNT(*) per table - accurate but not instant on very
    large tables. Acceptable for MVP dev/test database sizes (ARCHITECTURE
    section 16 limitation).
    """
    results: list[TableRowCount] = []
    tables = list_user_tables(conn)
    with conn.cursor() as cur:
        for schema_name, table_name in tables:
            cur.execute(
                sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(schema_name, table_name))
            )
            row = cur.fetchone()
            count = row[0] if row else 0
            results.append(
                TableRowCount(
                    schema_name=schema_name, table_name=table_name, row_count=count
                )
            )
    return results


# The catalogs that describe the schema. Rows of temporary objects, which
# sessions create all the time, are left out, and so is the storage of
# materialized views and indexes, which a refresh replaces.
_NOT_TEMPORARY = (
    "NOT IN (SELECT oid FROM pg_namespace WHERE nspname ~ '^pg_(toast_)?temp_')"
)
_RELATIONS = f"(SELECT oid FROM pg_class WHERE relnamespace {_NOT_TEMPORARY} AND relkind <> 't')"
_SCHEMA_CATALOGS = {
    "pg_class": f"relkind NOT IN ('t', 'i', 'I', 'm') AND relnamespace {_NOT_TEMPORARY}",
    "pg_attribute": f"attrelid IN {_RELATIONS}",
    "pg_attrdef": f"adrelid IN {_RELATIONS}",
    "pg_index": f"indrelid IN {_RELATIONS}",
    "pg_rewrite": f"ev_class IN {_RELATIONS}",
    "pg_trigger": f"tgrelid IN {_RELATIONS}",
    "pg_policy": f"polrelid IN {_RELATIONS}",
    "pg_inherits": f"inhrelid IN {_RELATIONS}",
    "pg_constraint": f"connamespace {_NOT_TEMPORARY}",
    "pg_type": f"typnamespace {_NOT_TEMPORARY}",
    "pg_proc": f"pronamespace {_NOT_TEMPORARY}",
    "pg_namespace": f"oid {_NOT_TEMPORARY}",
} | dict.fromkeys(
    (
        "pg_aggregate", "pg_cast", "pg_collation", "pg_default_acl", "pg_enum",
        "pg_event_trigger", "pg_extension", "pg_operator", "pg_statistic_ext",
    ),
    "true",
)  # fmt: skip


def _schema_version(conn: psycopg.Connection) -> list[tuple]:
    """A value that changes whenever the schema does.

    Every change to a catalog writes rows with a newer transaction ID, so
    the number of rows and the sum of their IDs cannot both stay the same.
    """
    query = " UNION ALL ".join(
        f"SELECT '{name}', count(*), sum(xmin::text::bigint) FROM {name} WHERE {condition}"
        for name, condition in _SCHEMA_CATALOGS.items()
    )
    return sorted(conn.execute(query).fetchall())


@contextmanager
def consistent_view(
    conn: psycopg.Connection, config: DatabaseConfig, password: str
) -> Iterator[str]:
    """Freeze what conn sees, and yield the snapshot ID that shares it with pg_dump.

    Per ARCHITECTURE.md section 7.1. Writes by others continue. Raises
    DumpError, at the start or at the end, if the schema changed meanwhile.
    """
    changed = "The database schema changed during the capture. Try again."
    try:
        with conn.transaction():
            tables = list_user_tables(conn)
        with conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            conn.execute("SET LOCAL lock_timeout = '10s'")
            conn.execute("SET LOCAL statement_timeout = 0")
            # Before the first query, which is what fixes the view: a table
            # truncated or rewritten after that would look empty.
            for table in tables:
                conn.execute(
                    sql.SQL("LOCK TABLE {} IN ACCESS SHARE MODE").format(sql.Identifier(*table))
                )
            row = conn.execute("SELECT pg_export_snapshot()").fetchone()
            assert row is not None
            if list_user_tables(conn) != tables:
                raise DumpError(changed)
            before = _schema_version(conn)
            yield row[0]
            # Seen from a new connection, since this one's view is frozen.
            with connect(config, password) as other:
                if _schema_version(other) != before:
                    raise DumpError(changed)
    except psycopg.errors.LockNotAvailable as exc:
        raise DumpError(f"A table is locked by another session: {exc}") from exc
    except (psycopg.errors.UndefinedTable, psycopg.errors.InvalidSchemaName) as exc:
        raise DumpError(changed) from exc
    except (psycopg.Error, ConnectionError_) as exc:
        raise DumpError(str(exc)) from exc


def get_pg_dump_version() -> str:
    """Return the version string of the pg_dump binary on PATH."""
    try:
        result = subprocess.run(
            ["pg_dump", "--version"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        raise DumpError(f"Could not determine pg_dump version: {exc}") from exc
    return result.stdout.strip()


def dump_database(
    config: DatabaseConfig,
    password: str,
    output_path: Path | BinaryIO,
    snapshot_id: str | None = None,
) -> None:
    """Run `pg_dump -Fc` against the configured database, writing to output_path.

    With snapshot_id, from consistent_view, it dumps exactly that view.

    Per ARCHITECTURE.md section 6: custom format (-Fc), not plain SQL.
    Per ARCHITECTURE.md section 13: on failure, the caller is responsible
    for discarding any partial file - this function does not delete
    output_path itself on failure, so capture.py (Step 10) can inspect
    or clean up as needed.

    Password is passed via the PGPASSWORD environment variable for this
    subprocess call only - never via a command-line argument (which
    would be visible in process listings), and never written to disk.
    """
    env = os.environ.copy()
    env["PGPASSWORD"] = password

    cmd = [
        "pg_dump",
        "-Fc",
        "-d", _client_target(config, config.dbname),
        # A schema change can wait for consistent_view's locks while pg_dump
        # waits behind it; only a time limit ends that.
        "--lock-wait-timeout=10s",
    ]
    if snapshot_id is not None:
        cmd.append(f"--snapshot={snapshot_id}")

    try:
        with open_binary(output_path, "wb") as output:
            result = subprocess.run(
                cmd,
                env=env,
                stdout=output,
                stderr=subprocess.PIPE,
                text=True,
                check=False,
            )
            dump_size = os.fstat(output.fileno()).st_size
    except FileNotFoundError as exc:
        raise DumpError(
            "pg_dump was not found on PATH. Is PostgreSQL client tools installed?"
        ) from exc

    if result.returncode != 0:
        raise DumpError(
            f"pg_dump failed (exit code {result.returncode}): {result.stderr.strip()}"
        )

    if dump_size == 0:
        raise DumpError("pg_dump reported success but produced no output")



class RestoreError(Exception):
    """Raised when a restore step fails. The target database is unchanged."""


class SwapUnknownError(Exception):
    """The swap's commit was not confirmed and its outcome could not be verified."""


def create_database(
    config: DatabaseConfig, password: str, new_dbname: str
) -> None:
    """Create a new, empty database like config.dbname on the same server.

    Used to create the scratch database for restore (ARCHITECTURE.md
    section 10). It gets the encoding, locale and tablespace of
    config.dbname, which cannot be changed later. Connects to the server's default 'postgres' maintenance
    database to issue CREATE DATABASE, since you cannot create a database
    while connected to it.
    """
    try:
        with connect(_maintenance(config), password) as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(
                    sql.SQL("CREATE DATABASE {} TEMPLATE template0 {}").format(
                        sql.Identifier(new_dbname), _creation_options(conn, config.dbname)
                    )
                )
    except ConnectionError_ as exc:
        raise RestoreError(f"Could not create scratch database: {exc}") from exc
    except psycopg.Error as exc:
        raise RestoreError(f"Could not create scratch database: {exc}") from exc


def drop_database(
    config: DatabaseConfig, password: str, target_dbname: str
) -> None:
    """Drop a database, terminating any existing connections to it first.

    Used both to clean up a scratch database after a failed restore, and
    potentially for other cleanup paths.
    """
    try:
        with connect(_maintenance(config), password) as conn:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute("SET lock_timeout = '10s'")
                cur.execute(
                    """
                    SELECT pg_terminate_backend(pid)
                    FROM pg_stat_activity
                    WHERE datname = %s AND pid <> pg_backend_pid()
                      AND usesysid IS NOT NULL;
                    """,
                    (target_dbname,),
                )
                cur.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(target_dbname))
                )
    except ConnectionError_ as exc:
        raise RestoreError(f"Could not drop database '{target_dbname}': {exc}") from exc
    except psycopg.Error as exc:
        raise RestoreError(f"Could not drop database '{target_dbname}': {exc}") from exc


def _only_timeout_setting_failed(stderr: str) -> bool:
    """Whether pg_restore's single error was a setting the server lacks.

    pg_restore 17 and later always turns off transaction_timeout, which
    servers before 17 do not have, and so cannot need turned off.
    """
    lines = stderr.strip().splitlines()
    return (
        len(lines) == 3
        and lines[0].endswith('"transaction_timeout"')
        and lines[1].endswith("SET transaction_timeout = 0;")
        and lines[2].endswith(": 1")  # errors ignored on restore
    )


def restore_database(
    config: DatabaseConfig,
    password: str,
    target_dbname: str,
    dump_file: Path | BinaryIO,
) -> None:
    """Run `pg_restore` from dump_file into target_dbname.

    target_dbname must already exist and be empty (created via
    create_database). This does NOT touch config.dbname - the caller
    is responsible for directing this at a scratch database only.
    """
    env = os.environ.copy()
    env["PGPASSWORD"] = password

    cmd = [
        "pg_restore",
        "-d", _client_target(config, target_dbname),
    ]

    try:
        with open_binary(dump_file, "rb") as dump:
            result = subprocess.run(
                cmd,
                env=env,
                stdin=dump,
                capture_output=True,
                text=True,
                check=False,
            )
    except FileNotFoundError as exc:
        raise RestoreError(
            "pg_restore was not found on PATH. Is PostgreSQL client tools installed?"
        ) from exc

    if result.returncode != 0 and not _only_timeout_setting_failed(result.stderr):
        raise RestoreError(
            f"pg_restore failed (exit code {result.returncode}): {result.stderr.strip()}"
        )


def _creation_options(conn: psycopg.Connection, dbname: str) -> sql.Composable:
    """CREATE DATABASE options for the properties that are fixed at creation."""
    row = conn.execute(
        "SELECT to_jsonb(d), pg_encoding_to_char(d.encoding), "
        "CASE WHEN d.dattablespace <> t.dattablespace THEN s.spcname END "
        "FROM pg_database d JOIN pg_tablespace s ON s.oid = d.dattablespace, pg_database t "
        "WHERE d.datname = %s AND t.datname = 'template0'",
        (dbname,),
    ).fetchone()
    if row is None:
        raise RestoreError(f"Database '{dbname}' does not exist.")
    database, encoding, tablespace = row
    # The locale provider exists since PostgreSQL 15; its columns vary.
    provider = {"c": "libc", "i": "icu", "b": "builtin"}.get(database.get("datlocprovider"))
    locale = database.get("datlocale") or database.get("daticulocale")
    values = {
        "ENCODING": encoding,
        "LC_COLLATE": database["datcollate"],
        "LC_CTYPE": database["datctype"],
        "LOCALE_PROVIDER": provider,
        "ICU_LOCALE": locale if provider == "icu" else None,
        "ICU_RULES": database.get("daticurules"),
        "BUILTIN_LOCALE": locale if provider == "builtin" else None,
    }
    options = [
        sql.SQL("{} {}").format(sql.SQL(name), sql.Literal(value))
        for name, value in values.items()
        if value is not None
    ]
    if tablespace is not None:  # naming even the default one needs a privilege
        options.append(sql.SQL("TABLESPACE {}").format(sql.Identifier(tablespace)))
    return sql.SQL(" ").join(options)


# Settings whose stored value is a list of quoted names.
_NAME_LIST_SETTINGS = {
    "local_preload_libraries",
    "search_path",
    "session_preload_libraries",
    "temp_tablespaces",
}


@dataclass
class _DatabaseSettings:
    """The configuration a restore keeps, per ARCHITECTURE.md section 10.2."""

    owner: str
    connection_limit: int
    comment: str | None
    privileges: list[tuple[str | None, str, bool]] | None  # None: never changed
    settings: list[tuple[str | None, str]]  # (role, "name=value")


def _read_settings(conn: psycopg.Connection, dbname: str) -> _DatabaseSettings:
    row = conn.execute(
        "SELECT oid, pg_get_userbyid(datdba), datconnlimit, "
        "shobj_description(oid, 'pg_database'), datacl IS NULL "
        "FROM pg_database WHERE datname = %s",
        (dbname,),
    ).fetchone()
    if row is None:
        raise RestoreError(f"Database '{dbname}' does not exist.")
    oid, owner, connection_limit, comment, default_privileges = row
    # Who granted a privilege is not kept; it does not affect access.
    privileges = conn.execute(
        "SELECT DISTINCT CASE WHEN a.grantee <> 0 THEN pg_get_userbyid(a.grantee) END, "
        "a.privilege_type, a.is_grantable FROM pg_database d, aclexplode(d.datacl) a "
        "WHERE d.oid = %s ORDER BY 1, 2, 3",
        (oid,),
    ).fetchall()
    settings = conn.execute(
        "SELECT CASE WHEN setrole <> 0 THEN pg_get_userbyid(setrole) END, unnest(setconfig) "
        "FROM pg_db_role_setting WHERE setdatabase = %s ORDER BY 1, 2",
        (oid,),
    ).fetchall()
    return _DatabaseSettings(
        owner, connection_limit, comment, None if default_privileges else privileges, settings
    )


def _copy_settings(conn: psycopg.Connection, source: str, destination: str) -> None:
    """Give destination the settings and permissions of source, or raise."""
    wanted = _read_settings(conn, source)
    database = sql.Identifier(destination)

    def run(statement: str, *parts: sql.Composable) -> None:
        conn.execute(sql.SQL(statement).format(database, *parts))

    if wanted.owner != _read_settings(conn, destination).owner:
        run("ALTER DATABASE {} OWNER TO {}", sql.Identifier(wanted.owner))
    if wanted.privileges is not None:
        run("REVOKE ALL ON DATABASE {} FROM PUBLIC, {}", sql.Identifier(wanted.owner))
        for grantee, privilege, grantable in wanted.privileges:
            run(
                "GRANT {1} ON DATABASE {0} TO {2}" + (" WITH GRANT OPTION" if grantable else ""),
                sql.SQL(privilege),
                sql.SQL("PUBLIC") if grantee is None else sql.Identifier(grantee),
            )
    if wanted.connection_limit != -1:
        run("ALTER DATABASE {} CONNECTION LIMIT {}", sql.Literal(wanted.connection_limit))
    if wanted.comment is not None:
        run("COMMENT ON DATABASE {} IS {}", sql.Literal(wanted.comment))
    for role, setting in wanted.settings:
        name, _, value = setting.partition("=")
        values = [value]
        if name.lower() in _NAME_LIST_SETTINGS:
            values = next(csv.reader([value], skipinitialspace=True), [""])
        assignment = (
            sql.SQL(".").join(sql.Identifier(part) for part in name.split(".")),
            sql.SQL(", ").join(sql.Literal(item) for item in values),
        )
        if role is None:
            run("ALTER DATABASE {} SET {} TO {}", *assignment)
        else:
            run("ALTER ROLE {3} IN DATABASE {0} SET {1} TO {2}", *assignment, sql.Identifier(role))
    _require_same_settings(conn, source, destination)


def _require_same_settings(conn: psycopg.Connection, source: str, destination: str) -> None:
    if _read_settings(conn, source) != _read_settings(conn, destination):
        raise RestoreError("The database's settings and permissions could not be copied exactly.")


def swap_databases(
    config: DatabaseConfig,
    password: str,
    scratch_dbname: str,
    previous_dbname: str,
    lock: DatabaseLock,
) -> None:
    """Give the target's name to the scratch database, in one transaction.

    The scratch database first gets the target's settings and permissions.
    The original database is kept as previous_dbname. Per ARCHITECTURE.md
    section 10.1: on return, the swap is committed. Any exception other than
    SwapUnknownError means that the target is unchanged.
    """
    target = config.dbname
    commit_sent = False
    xid = target_oid = scratch_oid = 0
    try:
        with connect(_maintenance(config), password) as conn:
            conn.execute("SET LOCAL lock_timeout = '10s'")
            row = conn.execute(
                "SELECT txid_current(), (SELECT oid FROM pg_database WHERE datname = %s), "
                "(SELECT oid FROM pg_database WHERE datname = %s)",
                (target, scratch_dbname),
            ).fetchone()
            assert row is not None
            xid, target_oid, scratch_oid = row
            _copy_settings(conn, target, scratch_dbname)
            # This waits until no session is left in the target, including
            # the one holding the lock. PostgreSQL gives up after 5 seconds.
            with ThreadPoolExecutor(max_workers=1) as pool:
                rename = pool.submit(conn.execute, _rename(target, previous_dbname))
                try:
                    lock.hand_over(conn.info.backend_pid, rename.done)
                except LockError:
                    if rename.done():
                        rename.result()  # its own error explains more
                    conn.cancel()
                    raise
                except BaseException:
                    conn.cancel()
                    raise
                rename.result()
            # They may have been changed while the rename was waiting.
            _require_same_settings(conn, previous_dbname, scratch_dbname)
            conn.execute(_rename(scratch_dbname, target))
            commit_sent = True
            conn.commit()
    except BaseException as exc:
        if commit_sent and _swap_was_committed(config, password, xid, target_oid, scratch_oid):
            return
        if isinstance(exc, psycopg.Error):
            raise RestoreError(f"Could not replace database '{target}': {exc}") from exc
        raise


def _rename(old_name: str, new_name: str) -> sql.Composed:
    return sql.SQL("ALTER DATABASE {} RENAME TO {}").format(
        sql.Identifier(old_name), sql.Identifier(new_name)
    )


def _swap_was_committed(
    config: DatabaseConfig, password: str, xid: int, target_oid: int, scratch_oid: int
) -> bool:
    """Find out what happened to a commit that was sent but not confirmed.

    Per ARCHITECTURE.md section 11.1. Raises SwapUnknownError if the server
    cannot be asked in time or its answers do not agree.
    """
    deadline = time.monotonic() + _COMMIT_CHECK_SECONDS
    reason = "the swap is still in progress"
    try:
        while time.monotonic() < deadline:
            try:
                with connect(_maintenance(config), password) as conn:
                    conn.autocommit = True  # the second query must see the latest state
                    status = conn.execute("SELECT txid_status(%s)", (xid,)).fetchone()
                    owner = conn.execute(
                        "SELECT oid FROM pg_database WHERE datname = %s", (config.dbname,)
                    ).fetchone()
            except (ConnectionError_, psycopg.Error) as exc:
                reason = str(exc)
            else:
                if status == ("committed",) and owner == (scratch_oid,):
                    return True
                if status == ("aborted",) and owner == (target_oid,):
                    return False
                if status != ("in progress",):
                    raise SwapUnknownError("the server's answers do not agree")
                reason = "the swap is still in progress"
            time.sleep(0.2)
    except KeyboardInterrupt as exc:
        raise SwapUnknownError("the check was interrupted") from exc
    raise SwapUnknownError(reason)


def database_exists(config: DatabaseConfig, password: str, dbname: str) -> bool:
    """Check whether a database with the given name exists on the server."""
    with connect(_maintenance(config), password) as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname = %s;", (dbname,))
        return cur.fetchone() is not None