"""Replacing files or directories mid-operation must not redirect IGRA.

Each test makes the swap at the worst moment: after the checks have passed
and before the operation uses what it checked.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

import igra.capture
import igra.restore
from igra import storage
from igra.adapter.postgres import connect, drop_database
from igra.capture import create_snapshot
from igra.config import ConfigError, DatabaseConfig, IgraConfig, save_config
from igra.files import UnsafePathError
from igra.restore import restore_snapshot
from igra.storage import (
    DUMP_FILE_NAME,
    METADATA_FILE_NAME,
    delete_snapshot_directory,
    open_snapshot,
    snapshot_dir,
    snapshots_root,
)


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    snapshot_dir("s").mkdir(parents=True)
    (snapshot_dir("s") / DUMP_FILE_NAME).write_bytes(b"original")
    return tmp_path


@pytest.fixture
def victim(tmp_path_factory):
    """Outside the project, laid out so that following a link would find files."""
    root = tmp_path_factory.mktemp("victim")
    (root / "s").mkdir()
    for directory in (root, root / "s"):
        (directory / DUMP_FILE_NAME).write_bytes(b"precious")
    return root


def swap_for_link(path: Path, target: Path) -> None:
    path.rename(path.with_name(path.name + ".moved"))
    path.symlink_to(target)


def assert_untouched(victim: Path) -> None:
    files = sorted(p.relative_to(victim).as_posix() for p in victim.rglob("*") if p.is_file())
    assert files == [DUMP_FILE_NAME, f"s/{DUMP_FILE_NAME}"]
    assert all((victim / name).read_bytes() == b"precious" for name in files)


@pytest.mark.parametrize("level", ["snapshot", "store"])
def test_open_snapshot_keeps_using_the_directory_it_checked(project, victim, level):
    with open_snapshot("s") as snapshot:
        if level == "snapshot":
            swap_for_link(snapshot_dir("s"), victim)
        else:
            swap_for_link(snapshots_root(), victim)
        assert snapshot.open(DUMP_FILE_NAME).read() == b"original"
        snapshot.create(METADATA_FILE_NAME).write(b"new")
    assert_untouched(victim)


def test_file_replaced_by_a_link_after_the_check_is_refused(project, victim):
    with open_snapshot("s") as snapshot:
        swap_for_link(snapshot_dir("s") / DUMP_FILE_NAME, victim / DUMP_FILE_NAME)
        with pytest.raises(UnsafePathError, match="symbolic link"):
            snapshot.open(DUMP_FILE_NAME)


def test_create_never_writes_through_a_planted_link_or_over_a_file(project, victim):
    with open_snapshot("s") as snapshot:
        (snapshot_dir("s") / METADATA_FILE_NAME).symlink_to(victim / "created")
        with pytest.raises(UnsafePathError):
            snapshot.create(METADATA_FILE_NAME)
        with pytest.raises(FileExistsError):
            snapshot.create(DUMP_FILE_NAME)
    assert_untouched(victim)


@pytest.mark.parametrize("level", ["snapshot", "store"])
def test_delete_does_not_follow_a_link_swapped_in_after_the_checks(
    project, victim, monkeypatch, level
):
    real_rmtree = shutil.rmtree

    def swap_then_delete(*args, **kwargs):
        if level == "snapshot":
            swap_for_link(snapshot_dir("s"), victim / "s")
        else:
            swap_for_link(snapshots_root(), victim)
        return real_rmtree(*args, **kwargs)

    monkeypatch.setattr(storage.shutil, "rmtree", swap_then_delete)
    if level == "snapshot":
        with pytest.raises(UnsafePathError, match="replaced by a symbolic link"):
            delete_snapshot_directory("s")
        assert (snapshots_root() / "s.moved" / DUMP_FILE_NAME).exists()
    else:
        delete_snapshot_directory("s")  # deletes the snapshot that was checked
        assert not (project / ".igra" / "snapshots.moved" / "s").exists()
    assert_untouched(victim)


def test_named_pipe_is_refused_without_hanging(project):
    os.mkfifo(snapshot_dir("s") / METADATA_FILE_NAME)
    with open_snapshot("s") as snapshot, pytest.raises(UnsafePathError, match="regular file"):
        snapshot.open(METADATA_FILE_NAME)


def test_capture_does_not_write_into_a_directory_swapped_in_during_the_dump(
    tmp_path, victim, monkeypatch, test_db_config, test_db_password
):
    monkeypatch.chdir(tmp_path)
    real_dump = igra.capture.dump_database

    def swap_then_dump(*args):
        swap_for_link(snapshots_root(), victim)
        return real_dump(*args)

    monkeypatch.setattr(igra.capture, "dump_database", swap_then_dump)
    with connect(test_db_config, test_db_password) as conn, pytest.raises(UnsafePathError):
        create_snapshot("s", test_db_config, test_db_password, conn)
    assert_untouched(victim)


@pytest.mark.parametrize("fails", [False, True], ids=["dump-succeeds", "dump-fails"])
@pytest.mark.parametrize("replaced", [False, True], ids=["moved", "moved-and-replaced"])
def test_capture_fails_if_its_directory_was_moved(
    tmp_path, monkeypatch, test_db_config, test_db_password, replaced, fails
):
    monkeypatch.chdir(tmp_path)
    real_dump = igra.capture.dump_database

    def move_then_dump(*args):
        (unfinished,) = snapshots_root().iterdir()
        unfinished.rename(tmp_path / "elsewhere")
        if replaced:
            unfinished.mkdir()
            (unfinished / "somebody-elses").write_text("precious")
        if fails:
            raise igra.capture.DumpError("simulated")
        return real_dump(*args)

    monkeypatch.setattr(igra.capture, "dump_database", move_then_dump)
    with (
        connect(test_db_config, test_db_password) as conn,
        pytest.raises(igra.capture.CaptureError, match="moved or replaced"),
    ):
        create_snapshot("s", test_db_config, test_db_password, conn)
    if replaced:
        (unfinished,) = snapshots_root().iterdir()
        assert (unfinished / "somebody-elses").read_text() == "precious"


def test_delete_refuses_a_directory_swapped_in_after_the_checks(project, monkeypatch):
    real_open_root = storage._open_root

    def swap_then_open(*args, **kwargs):
        snapshot_dir("s").rename(project / "elsewhere")
        snapshot_dir("s").mkdir()
        (snapshot_dir("s") / "somebody-elses").write_text("precious")
        return real_open_root(*args, **kwargs)

    monkeypatch.setattr(storage, "_open_root", swap_then_open)
    with pytest.raises(UnsafePathError, match="replaced"):
        delete_snapshot_directory("s")
    assert (snapshot_dir("s") / "somebody-elses").read_text() == "precious"


@pytest.mark.parametrize("level", ["snapshot", "store"])
def test_delete_reports_a_snapshot_moved_away_after_the_checks(project, monkeypatch, level):
    real_open_root = storage._open_root

    def move_then_open(*args, **kwargs):
        (snapshot_dir("s") if level == "snapshot" else snapshots_root()).rename(
            project / "elsewhere"
        )
        return real_open_root(*args, **kwargs)

    monkeypatch.setattr(storage, "_open_root", move_then_open)
    with pytest.raises(storage.SnapshotNotFoundError):
        delete_snapshot_directory("s")
    assert list((project / "elsewhere").rglob(DUMP_FILE_NAME))


def test_config_is_never_written_over_an_existing_file(tmp_path, victim):
    """A hard link cannot be told apart from a normal file, so never truncate one."""
    config = IgraConfig(database=DatabaseConfig(dbname="d", user="u"))
    (tmp_path / ".igra").mkdir()
    (tmp_path / ".igra" / "config.toml").hardlink_to(victim / DUMP_FILE_NAME)
    with pytest.raises(ConfigError, match="already exists"):
        save_config(config, tmp_path)
    assert_untouched(victim)


def test_failed_capture_cleanup_does_not_delete_through_a_swapped_link(
    tmp_path, victim, monkeypatch, test_db_config, test_db_password
):
    monkeypatch.chdir(tmp_path)

    def swap_then_fail(*args):
        swap_for_link(snapshots_root(), victim)
        raise igra.capture.DumpError("simulated")

    monkeypatch.setattr(igra.capture, "dump_database", swap_then_fail)
    with connect(test_db_config, test_db_password) as conn, pytest.raises(UnsafePathError):
        create_snapshot("s", test_db_config, test_db_password, conn)
    assert_untouched(victim)


def test_restore_uses_the_bytes_it_verified(
    tmp_path, monkeypatch, test_db_config, test_db_password
):
    monkeypatch.chdir(tmp_path)
    with connect(test_db_config, test_db_password) as conn:
        create_snapshot("s", test_db_config, test_db_password, conn)
    real_create = igra.restore.create_database

    def replace_dump_then_create(*args):
        other = snapshot_dir("s") / "other"
        other.write_bytes(b"not the dump that was verified")
        other.replace(snapshot_dir("s") / DUMP_FILE_NAME)
        return real_create(*args)

    monkeypatch.setattr(igra.restore, "create_database", replace_dump_then_create)
    monkeypatch.setattr(igra.restore, "_prev_db_name", lambda dbname: f"{dbname}_prev_race")
    try:
        result = restore_snapshot("s", test_db_config, test_db_password)
        assert result.target_database_state == "replaced"
    finally:
        drop_database(test_db_config, test_db_password, f"{test_db_config.dbname}_prev_race")
