"""Disposable PostgreSQL servers for the test suite.

The suite terminates connections and renames and drops databases, so it must
never run against a server somebody uses. There are two ways to get one:

1. Default: start a private cluster in a temporary directory on a free port.
2. CI: use an existing server named by IGRA_TEST_PG_HOST, IGRA_TEST_PG_PORT
   and IGRA_TEST_PG_TOKEN. It must carry a matching marker, set with:
       COMMENT ON DATABASE postgres IS 'igra-disposable:<token>'

Either way the server's identity is verified before it is used. There is no
fallback to a default host or port.
"""

from __future__ import annotations

import os
import secrets
import shutil
import socket
import subprocess
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import psycopg

from igra.config import DatabaseConfig

TEST_USER = "igra_dev"
TEST_PASSWORD = "igra_dev_pass"
TEST_DBNAME = "igra_dev_test"

ENV_HOST = "IGRA_TEST_PG_HOST"
ENV_PORT = "IGRA_TEST_PG_PORT"
ENV_TOKEN = "IGRA_TEST_PG_TOKEN"
MARKER_PREFIX = "igra-disposable:"
MIN_TOKEN_LENGTH = 16

_ADMIN_USER = "igra_harness_admin"


class UnsafeServerError(Exception):
    """The server could not be proven disposable, so it must not be used."""


@dataclass(frozen=True)
class PrivateServer:
    """A cluster this test session created, identified by its data directory."""

    host: str
    port: int
    data_dir: Path
    admin_password: str

    def admin_connection(self) -> psycopg.Connection:
        return _connect(self.host, self.port, _ADMIN_USER, self.admin_password)

    def verify(self) -> None:
        try:
            with self.admin_connection() as conn:
                actual = conn.execute("SHOW data_directory").fetchone()[0]
        except psycopg.Error as exc:
            raise UnsafeServerError(
                f"The private test server at {self.host}:{self.port} could not be verified: {exc}"
            ) from exc
        if Path(actual).resolve() != self.data_dir.resolve():
            raise UnsafeServerError(
                f"The server at {self.host}:{self.port} is not the one this test session started."
            )


@dataclass(frozen=True)
class MarkedServer:
    """An existing server whose operator explicitly marked it as disposable."""

    host: str
    port: int
    token: str

    def verify(self) -> None:
        where = f"{self.host}:{self.port}"
        try:
            with _connect(self.host, self.port, TEST_USER, TEST_PASSWORD) as conn:
                marker = conn.execute(
                    "SELECT shobj_description(oid, 'pg_database') "
                    "FROM pg_database WHERE datname = 'postgres'"
                ).fetchone()
        except psycopg.Error as exc:
            raise UnsafeServerError(f"Could not verify the server at {where}: {exc}") from exc
        if marker is None or marker[0] != MARKER_PREFIX + self.token:
            raise UnsafeServerError(
                f"Refusing to use the server at {where}: it does not carry the "
                f"disposable marker matching {ENV_TOKEN}."
            )

    def verify_no_other_databases(self) -> None:
        """Catch a marker placed by mistake on a server that holds other data."""
        with _connect(self.host, self.port, TEST_USER, TEST_PASSWORD) as conn:
            rows = conn.execute("SELECT datname FROM pg_database WHERE NOT datistemplate")
            unknown = sorted({row[0] for row in rows} - {"postgres", TEST_DBNAME})
        if unknown:
            raise UnsafeServerError(
                f"Refusing to use the server at {self.host}:{self.port}: it holds "
                f"databases the tests did not create: {', '.join(unknown)}."
            )


TestServer = PrivateServer | MarkedServer


def database_config(server: TestServer, dbname: str = TEST_DBNAME) -> DatabaseConfig:
    return DatabaseConfig(host=server.host, port=server.port, dbname=dbname, user=TEST_USER)


def marked_server_from_env(env: Mapping[str, str]) -> MarkedServer | None:
    """Return the explicitly configured server, or None if none is configured."""
    names = (ENV_HOST, ENV_PORT, ENV_TOKEN)
    if not any(name in env for name in names):
        return None
    missing = [name for name in names if not env.get(name)]
    if missing:
        raise UnsafeServerError(f"Incomplete test server settings; also set {', '.join(missing)}.")
    if len(env[ENV_TOKEN]) < MIN_TOKEN_LENGTH:
        raise UnsafeServerError(f"{ENV_TOKEN} must be at least {MIN_TOKEN_LENGTH} characters.")
    try:
        port = int(env[ENV_PORT])
    except ValueError as exc:
        raise UnsafeServerError(f"{ENV_PORT} must be a number, got {env[ENV_PORT]!r}.") from exc
    return MarkedServer(host=env[ENV_HOST], port=port, token=env[ENV_TOKEN])


