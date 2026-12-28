"""What can start now (roadmap R05) and which deadlines are in trouble (R06)."""

from __future__ import annotations

import os
import time
from datetime import date, datetime, timedelta

import pytest

from agent_manager import mcp_server, service
from agent_manager.config import ProjectConfig
from agent_manager.models import Task
from agent_manager.planner import make_plan, urgency_class
from tests.conftest import NOW, UTC, make_config, sub_usage


def plan(tasks, used=0.0, short=None, agents=("claude",), days_left=7, **projects):
    usage = [sub_usage(a, used, days_left, short) for a in agents]
    return make_plan(make_config(agents, **projects), usage, tasks, NOW)


def alerts(p, *kinds):
    return [a for a in p.alerts if a.kind in kinds]


# ------------------------------------------------------------------ R05


def test_hot_window_still_runs_but_an_exhausted_one_waits():
    task = Task(title="x", priority=0)
    assert plan([task], short=0.85).next_step().status == "confirmed"
    step = plan([task], short=1.0).next_step()
    assert step.status == "waiting" and step.task is None
    assert step.retry_at == NOW + timedelta(hours=2)
    assert "no quota left" in step.message


def test_another_agent_is_used_while_one_is_exhausted():
    usage = [sub_usage("claude", 0.0, 7, 1.0), sub_usage("codex", 0.7, 7, 0.1)]
    p = make_plan(make_config(), usage, [Task(title="x", priority=0)], NOW)
    assert p.next_for().provider == "codex"


def test_later_work_is_not_offered_unless_asked_for():
    p = plan([Task(title="big", size="XL")])
    assert not p.today and p.this_window
    assert p.next_for() is None
    assert p.next_step().status == "later" and "big" in p.next_step().message
    assert p.next_step(pull_forward=True).task.title == "big"


def test_pulling_forward_does_not_bypass_an_exhausted_window():
    p = plan([Task(title="big", size="XL")], short=1.0)
    assert p.next_step(pull_forward=True).status == "waiting"


def test_verified_work_is_offered_before_unverified():
    stale = sub_usage("claude", 0.0, 7)
    stale.fetched_at = NOW - timedelta(hours=3)
    tasks = [
        Task(title="unverified", priority=0, agents=["claude"]),
        Task(title="verified", priority=1, agents=["codex"], size="S"),
    ]
    p = make_plan(make_config(), [stale, sub_usage("codex", 0.0, 7)], tasks, NOW)
    assert p.next_for().title == "verified"
    assert p.next_step("claude").status == "unconfirmed"


def test_mcp_explains_why_there_is_nothing_to_do(monkeypatch):
    monkeypatch.setattr(service, "current_plan", lambda: plan([Task(title="x")], short=1.0))
    out = mcp_server.get_next_task("claude")
    assert out["task"] is None and out["status"] == "waiting" and out["retry_at"]
    monkeypatch.setattr(service, "current_plan", lambda: plan([Task(title="b", size="XL")]))
    assert mcp_server.get_next_task("claude")["status"] == "later"
    assert mcp_server.get_next_task("claude", include_later=True)["task"]["title"] == "b"
    assert mcp_server.get_next_task("codex")["status"] == "no_task"


# ------------------------------------------------------------------ R06


def test_overdue_work_planned_for_later_is_flagged():
    p = plan([Task(title="late", size="XL", deadline="2026-12-01")])
    assert p.this_window
    (a,) = alerts(p, "overdue")
    assert a.level == "critical" and "was due" in a.message and "planned for later" in a.message


def test_overdue_work_is_flagged_even_when_it_is_up_today():
    (a,) = alerts(plan([Task(title="late", priority=0, deadline="2026-12-01")]), "overdue")
    assert a.level == "warning"


@pytest.mark.parametrize(
    ("due", "kind"), [("2026-12-01", "overdue"), ("2026-12-04", "deadline-at-risk")]
)
def test_blocked_and_paused_deadlines_stay_visible(due, kind):
    blocked = plan([Task(title="b", status="blocked", deadline=due)])
    assert "is blocked" in alerts(blocked, kind)[0].message
    paused = plan([Task(title="p", project="off", deadline=due)], off=ProjectConfig(paused=True))
    assert "is paused" in alerts(paused, kind)[0].message


def test_deadline_before_the_short_window_resets_is_flagged():
    due = NOW + timedelta(hours=1)
    (a,) = alerts(plan([Task(title="x", priority=0, deadline=due)], short=1.0), "deadline-at-risk")
    assert a.level == "critical" and "no quota left until" in a.message


def test_budget_that_returns_after_the_deadline_is_flagged_early():
    """Due in five days, no budget, and the weekly reset is in six."""
    task = Task(title="x", deadline=NOW + timedelta(days=5))
    p = plan([task], used=0.95, days_left=6)
    assert p.deferred[0].at_risk
    assert "after the deadline" in alerts(p, "deadline-at-risk")[0].message
    assert not alerts(plan([task], used=0.95, days_left=2), "deadline-at-risk")


def test_healthy_deadlines_and_done_tasks_are_quiet():
    tasks = [
        Task(title="far", deadline="2026-12-20"),
        Task(title="soon", priority=0, deadline="2026-12-04"),
        Task(title="done", status="done", deadline="2026-12-01"),
    ]
    assert not alerts(plan(tasks), "overdue", "deadline-at-risk")


def test_each_deadline_is_reported_once():
    p = plan([Task(title="x", size="XL", deadline="2026-12-01")], used=0.95)
    assert len(alerts(p, "overdue", "deadline-at-risk")) == 1


def test_date_only_deadline_lasts_until_local_midnight():
    task = Task(title="x", deadline=date(2026, 12, 3))
    midnight = datetime(2026, 12, 4).astimezone()
    assert urgency_class(task, midnight - timedelta(seconds=1)) == 1
    assert urgency_class(task, midnight) == 0
    assert plan([task]).today[0].deadline.endswith("(end of day)")


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="needs a settable time zone")
def test_date_only_deadline_across_daylight_saving():
    """New York is UTC-4 on 31 Oct 2026 and UTC-5 from 1 Nov."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = "America/New_York"
    time.tzset()
    try:
        ends = [
            Task(title="x", deadline=date(2026, m, d)).deadline_dt().astimezone(UTC).hour
            for m, d in ((10, 31), (11, 1))
        ]
        assert ends == [3, 4]
    finally:
        os.environ.pop("TZ") if old is None else os.environ.update(TZ=old)
        time.tzset()
