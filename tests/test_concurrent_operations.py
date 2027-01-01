"""Conflicting IGRA operations must be refused, not interleaved.

Per ARCHITECTURE.md section 5.3. Each test starts one real command in the
middle of another, either in the same project or in a second project that
targets the same database.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

import igra.capture
import igra.cli
import igra.restore
from igra.adapter.postgres import connect, drop_database
from igra.cli import app

runner = CliRunner()

COMMANDS = {
    "create": ["snapshot", "create", "new"],
    "delete": ["snapshot", "delete", "other", "--yes"],
    "restore": ["snapshot", "restore", "base", "--yes"],
    "diff": ["snapshot", "diff", "base", "other"],
    "list": ["snapshot", "list"],
    "show": ["snapshot", "show", "base"],
    "status": ["status"],
}
# Where each outer command is interrupted: after it took its locks, before it finished.
HOOKS = {
    "create": (igra.capture, "dump_database"),
    "delete": (igra.cli, "delete_snapshot_directory"),
    "restore": (igra.restore, "restore_database"),
    "diff": (igra.cli, "compute_schema_diff"),
}
SAME_PROJECT = {
    "create": {"create": 1, "delete": 1, "restore": 1, "diff": 1, "list": 0, "show": 0, "status": 0},
    "delete": {"create": 1, "delete": 1, "restore": 1, "diff": 1, "list": 0, "show": 0, "status": 0},
    "restore": {"create": 1, "delete": 1, "restore": 1, "diff": 0, "list": 0, "show": 0, "status": 0},
    "diff": {"create": 1, "delete": 1, "restore": 0, "diff": 0, "list": 0, "show": 0, "status": 0},
}
OTHER_PROJECT = {
    "create": {"create": 0, "delete": 0, "restore": 1, "diff": 0},
    "delete": {"create": 0, "delete": 0, "restore": 0, "diff": 0},
    "restore": {"create": 1, "delete": 0, "restore": 1, "diff": 0},
    "diff": {"create": 0, "delete": 0, "restore": 0, "diff": 0},
}


def _pairs(table):
    return [(outer, inner, code) for outer, row in table.items() for inner, code in row.items()]


@pytest.fixture
def projects(igra_project, tmp_path_factory, monkeypatch, test_db_config, test_db_password):
    """Two projects for the same database, each with snapshots 'base' and 'other'."""
    monkeypatch.setenv("IGRA_DB_PASSWORD", test_db_password)
    second = tmp_path_factory.mktemp("second-project")
    (second / ".igra").mkdir()
    config = (igra_project / ".igra" / "config.toml").read_bytes()
    (second / ".igra" / "config.toml").write_bytes(config)
    for project in (second, igra_project):
        monkeypatch.chdir(project)
        for name in ("base", "other"):
            assert runner.invoke(app, ["snapshot", "create", name]).exit_code == 0
    # Two restores within one second would otherwise collide on this name (ticket 2.6).
    names = iter(f"igra_dev_test_prev_{n}" for n in range(100))
    monkeypatch.setattr(igra.restore, "_prev_db_name", lambda dbname: next(names))
    yield igra_project, second
    with connect(test_db_config, test_db_password) as conn:
        rows = conn.execute("SELECT datname FROM pg_database WHERE datname ~ '_prev_[0-9]+$'")
        previous = [row[0] for row in rows]
    for dbname in previous:
        drop_database(test_db_config, test_db_password, dbname)


def _databases(config, password) -> set[str]:
    with connect(config, password) as conn:
        return {row[0] for row in conn.execute("SELECT datname FROM pg_database")}


def _run_inside(monkeypatch, outer: str, inner: str, outer_dir: Path, inner_dir: Path):
    """Run `outer`, and run `inner` while it is in progress."""
    module, name = HOOKS[outer]
    real = getattr(module, name)
    results = []

    def interrupted(*args, **kwargs):
        monkeypatch.setattr(module, name, real)  # only the outer command is interrupted
        monkeypatch.chdir(inner_dir)
        results.append(runner.invoke(app, COMMANDS[inner]))
        monkeypatch.chdir(outer_dir)
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, interrupted)
    monkeypatch.chdir(outer_dir)
    outer_result = runner.invoke(app, COMMANDS[outer])
    assert len(results) == 1, "the outer command never reached its hook"
    return outer_result, results[0]


def _check(outer_result, inner_result, expected: int) -> None:
    assert isinstance(inner_result.exception, SystemExit | None), repr(inner_result.exception)
    assert inner_result.exit_code == expected, inner_result.output
    if expected == 1:
        assert "Another IGRA operation" in inner_result.output
    assert outer_result.exit_code == 0, (outer_result.output, outer_result.exception)


@pytest.mark.parametrize(("outer", "inner", "expected"), _pairs(SAME_PROJECT))
def test_same_project(
    projects, monkeypatch, test_db_config, test_db_password, outer, inner, expected
):
    first, _ = projects
    results = _run_inside(monkeypatch, outer, inner, first, first)
    _check(*results, expected)
    assert not [d for d in _databases(test_db_config, test_db_password) if "scratch" in d]


@pytest.mark.parametrize(("outer", "inner", "expected"), _pairs(OTHER_PROJECT))
def test_different_projects_with_the_same_database(
    projects, monkeypatch, test_db_config, test_db_password, outer, inner, expected
):
    first, second = projects
    results = _run_inside(monkeypatch, outer, inner, first, second)
    _check(*results, expected)
    if inner == "create":
        created = (second / ".igra" / "snapshots" / "new").exists()
        assert created is (expected == 0)
    assert not [d for d in _databases(test_db_config, test_db_password) if "scratch" in d]


@pytest.mark.parametrize("command", ["restore", "delete"])
def test_an_unanswered_prompt_blocks_nobody(projects, monkeypatch, command):
    first, second = projects
    monkeypatch.chdir(first)
    results = []

    def answer(*args, **kwargs):
        results.append(runner.invoke(app, ["snapshot", "create", "meanwhile"]))
        monkeypatch.chdir(second)
        results.append(runner.invoke(app, COMMANDS["restore"]))
        monkeypatch.chdir(first)
        return True

    monkeypatch.setattr(igra.cli.typer, "confirm", answer)
    result = runner.invoke(app, [arg for arg in COMMANDS[command] if arg != "--yes"])
    assert [r.exit_code for r in results] == [0, 0]
    assert result.exit_code == 0