@contextmanager
def disposable_server(env: Mapping[str, str] = os.environ) -> Iterator[TestServer]:
    """Yield a verified, seeded server, removing it afterwards if we created it."""
    marked = marked_server_from_env(env)
    if marked is not None:
        marked.verify()
        marked.verify_no_other_databases()
        _seed(marked)
        yield marked
        return
    with _private_cluster() as server:
        server.verify()
        with server.admin_connection() as conn:
            conn.autocommit = True
            conn.execute(f"CREATE ROLE {TEST_USER} LOGIN CREATEDB PASSWORD '{TEST_PASSWORD}'")
            conn.execute(f"CREATE DATABASE {TEST_DBNAME} OWNER {TEST_USER}")
        _seed(server)
        yield server


def find_server_bindir() -> Path:
    """Locate initdb and pg_ctl, which many distributions keep off PATH."""
    candidates: list[Path] = []
    if on_path := shutil.which("initdb"):
        candidates.append(Path(on_path).resolve().parent)
    if pg_config := shutil.which("pg_config"):
        result = subprocess.run(
            [pg_config, "--bindir"], capture_output=True, text=True, check=False
        )
        candidates.append(Path(result.stdout.strip()))
    debian_dirs = [p for p in Path("/usr/lib/postgresql").glob("*/bin") if p.parent.name.isdigit()]
    candidates += sorted(debian_dirs, key=lambda p: int(p.parent.name), reverse=True)
    for directory in candidates:
        if (directory / "initdb").is_file() and (directory / "pg_ctl").is_file():
            return directory
    raise UnsafeServerError(
        "No disposable PostgreSQL server is available: initdb and pg_ctl were not found. "
        "Install the PostgreSQL server package (the tests start their own private server), "
        f"or set {ENV_HOST}, {ENV_PORT} and {ENV_TOKEN} for a marked disposable server."
    )


@contextmanager
def _private_cluster() -> Iterator[PrivateServer]:
    bindir = find_server_bindir()
    with tempfile.TemporaryDirectory(prefix="igra-test-pg-") as tmp:
        data_dir = Path(tmp) / "data"
        log_file = Path(tmp) / "server.log"
        password_file = Path(tmp) / "admin-password"
        admin_password = secrets.token_hex(16)
        password_file.write_text(admin_password)
        _run(
            [
                str(bindir / "initdb"), "-D", str(data_dir), "-U", _ADMIN_USER,
                "-A", "scram-sha-256", f"--pwfile={password_file}", "-E", "UTF8", "--no-sync",
            ]
        )
        port = _free_port()
        with open(data_dir / "postgresql.conf", "a") as conf:
            conf.write(
                f"\nlisten_addresses = '127.0.0.1'\nport = {port}\n"
                "unix_socket_directories = ''\nfsync = off\n"
            )
        pg_ctl = [str(bindir / "pg_ctl"), "-D", str(data_dir), "-w"]
        try:
            _run([*pg_ctl, "-l", str(log_file), "start"], log_file)
            yield PrivateServer("127.0.0.1", port, data_dir, admin_password)
        finally:
            # -D limits this to the cluster created above.
            if (data_dir / "postmaster.pid").exists():
                _run([*pg_ctl, "-m", "immediate", "stop"], log_file)


def _run(cmd: list[str], log_file: Path | None = None) -> None:
    # Output goes to a file, not a pipe: the server inherits it and would
    # otherwise keep the pipe open after pg_ctl exits.
    with tempfile.TemporaryFile("w+") as output:
        result = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, stdout=output, stderr=output, check=False
        )
        if result.returncode == 0:
            return
        output.seek(0)
        details = output.read().strip()
    if log_file is not None and log_file.exists():
        details += "\n" + log_file.read_text().strip()
    raise UnsafeServerError(f"{Path(cmd[0]).name} failed for the private test server:\n{details}")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _connect(
    host: str, port: int, user: str, password: str, dbname: str = "postgres"
) -> psycopg.Connection:
    return psycopg.connect(
        host=host, port=port, user=user, password=password, dbname=dbname, connect_timeout=5
    )


def _seed(server: TestServer) -> None:
    with _connect(server.host, server.port, TEST_USER, TEST_PASSWORD, TEST_DBNAME) as conn:
        conn.execute("DROP TABLE IF EXISTS customers")
        conn.execute("CREATE TABLE customers (id SERIAL PRIMARY KEY, name TEXT NOT NULL)")
        conn.execute("INSERT INTO customers (name) VALUES ('Alice'), ('Bob'), ('Carol')")
