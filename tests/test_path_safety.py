"""Snapshot paths must stay inside .igra/snapshots, for every command.

Per ARCHITECTURE.md section 5.1. Names used here never climb above the
test's own project directory, so a regression cannot damage anything else.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from igra.adapter.postgres import connect, drop_database
from igra.cli import app
from igra.storage import snapshots_root

runner = CliRunner()

COMMANDS = {
    "create": ["create", "{}"],
    "show": ["show", "{}"],
    "diff-first": ["diff", "{}", "good"],
    "diff-second": ["diff", "good", "{}"],
    "restore": ["restore", "--yes", "{}"],
    "delete": ["delete", "--yes", "{}"],
}
UNSAFE_NAMES = ["", ".", "..", "../..", "../outside", "good/../../outside", "good/", "a\0b", "{abs}"]


def snapshot_command(command: str, name: str):
    args = [name if arg == "{}" else arg for arg in COMMANDS[command]]
    # "--" lets names starting with "-" through to the command.
    return runner.invoke(app, ["snapshot", args[0], *_split_options(args[1:])])


def _split_options(args: list[str]) -> list[str]:
    options = [arg for arg in args if arg == "--yes"]
    return [*options, "--", *(arg for arg in args if arg != "--yes")]


def contents(*roots: Path) -> dict[str, bytes | str]:
    """Everything below roots, without following links."""
    found: dict[str, bytes | str] = {}
    for root in roots:
        for path in sorted(root.rglob("*")):
            if path.is_symlink():
                found[str(path)] = f"link to {path.readlink()}"
            else:
                found[str(path)] = "dir" if path.is_dir() else path.read_bytes()
    return found


def assert_refused(result) -> None:
    assert isinstance(result.exception, SystemExit), repr(result.exception)
    assert result.exit_code == 2, result.output


@pytest.fixture
def project(igra_project, monkeypatch, test_db_config, test_db_password):
    """A project with one real snapshot, 'good', and files that must survive."""
    monkeypatch.setenv("IGRA_DB_PASSWORD", test_db_password)
    assert snapshot_command("create", "good").exit_code == 0
    (igra_project / "source.py").write_text("precious")
    (igra_project / ".igra" / "outside").mkdir()
    (igra_project / ".igra" / "outside" / "file").write_text("precious")
    yield igra_project
    # Restores keep the previous database; its name only has one-second precision.
    with connect(test_db_config, test_db_password) as conn:
        rows = conn.execute("SELECT datname FROM pg_database WHERE datname ~ '_prev_[0-9]+$'")
        previous = [row[0] for row in rows]
    for dbname in previous:
        drop_database(test_db_config, test_db_password, dbname)


@pytest.fixture
def victim(tmp_path_factory):
    """A directory outside the project that looks exactly like a snapshot store."""
    root = tmp_path_factory.mktemp("victim")
    (root / "file").write_text("precious")
    return root


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("name", UNSAFE_NAMES)
def test_unsafe_name_is_refused_and_changes_nothing(project, victim, command, name):
    before = contents(project, victim)
    result = snapshot_command(command, str(victim) if name == "{abs}" else name)
    assert contents(project, victim) == before
    assert_refused(result)


def test_unsafe_name_is_refused_before_anything_else(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # not initialized, so a later check would exit 3
    for command in COMMANDS:
        assert_refused(snapshot_command(command, "../.."))


@pytest.mark.parametrize("name", ["-x", ".hidden", "with space", "caf\u00e9", "a" * 101, "x\n"])
def test_create_refuses_names_outside_the_allowed_set(project, name):
    before = contents(project)
    result = snapshot_command("create", name)
    assert contents(project) == before
    assert_refused(result)


@pytest.mark.parametrize("name", ["a", "a" * 100, "v1.2_before-migration", "2027"])
def test_create_accepts_allowed_names(project, name):
    assert snapshot_command("create", name).exit_code == 0
    assert (snapshots_root() / name / "metadata.json").is_file()


@pytest.mark.parametrize("name", ["my old snapshot", ".hidden", "-x", "caf\u00e9", "[bold]x", "[", "a\\b"])
def test_existing_snapshot_with_an_old_style_name_still_works(project, name):
    (snapshots_root() / "good").rename(snapshots_root() / name)
    assert snapshot_command("create", "good").exit_code == 0

    listed = runner.invoke(app, ["snapshot", "list"])
    assert listed.exit_code == 0
    for command in ("show", "diff-first", "diff-second", "restore", "delete"):
        result = snapshot_command(command, name)
        assert result.exit_code == 0, (command, result.output, result.exception)
        if command in ("restore", "delete"):
            assert f"'{name}'" in result.output
    assert not (snapshots_root() / name).exists()
    assert (snapshots_root() / "good").is_dir()


def _replace_with_link(path: Path, victim: Path) -> Path:
    """Move path into victim and leave a link behind, so following it would work."""
    target = victim / path.name
    path.rename(target)
    path.symlink_to(target)
    return target


@pytest.mark.parametrize(
    ("command", "link"),
    [(c, link) for c in [*COMMANDS, "list", "status"] for link in (".igra", ".igra/snapshots")]
    + [("init", ".igra")],  # init never uses the snapshots directory, see below
)
def test_linked_store_is_refused_by_every_command(project, victim, command, link):
    if command == "init":
        (project / ".igra" / "config.toml").unlink()
    _replace_with_link(project / link, victim)
    before = contents(project, victim)
    if command == "init":
        args = ["init", "--host", "h", "--port", "1", "--dbname", "d", "--user", "u"]
        result = runner.invoke(app, args)
    elif command == "status":
        result = runner.invoke(app, ["status"])
    elif command == "list":
        result = runner.invoke(app, ["snapshot", "list"])
    else:
        result = snapshot_command(command, "new" if command == "create" else "good")
    assert contents(project, victim) == before
    assert_refused(result)
    assert "symbolic link" in result.output


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("link", ["", "dump.pgcustom", "metadata.json", "checksum.sha256"])
def test_linked_snapshot_is_refused(project, victim, command, link):
    assert snapshot_command("create", "linked").exit_code == 0
    _replace_with_link(snapshots_root() / "linked" / link, victim)
    before = contents(project, victim)
    result = snapshot_command(command, "linked")
    assert contents(project, victim) == before
    assert_refused(result)


@pytest.mark.parametrize("link", ["", "metadata.json"])
def test_list_marks_a_linked_snapshot_and_does_not_read_it(project, victim, link):
    assert snapshot_command("create", "linked").exit_code == 0
    target = _replace_with_link(snapshots_root() / "linked" / link, victim)
    metadata = target if link else target / "metadata.json"
    metadata.write_text(metadata.read_text().replace('"linked"', '"leaked"'))
    result = runner.invoke(app, ["snapshot", "list"])
    assert result.exit_code == 0
    assert "good" in result.output
    assert "linked" in result.output and "symbolic link" in result.output
    assert "leaked" not in result.output


INIT = ["init", "--host", "h", "--port", "1", "--dbname", "d", "--user", "u"]


def test_init_ignores_a_linked_snapshots_directory(project, victim):
    (project / ".igra" / "config.toml").unlink()
    _replace_with_link(project / ".igra" / "snapshots", victim)
    before = contents(victim)
    assert runner.invoke(app, INIT).exit_code == 0
    assert contents(victim) == before


@pytest.mark.parametrize("command", [*COMMANDS, "list", "status", "init"])
def test_linked_config_is_refused_by_every_command(project, victim, command):
    _replace_with_link(project / ".igra" / "config.toml", victim)
    before = contents(project, victim)
    if command == "init":
        result = runner.invoke(app, INIT)
    elif command in ("list", "status"):
        result = runner.invoke(app, ["status"] if command == "status" else ["snapshot", "list"])
    else:
        result = snapshot_command(command, "new" if command == "create" else "good")
    assert contents(project, victim) == before
    assert_refused(result)
    assert "symbolic link" in result.output


def test_init_does_not_write_through_a_dangling_config_link(tmp_path, monkeypatch, victim):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".igra").mkdir()
    (tmp_path / ".igra" / "config.toml").symlink_to(victim / "created")
    assert_refused(runner.invoke(app, INIT))
    assert not (victim / "created").exists()


def test_deleting_a_snapshot_keeps_files_hard_linked_elsewhere(project, victim):
    dump = snapshots_root() / "good" / "dump.pgcustom"
    (victim / "backup").hardlink_to(dump)
    saved = dump.read_bytes()
    assert snapshot_command("delete", "good").exit_code == 0
    assert (victim / "backup").read_bytes() == saved
