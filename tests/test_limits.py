"""Limits the user set hold for every task, whatever its priority (roadmap R04)."""

from __future__ import annotations

import random

import pytest
from pydantic import ValidationError

from agent_manager import config as config_mod
from agent_manager import paths, service
from agent_manager.config import ProjectConfig
from agent_manager.models import Task
from agent_manager.planner import make_plan
from tests.conftest import NOW, make_config, sub_usage


def plan(tasks, used=0.0, cfg=None):
    cfg = cfg or make_config(("claude",))
    usage = [] if used is None else [sub_usage("claude", used, 7)]
    return make_plan(cfg, usage, tasks, NOW)


def scheduled(p):
    return p.today + p.this_window


@pytest.mark.parametrize("used", [None, 0.0], ids=["usage unknown", "usage known"])
@pytest.mark.parametrize("priority", [0, 2])
def test_zero_cap_always_forbids_work(used, priority):
    cfg = make_config(("claude",), side=ProjectConfig(cap_pct=0))
    p = plan([Task(title="x", project="side", priority=priority)], used, cfg)
    assert not scheduled(p)
    assert "project cap 0%" in p.deferred[0].reasons[0]


def test_cap_counts_planned_work_even_when_usage_is_unknown():
    cfg = make_config(("claude",), side=ProjectConfig(cap_pct=20))
    p = plan([Task(title=f"{i}", project="side", size="L") for i in range(3)], None, cfg)
    assert len(scheduled(p)) == 1  # 15% each


def test_urgent_work_stays_inside_the_provider_share():
    cfg = make_config(("claude",))
    cfg.providers["claude"].share_pct = 20
    assert not scheduled(plan([Task(title="30%", priority=0, size="XL")], 0.0, cfg))


@pytest.mark.parametrize("used", [None, 0.0], ids=["usage unknown", "usage known"])
def test_zero_share_provider_gets_nothing(used):
    cfg = make_config(("claude",))
    cfg.providers["claude"].share_pct = 0
    assert not scheduled(plan([Task(title="x", priority=0)], used, cfg))


def test_reserve_is_part_of_the_share():
    """Share 20, excluded 5, reserve 10: 5% for normal work and 15% at most for urgent work."""
    cfg = make_config(("claude",))
    cfg.providers["claude"].share_pct = 20
    cfg.week.excluded_pct = 5
    cfg.week.reserve_pct = 10
    assert plan([], 0.0, cfg).providers[0].plannable == pytest.approx(0.05)
    assert not scheduled(plan([Task(title="6%", priority=2)], 0.0, cfg))
    urgent = [Task(title="15%", priority=0, size="L"), Task(title="2% more", priority=0, size="S")]
    p = plan(urgent, 0.0, cfg)
    assert sum(a.cost for a in scheduled(p)) <= 0.15 + 1e-9
    assert len(scheduled(p)) == 1


def test_no_mix_of_tasks_breaks_a_limit():
    rng = random.Random(4)
    for _ in range(200):
        cfg = make_config(("claude",), side=ProjectConfig(cap_pct=rng.choice([0, 10, 40])))
        cfg.providers["claude"].share_pct = rng.choice([0, 20, 60, 100])
        cfg.week.excluded_pct = rng.choice([0, 15])
        cfg.week.reserve_pct = rng.choice([0, 10, 50])
        used = rng.choice([0.0, 0.3, 0.85, 1.0])
        tasks = [
            Task(
                id=f"t{i}",
                title="x",
                project=rng.choice(["side", "main"]),
                priority=rng.randrange(4),
                size=rng.choice(["S", "M", "L", "XL"]),
                tier=rng.choice(["low", "mid", "high"]),
            )
            for i in range(8)
        ]
        work = scheduled(plan(tasks, used, cfg))
        hard = max(0, cfg.providers["claude"].share_pct - cfg.week.excluded_pct) / 100
        assert sum(a.cost for a in work) <= max(0, hard - used) + 1e-6
        side = sum(a.cost for a in work if a.project == "side")
        assert side <= cfg.projects["side"].cap_pct / 100 + 1e-6
        assert len({a.task_id for a in work}) == len(work)


@pytest.mark.parametrize(
    "text",
    [
        "week: {reserve_pct: -5}",
        "week: {excluded_pct: 101}",
        "projects: {side: {cap_pct: -1}}",
        "providers: {claude: {share_pct: 250}}",
        "providers: {openai-api: {monthly_budget_usd: -10}}",
        "costs: {subscription: {S: -0.1}}",
    ],
)
def test_impossible_settings_are_rejected(text):
    paths.config_file().write_text(text, encoding="utf-8")
    with pytest.raises(ValidationError):
        config_mod.load()
    with pytest.raises(service.PlanUnavailable, match="config.yaml"):
        service.current_plan()
