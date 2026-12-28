"""Only a clean before/after reading says what a task costs (roadmap R11)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from typer.testing import CliRunner

from agent_manager import collector, config, launcher, service, store, tasks
from agent_manager.cli import app
from agent_manager.models import ProviderUsage, Quality, Task, Window, now
from tests.conftest import request

RESET = now() + timedelta(days=3)


class Meter:
    """The vendor's usage screen, as the collector would read it."""

    def __init__(self):
        self.used, self.resets_at, self.quality, self.age = 0.20, RESET, Quality.EXACT, 0
        self.reads = 0

    def read(self, cfg, only=None):
        self.reads += 1
        window = Window(
            name="weekly", used=self.used, resets_at=self.resets_at, length_seconds=7 * 86400
        )
        usages = [
            ProviderUsage(
                provider=name,
                quality=self.quality,
                source="test",
                fetched_at=now() - timedelta(minutes=self.age),
                checked_at=now(),
                windows=[window],
            )
            for name in ("claude", "codex")
        ]
        store.save_usage(usages)
        return usages


@pytest.fixture(autouse=True)
def meter(monkeypatch):
    cfg = config.default_config()
    cfg.providers["antigravity"].enabled = False
    monkeypatch.setattr(config, "load", lambda *a: cfg)
    m = Meter()
    monkeypatch.setattr(collector, "collect", m.read)
    return m


@pytest.fixture
def task():
    return tasks.add(Task(title="x"))


def last():
    e = store.read_ledger()[-1]
    return e.actual_cost, e.sample


def test_a_clean_attempt_is_measured(meter, task):
    service.start_task(task.id, "claude")
    meter.used = 0.29
    service.finish_task(task.id, provider="claude")
    assert last() == (pytest.approx(0.09), "clean")


def lower(m):
    m.used = 0.10


def reset(m):
    m.used, m.resets_at = 0.25, RESET + timedelta(days=7)


def stale(m):
    m.used, m.age = 0.29, 20


def estimated(m):
    m.used, m.quality = 0.29, Quality.ESTIMATED


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lower, "went down"),
        (reset, "reset"),
        (stale, "at the end"),
        (estimated, "at the end"),
        (lambda m: None, "too small"),
    ],
)
def test_a_reading_that_proves_nothing_is_not_a_cost(meter, task, change, why):
    service.start_task(task.id, "claude")
    change(meter)
    service.finish_task(task.id, provider="claude")
    cost, sample = last()
    assert cost is None and why in sample
    assert store.project_spend("general", "claude", None) == pytest.approx(0.06)  # the plan's guess


def test_a_reset_time_rounded_differently_is_the_same_window(meter, task):
    service.start_task(task.id, "claude")
    meter.used, meter.resets_at = 0.29, RESET + timedelta(minutes=1)
    service.finish_task(task.id, provider="claude")
    assert last()[1] == "clean"


def test_finishing_without_a_start_or_on_another_agent(meter, task):
    service.finish_task(task.id, provider="claude")
    assert last() == (None, "no start recorded")
    service.start_task(task.id, "claude")
    meter.used = 0.29
    service.finish_task(task.id, provider="codex")
    assert last() == (None, "moved between agents")


def test_moving_a_running_task_to_another_agent_is_not_a_sample(meter, task):
    service.start_task(task.id, "claude")
    service.start_task(task.id, "codex", take_over=True)
    meter.used = 0.29
    service.finish_task(task.id, provider="codex")
    assert last() == (None, "moved between agents")


def test_overlapping_tasks_are_not_samples_whichever_ends_first(meter, task):
    other = tasks.add(Task(title="y"))
    service.start_task(task.id, "claude")
    service.start_task(other.id, "claude")
    meter.used = 0.29
    for t in (task, other):
        service.finish_task(t.id, provider="claude")
        assert last() == (None, "other work ran on this agent")


