"""Each model is planned against the limits that really apply to it (roadmap R12)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from agent_manager import collector, launcher
from agent_manager.models import ProviderUsage, Quality, Task, Window
from agent_manager.planner import make_plan
from tests.conftest import NOW, WEEK, make_config, sub_usage


def usage(provider, **windows):
    def window(name, used):
        name = name.replace("__", ":").replace("_", " ").replace("h5", "5h")
        long = name.startswith("weekly")
        return Window(
            name=name,
            used=used,
            label=name,
            resets_at=NOW + (timedelta(days=1) if long else timedelta(hours=2)),
            length_seconds=WEEK if long else 5 * 3600,
        )

    return ProviderUsage(
        provider=provider,
        quality=Quality.EXACT,
        source="test",
        fetched_at=NOW,
        windows=[window(n, u) for n, u in windows.items()],
    )


def plan(u, *tasks, models=None):
    cfg = make_config((u.provider,))
    cfg.providers[u.provider].models.update(models or {})
    return make_plan(cfg, [u], list(tasks), NOW)


def test_a_full_model_limit_stops_that_model_only():
    u = usage("claude", weekly=0.2, weekly__opus=1.0)
    p = plan(u, Task(id="deep", title="deep", tier="high"), Task(id="mid", title="mid"))
    assert [a.task_id for a in p.today] == ["mid"]
    assert p.deferred[0].task_id == "deep" and "weekly:opus" in p.deferred[0].reasons[0]


def test_a_shared_limit_still_binds_a_model_with_its_own():
    u = usage("claude", weekly=0.85, weekly__opus=0.0)
    p = plan(u, Task(title="a", tier="high"))
    assert p.deferred


def test_work_on_any_model_uses_up_the_shared_limit():
    u = usage("claude", weekly=0.72, weekly__opus=0.0)  # 18% to plan with
    tasks = [Task(id="deep", title="x", tier="high", priority=1), Task(id="mid", title="y")]
    cfg = make_config(("claude",))
    cost = {t: cfg.costs.subscription["M"] * cfg.costs.tier_multiplier[t] for t in ("high", "mid")}
    p = plan(u, *tasks)
    (s,) = p.providers
    placed = {a.task_id for a in p.today + p.this_window}
    assert s.allocated == pytest.approx(sum(cost["high" if t == "deep" else t] for t in placed))
    assert s.allocated <= s.plannable + 1e-9


def test_another_model_groups_used_up_window_does_not_hold_work_back():
    u = usage(
        "antigravity",
        weekly__Gemini_Models=0.2,
        weekly__Claude_and_GPT_Models=1.0,
        h5__Gemini_Models=0.1,
        h5__Claude_and_GPT_Models=1.0,
    )
    (a,) = plan(u, Task(title="x")).today
    assert a.ready and a.confirmed
    p = plan(u, Task(title="x"), models={"mid": "claude-sonnet"})
    assert p.deferred
    u.windows[1].used = 0.2
    (a,) = plan(u, Task(title="x"), models={"mid": "claude-sonnet"}).today
    assert not a.ready and a.retry_at is not None


def test_an_unknown_model_uses_the_fullest_limit_and_says_so():
    u = usage("antigravity", weekly__Gemini_Models=0.2, weekly__Claude_and_GPT_Models=0.5)
    p = plan(u, Task(title="x"), models={"mid": "renamed-9"})
    a = (p.today + p.this_window)[0]
    assert "can't tell which limit" in a.reason and p.providers[0].used == 0.5


def test_a_reset_on_any_limit_asks_for_a_new_reading():
    u = usage("antigravity", weekly__Gemini_Models=0.2, h5__Gemini_Models=0.1, h5__GPT=0.9)
    later = NOW + timedelta(hours=2, minutes=1)
    assert u.freshness(later).value == "reset-unverified"


def test_everything_used_up_defers_the_task():
    p = plan(usage("claude", weekly=1.0, h5=1.0), Task(title="x"))
    assert not p.today and p.deferred


@pytest.mark.parametrize("cli, placed", [(None, False), ("codex.exe", True)])
def test_an_agent_that_is_not_here_gets_no_tasks(monkeypatch, cli, placed):
    def unreadable(name, cfg):
        return ProviderUsage(provider=name)

    monkeypatch.setattr(collector, "collector_for", lambda name, cfg: unreadable)
    monkeypatch.setattr(launcher, "find_binary", lambda agent: cli)
    cfg = make_config(("codex",))
    p = make_plan(cfg, collector.collect(cfg), [Task(title="x")])
    assert bool(p.today) == placed
    assert any(a.kind == "agent-missing" for a in p.alerts) != placed


def test_a_reading_is_enough_without_a_cli(monkeypatch):
    monkeypatch.setattr(collector, "collector_for", lambda *a: lambda *b: sub_usage("codex", 0, 3))
    monkeypatch.setattr(launcher, "find_binary", lambda agent: None)
    cfg = make_config(("codex",))
    assert make_plan(cfg, collector.collect(cfg), [Task(title="x")], NOW).today
