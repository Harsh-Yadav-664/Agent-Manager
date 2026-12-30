"""Task cost from Claude Code's own logs, when the usage reading can't tell."""

from __future__ import annotations

import json
import os
import time
from datetime import timedelta

import pytest

from agent_manager import config, measure, service, store, tasks
from agent_manager.config import ProjectConfig
from agent_manager.models import Task, now
from agent_manager.providers import claude

CAPACITY = 1_000_000


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = config.default_config()
    for name in ("app", "app/web", "site"):
        (tmp_path / name).mkdir()
        c.projects[name] = ProjectConfig(repo=str(tmp_path / name))
    monkeypatch.setattr(config, "load", lambda *a: c)
    monkeypatch.setattr(measure, "snapshot", lambda *a: None)  # no live reading at either end
    return c


@pytest.fixture
def capacity(cfg):
    def learned(days_ago=0):
        data = {"capacity_tokens": CAPACITY, "updated_at": now() - timedelta(days=days_ago)}
        store.write_json(claude._capacity_path(), data)

    learned()
    return learned


def log(cwd, tokens, msg="m1", minutes=0):
    """One assistant row as Claude Code writes it to ~/.claude/projects."""
    row = {
        "type": "assistant",
        "cwd": str(cwd),
        "timestamp": (now() + timedelta(minutes=minutes)).isoformat(),
        "requestId": f"r-{msg}",
        "message": {"id": msg, "usage": {"input_tokens": tokens, "output_tokens": 0}},
    }
    f = claude.claude_dir() / "projects" / "p" / "session.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def begin(project="app", **kw):
    t = tasks.add(Task(title=project, project=project, **kw))
    service.start_task(t.id, "claude")
    return t


def finish(t, status="done"):
    service.finish_task(t.id, status, provider="claude")
    time.sleep(0.02)  # Windows' clock ticks every 16 ms; a task begun in the same tick overlaps
    e = store.read_ledger()[-1]
    return e.actual_cost, e.sample


def test_only_this_repo_and_this_attempt_count(cfg, capacity, tmp_path):
    log(tmp_path / "app", 500_000, "before", minutes=-5)
    t = begin()
    log(tmp_path / "app", 30_000, "a")
    log(tmp_path / "app", 30_000, "a")  # Claude Code repeats rows
    log(tmp_path / "app" / "src", 10_000, "b")
    log(tmp_path / "site", 900_000, "c")
    log(tmp_path / "app-old", 900_000, "d")
    assert finish(t) == (pytest.approx(0.04), store.FROM_LOGS)


def test_work_in_another_repo_does_not_get_in_the_way(cfg, capacity, tmp_path):
    t, _ = begin(), begin("site")
    log(tmp_path / "app", 20_000)
    assert finish(t) == (pytest.approx(0.02), store.FROM_LOGS)


@pytest.mark.parametrize("other", ["app", "app/web"])
def test_two_tasks_in_one_repo_cannot_be_told_apart(cfg, capacity, tmp_path, other):
    t, u = begin(), begin(other)
    log(tmp_path / "app" / "web", 20_000)
    assert finish(t)[0] is None
    assert finish(u)[0] is None  # the first has ended, but ran at the same time


def test_no_guess_without_what_it_takes(cfg, capacity, tmp_path):
    assert finish(begin())[0] is None  # nothing logged
    t = begin("general")  # no repo linked
    log(tmp_path / "app", 20_000)
    assert finish(t)[0] is None
    capacity(days_ago=20)  # the plan may have changed since
    t = begin("site")
    log(tmp_path / "site", 20_000, "x")
    assert finish(t)[0] is None


def test_a_clean_reading_wins(cfg, capacity, tmp_path, monkeypatch):
    used = iter([0.10, 0.15])
    monkeypatch.setattr(
        measure, "snapshot", lambda *a: {"used": next(used), "name": "weekly", "window": ""}
    )
    t = begin()
    log(tmp_path / "app", 20_000)
    assert finish(t) == (pytest.approx(0.05), store.CLEAN)


def test_enough_logged_tasks_replace_the_default_cost(cfg, capacity, tmp_path):
    for i in range(store.MIN_SAMPLES):
        t = begin()
        log(tmp_path / "app", 30_000, f"m{i}")  # 3% each, where a medium task is assumed to be 6%
        finish(t)
    assert store.calibration("claude", "M") == (pytest.approx(0.5), store.MIN_SAMPLES)


def test_blocked_work_is_spend_but_no_lesson(cfg, capacity, tmp_path):
    t = begin()
    log(tmp_path / "app", 30_000)
    assert finish(t, "blocked")[0] == pytest.approx(0.03)
    service.start_task(t.id, "claude")
    log(tmp_path / "app", 10_000, "m2")
    assert finish(t) == (pytest.approx(0.01), "continues blocked work")
    assert store.calibration("claude")[1] == 0


def test_a_log_whose_file_time_is_a_little_behind_still_counts(cfg, capacity, tmp_path):
    t = begin()
    log(tmp_path / "app", 20_000)
    f = claude.claude_dir() / "projects" / "p" / "session.jsonl"
    behind = f.stat().st_mtime - 1
    os.utime(f, (behind, behind))
    assert finish(t) == (pytest.approx(0.02), store.FROM_LOGS)
