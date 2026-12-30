"""The user's data is copied by itself before it changes."""

from __future__ import annotations

from datetime import datetime

import pytest
from typer.testing import CliRunner

from agent_manager import backup, paths, store, tasks
from agent_manager.cli import app
from agent_manager.models import Task

OLD_TASKS = """\
# written by 0.1.0
tasks:
- id: t-1
  title: Thesis
  priority: P0
  deadline: '2027-01-11'
  size: L
  tier: high
  status: todo
  created_at: '2026-12-04T10:00:00Z'
"""


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        at = datetime(2026, 12, 30, 9, 0, 0)

        @classmethod
        def now(cls, tz=None):
            return cls.at

    monkeypatch.setattr(backup, "datetime", Clock)
    return Clock


@pytest.fixture
def data():
    paths.tasks_file().write_bytes(OLD_TASKS.encode())


def saved(name):
    return (backup.folder() / name / "tasks.yaml").read_text(encoding="utf-8")


def test_the_first_change_after_an_update_saves_the_old_file_untouched(data):
    tasks.update("t-1", notes="changed")
    (name,) = backup.names()
    assert (backup.folder() / name / "tasks.yaml").read_bytes() == OLD_TASKS.encode()
    assert tasks.load()[0].notes == "changed" and tasks.load()[0].title == "Thesis"


def test_one_a_day_and_one_per_version(data, clock, monkeypatch):
    tasks.update("t-1", notes="1")
    clock.at = clock.at.replace(hour=20)
    tasks.update("t-1", notes="2")
    assert len(backup.names()) == 1
    monkeypatch.setattr(backup, "__version__", "9.0")
    tasks.update("t-1", notes="3")
    assert len(backup.names()) == 2
    clock.at = clock.at.replace(day=31)
    tasks.update("t-1", notes="4")
    assert len(backup.names()) == 3 and "notes: '3'" in saved(backup.names()[-1])


def test_old_copies_go_but_nothing_else_in_the_folder(data, clock):
    backup.folder().mkdir()
    (backup.folder() / "my own copy").mkdir()
    for day in range(1, 21):
        clock.at = datetime(2026, 11, day)
        backup.create()
    assert len(backup.names()) == backup.KEEP and backup.names()[0].startswith("2026-11-07")
    assert (backup.folder() / "my own copy").is_dir()


def test_restore_brings_everything_back_and_can_be_undone(data, clock):
    run = CliRunner().invoke
    assert run(app, ["backup"]).exit_code == 0
    (first,) = backup.names()
    clock.at = clock.at.replace(hour=12)
    tasks.remove("t-1")
    tasks.add(Task(title="new"))
    assert run(app, ["backup", "restore", first], input="n\n").exit_code == 1
    assert tasks.load()[0].title == "new"
    out = run(app, ["backup", "restore", first, "--yes"])
    assert out.exit_code == 0 and [t.title for t in tasks.load()] == ["Thesis"]
    undo = backup.names()[-1]
    assert undo in out.output and "new" in saved(undo)
    assert run(app, ["backup", "restore", "../../etc"]).exit_code == 1


def test_the_oldest_copy_can_be_restored(data, clock):
    for day in range(1, backup.KEEP + 1):
        clock.at = datetime(2026, 11, day)
        backup.create()
    oldest = backup.names()[0]
    clock.at = datetime(2026, 12, 1)
    paths.tasks_file().write_text("tasks: []", encoding="utf-8")
    backup.restore(oldest)
    assert paths.tasks_file().read_bytes() == OLD_TASKS.encode()


def test_a_backup_that_fails_does_not_stop_the_work(data, monkeypatch):
    def full(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(backup.shutil, "copy2", full)
    tasks.update("t-1", notes="saved anyway")
    assert tasks.load()[0].notes == "saved anyway"
    assert backup.names() == [] and list(backup.folder().iterdir()) == []


def test_a_new_install_has_nothing_to_copy():
    with store.locked():
        pass
    assert not backup.folder().exists()