def test_an_ask_in_between_spoils_the_sample_but_another_agent_does_not(meter, task):
    route = {"agent": "codex", "tier": "low", "cost": 0.007}
    service.start_task(task.id, "claude")
    service.record_ask(route, True)
    meter.used = 0.29
    service.finish_task(task.id, provider="claude")
    assert last()[1] == "clean"
    service.start_task(task.id, "claude")
    service.record_ask({**route, "agent": "claude"}, True)
    meter.used = 0.35
    service.finish_task(task.id, provider="claude")
    assert last() == (None, "other work ran on this agent")


def test_an_abandoned_start_does_not_spoil_later_samples(meter, task):
    other = tasks.add(Task(title="y"))
    service.start_task(other.id, "claude")
    tasks.update(other.id, status="todo")
    service.start_task(task.id, "claude")
    meter.used = 0.29
    service.finish_task(task.id, provider="claude")
    assert last()[1] == "clean"


def test_a_second_start_report_keeps_the_first_reading(meter, task):
    service.start_task(task.id, "claude")
    meter.used = 0.25
    service.start_task(task.id, "claude")  # e.g. opened from the dashboard, then the agent reports
    meter.used = 0.29
    service.finish_task(task.id, provider="claude")
    assert last()[0] == pytest.approx(0.09)


def test_both_halves_of_unblocked_work_are_spend_but_not_a_sample(meter, task):
    service.start_task(task.id, "claude")
    meter.used = 0.23
    service.finish_task(task.id, "blocked", provider="claude")
    meter.used = 0.50  # unrelated use while it was blocked
    service.start_task(task.id, "claude")
    meter.used = 0.54
    service.finish_task(task.id, provider="claude")
    assert last() == (pytest.approx(0.04), "continues blocked work")
    assert store.project_spend("general", "claude", None) == pytest.approx(0.07)


def add_samples(n, size="M", ratio=2.0, sample="clean"):
    for i in range(n):
        store.append_ledger(
            store.LedgerEntry(
                task_id=f"{size}{sample}{i}",
                project="p",
                provider="claude",
                tier="mid",
                size=size,
                status="done",
                planned_cost=0.06,
                actual_cost=0.06 * ratio,
                sample=sample,
            )
        )


def test_estimates_need_five_clean_samples():
    add_samples(9, sample="other work ran on this agent")
    add_samples(4)
    assert store.calibration("claude", "M") == (1.0, 4)
    add_samples(1, size="S")
    assert store.calibration("claude", "M") == (pytest.approx(2.0), 5)  # all sizes together
    add_samples(6, size="L", ratio=3.0)
    assert store.calibration("claude", "L") == (pytest.approx(3.0), 6)  # its own size first


def test_the_plan_says_whether_an_estimate_is_a_guess(meter, task):
    assert "default guess, 0 of 5" in CliRunner().invoke(app, ["next"]).output
    assert "default guess" in store.paths.plan_md().read_text(encoding="utf-8")


def launches(monkeypatch, ok=True, error=None):
    def open_session(agent, model, prompt, cwd):
        if error:
            raise error
        return launcher.RunResult(agent, ok, "out", 0, "x")

    monkeypatch.setattr(launcher, "open_session", open_session)


def test_opening_a_task_records_its_start(dashboard_url, monkeypatch, meter, task):
    launches(monkeypatch)
    body = {"agent": "claude", "task_id": task.id}
    assert request(dashboard_url + "/api/open", body)[1]["ok"]
    assert tasks.load()[0].status == "doing"
    meter.used = 0.29
    service.finish_task(task.id)
    assert last() == (pytest.approx(0.09), "clean")


@pytest.mark.parametrize("kw", [{"ok": False}, {"error": FileNotFoundError("no CLI")}])
def test_a_launch_that_failed_is_not_a_start(monkeypatch, task, kw):
    launches(monkeypatch, **kw)
    CliRunner().invoke(app, ["open", "claude", "--task", task.id])
    assert tasks.load()[0].status == "todo"
    starts = store.read_json(store.paths.state_dir() / "task_starts.json", {})
    assert json.dumps(starts) == "{}"
