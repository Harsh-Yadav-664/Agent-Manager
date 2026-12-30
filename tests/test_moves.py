"""Flexible work makes way for a task only one agent can do (roadmap R08)."""

from __future__ import annotations

import random
import time

import pytest

from agent_manager.config import ProjectConfig
from agent_manager.models import Task
from agent_manager.planner import _plan_in_order, changes, make_plan
from tests.conftest import NOW, make_config, sub_usage

ONE_FITS = [("claude", 0.82), ("codex", 0.83)]  # 8% and 7% to plan with; a medium task needs 6%


def plan(tasks, used=ONE_FITS, days=1, cfg=None, **kw):
    usages = [sub_usage(n, u, days, **kw) for n, u in used]
    return make_plan(cfg or make_config([n for n, _ in used]), usages, tasks, NOW)


def where(p):
    return {a.task_id: a.provider for a in p.today + p.this_window}


def flexible(**kw):
    return Task(**{"id": "flex", "title": "flexible", "priority": 1, **kw})


def limited(**kw):
    return Task(**{"id": "only", "title": "only Claude", "agents": ["claude"], **kw})


def test_a_flexible_task_moves_so_both_fit():
    p = plan([flexible(), limited()])
    assert where(p) == {"flex": "codex", "only": "claude"} and not p.deferred
    moved = next(a for a in p.today if a.task_id == "flex")
    assert "make room for 'only Claude'" in moved.reason


@pytest.mark.parametrize(
    "task",
    [
        flexible(agents=["claude"]),  # the user chose the agent
        flexible(status="doing", agent="claude"),  # already running there
    ],
)
def test_some_tasks_stay_put(task):
    p = plan([task, limited()])
    assert where(p) == {"flex": "claude"}
    assert p.deferred[0].task_id == "only"


def test_nothing_moves_when_the_other_agent_is_full():
    p = plan([flexible(), limited()], used=[("claude", 0.82), ("codex", 0.88)])
    assert where(p) == {"flex": "claude"}


def test_nothing_moves_to_an_agent_that_cannot_start_now():
    usages = [sub_usage("claude", 0.82, 1), sub_usage("codex", 0.83, 1, short=1.0)]
    p = make_plan(make_config(), usages, [flexible(), limited()], NOW)
    assert where(p) == {"flex": "claude"}


def test_a_move_respects_the_project_cap():
    cfg = make_config(small=ProjectConfig(cap_pct=5))
    p = plan([flexible(), limited(project="small")], cfg=cfg)
    assert where(p) == {"flex": "claude"}  # moving it would not have helped


def random_case(rng):
    names = ["claude", "codex", "antigravity"]
    cfg = make_config(names, a=ProjectConfig(cap_pct=rng.choice([None, 6, 15])))
    usages = [
        sub_usage(n, rng.uniform(0, 1), rng.randint(1, 6), rng.choice([None, 0.2, 1.0]))
        for n in names
    ]
    tasks = [
        Task(
            id=f"t{i}",
            title=f"t{i}",
            project=rng.choice(["a", "b"]),
            priority=rng.randint(0, 3),
            size=rng.choice("SML"),
            tier=rng.choice(["low", "mid", "high"]),
            agents=rng.choice([[], [], [rng.choice(names)]]),
            created_at=NOW,
        )
        for i in range(rng.randint(1, 12))
    ]
    return cfg, usages, tasks


def test_random_plans_keep_every_promise():
    rng = random.Random(8)
    moved = 0
    for _ in range(150):
        cfg, usages, tasks = random_case(rng)
        p = make_plan(cfg, usages, tasks, NOW)
        simple = _plan_in_order(cfg, usages, tasks, NOW, {})
        assert p == make_plan(cfg, usages, tasks, NOW)  # same input, same plan
        assert not any(c.worse for c in changes(simple, p))
        assert len(p.deferred) <= len(simple.deferred)
        moved += len(p.deferred) < len(simple.deferred)

        placed = p.today + p.this_window
        ids = [a.task_id for a in placed] + [d.task_id for d in p.deferred]
        assert sorted(ids) == sorted(t.id for t in tasks)
        by_id = {t.id: t for t in tasks}
        for name in cfg.enabled_providers():
            mine = [a for a in placed if a.provider == name]
            used = next(u for u in usages if u.provider == name).budget_window().used
            assert not mine or used + sum(a.cost for a in mine) <= 1 + 1e-6
            normal = sum(a.cost for a in mine if not a.uses_reserve)
            assert not mine or normal <= max(0.0, 0.9 - used) + 1e-6
            cap = cfg.projects["a"].cap_pct
            spent = sum(a.cost for a in mine if a.project == "a")
            assert cap is None or spent <= cap / 100 + 1e-6
        assert all(
            not by_id[a.task_id].agents or a.provider in by_id[a.task_id].agents for a in placed
        )
    assert moved  # the cases do exercise moving


def test_planning_stays_fast_with_a_long_list():
    tasks = [Task(title=str(i), agents=[] if i % 2 else ["claude"]) for i in range(80)]
    start = time.perf_counter()
    plan(tasks)
    assert time.perf_counter() - start < 5
