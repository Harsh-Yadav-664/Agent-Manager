from __future__ import annotations

from datetime import timedelta

from agent_manager import store
from agent_manager.config import ProjectConfig
from agent_manager.models import ProviderUsage, Quality, Task
from agent_manager.planner import make_plan
from tests.conftest import NOW, make_config, sub_usage


def test_deadline_task_is_scheduled_first_and_today():
    cfg = make_config(providers=("claude",))
    tasks = [
        Task(id="later", title="nice to have", priority=1, size="M"),
        Task(id="due", title="assignment", priority=2, size="M", deadline=NOW + timedelta(days=1)),
    ]
    plan = make_plan(cfg, [sub_usage("claude", 0.2, 5)], tasks, at=NOW)
    assert [a.task_id for a in plan.today][0] == "due"
    assert plan.today[0].when == "today"


def test_p0_without_deadline_beats_p1_with_far_deadline():
    cfg = make_config(providers=("claude",))
    tasks = [
        Task(id="p1", title="b", priority=1, deadline=NOW + timedelta(days=6)),
        Task(id="p0", title="a", priority=0),
    ]
    plan = make_plan(cfg, [sub_usage("claude", 0.1, 6)], tasks, at=NOW)
    order = [a.task_id for a in plan.today + plan.this_window]
    assert order.index("p0") < order.index("p1")


def test_project_cap_blocks_one_project_eating_the_week():
    cfg = make_config(providers=("claude",), kaggle=ProjectConfig(cap_pct=20))
    tasks = [Task(id=f"k{i}", title=f"k{i}", project="kaggle", size="L") for i in range(3)]
    tasks.append(Task(id="other", title="assignment", project="college", size="L"))
    plan = make_plan(cfg, [sub_usage("claude", 0.0, 6)], tasks, at=NOW)
    planned = {a.task_id for a in plan.today + plan.this_window}
    assert "other" in planned
    kaggle_planned = [t for t in planned if t.startswith("k")]
    assert len(kaggle_planned) == 1  # 15% each, cap 20%
    assert any("project cap" in r for d in plan.deferred for r in d.reasons)


def test_reserve_only_used_for_urgent_work():
    cfg = make_config(providers=("claude",))
    cfg.week.reserve_pct = 20
    # 75% used: plannable = 80 - 75 = 5%; reserve gives 20% more.
    usage = sub_usage("claude", 0.75, 3)
    tasks = [
        Task(
            id="urgent",
            title="due tomorrow",
            priority=0,
            size="L",
            deadline=NOW + timedelta(days=1),
        ),
        Task(id="backlog", title="refactor", priority=3, size="L"),
    ]
    plan = make_plan(cfg, [usage], tasks, at=NOW)
    urgent = next(a for a in plan.today if a.task_id == "urgent")
    assert urgent.uses_reserve
    assert any(d.task_id == "backlog" for d in plan.deferred)
    assert any(a.kind == "reserve-used" for a in plan.alerts)


def test_deadline_at_risk_alert_when_nothing_fits():
    cfg = make_config(providers=("claude",))
    tasks = [
        Task(
            id="x",
            title="big",
            priority=0,
            size="XL",
            tier="high",
            deadline=NOW + timedelta(hours=10),
        )
    ]
    plan = make_plan(cfg, [sub_usage("claude", 0.95, 2)], tasks, at=NOW)
    assert plan.deferred and plan.deferred[0].at_risk
    assert plan.alerts[0].level == "critical"


def test_picks_agent_with_most_headroom_per_day():
    cfg = make_config(providers=("claude", "codex"))
    usages = [sub_usage("claude", 0.85, 5), sub_usage("codex", 0.1, 2)]
    plan = make_plan(cfg, usages, [Task(id="t", title="t")], at=NOW)
    assert plan.today[0].provider == "codex"


def test_task_agent_restriction_respected():
    cfg = make_config(providers=("claude", "codex"))
    usages = [sub_usage("claude", 0.0, 5), sub_usage("codex", 0.5, 2)]
    plan = make_plan(cfg, usages, [Task(id="t", title="t", agents=["codex"], size="S")], at=NOW)
    assert plan.today[0].provider == "codex"


def test_hot_short_window_routes_elsewhere_and_alerts():
    cfg = make_config(providers=("claude", "codex"))
    usages = [sub_usage("claude", 0.2, 5, short=0.95), sub_usage("codex", 0.3, 5)]
    plan = make_plan(cfg, usages, [Task(id="t", title="t")], at=NOW)
    assert plan.today[0].provider == "codex"
    assert any(a.kind == "short-window-hot" for a in plan.alerts)


def test_unknown_usage_still_plans_by_priority():
    cfg = make_config(providers=("claude",))
    unknown = ProviderUsage(provider="claude", quality=Quality.UNKNOWN)
    tasks = [Task(id="b", title="b", priority=3), Task(id="a", title="a", priority=1)]
    plan = make_plan(cfg, [unknown], tasks, at=NOW)
    assert [a.task_id for a in plan.today] == ["a", "b"]
    assert all(a.cost is None for a in plan.today)
    assert any(a.kind == "usage-unknown" for a in plan.alerts)


def test_pacing_moves_extra_work_to_later():
    cfg = make_config(providers=("claude",))
    tasks = [Task(id=f"t{i}", title=f"t{i}", priority=2, size="L") for i in range(4)]
    plan = make_plan(cfg, [sub_usage("claude", 0.0, 6.5)], tasks, at=NOW)
    # 90% plannable over 7 days ≈ 12.9%/day: only one 15% task fits today... none actually,
    # so the first goes "later"; ensure pacing applied (not everything today).
    assert len(plan.today) < 4
    assert plan.this_window


def test_use_it_or_lose_it_alert():
    cfg = make_config(providers=("claude",))
    plan = make_plan(cfg, [sub_usage("claude", 0.3, 1)], [], at=NOW)
    assert any(a.kind == "use-it-or-lose-it" for a in plan.alerts)


def test_paused_and_blocked_are_listed_not_planned():
    cfg = make_config(providers=("claude",), side=ProjectConfig(paused=True))
    tasks = [Task(id="p", title="p", project="side"), Task(id="b", title="b", status="blocked")]
    plan = make_plan(cfg, [sub_usage("claude", 0.1, 5)], tasks, at=NOW)
    assert not plan.today and not plan.this_window
    assert plan.paused and plan.blocked


def test_api_provider_budget_in_usd():
    cfg = make_config(providers=("anthropic-api",))
    cfg.providers["anthropic-api"].monthly_budget_usd = 10.0
    from agent_manager.providers._util import month_window

    usage = ProviderUsage(
        provider="anthropic-api",
        kind="api",
        quality=Quality.EXACT,
        windows=[month_window(8.0, 10.0, NOW)],
    )
    tasks = [Task(id="a", title="a", size="M"), Task(id="b", title="b", size="M")]
    plan = make_plan(cfg, [usage], tasks, at=NOW)
    # $2 per M task on a $10 budget = 20%; only 10% plannable left (80% used, 10% reserve)
    assert not plan.today and not plan.this_window
    assert len(plan.deferred) == 2


def test_calibration_scales_costs():
    cfg = make_config(providers=("claude",))
    for n in range(store.MIN_SAMPLES):
        store.append_ledger(
            store.LedgerEntry(
                task_id=f"x{n}",
                project="p",
                provider="claude",
                tier="mid",
                size="M",
                status="done",
                planned_cost=0.06,
                actual_cost=0.12,
                sample=store.CLEAN,
            )
        )
    plan = make_plan(
        cfg, [sub_usage("claude", 0.0, 6)], [Task(id="t", title="t", size="M")], at=NOW
    )
    assert abs(plan.today[0].cost - 0.12) < 1e-9


def test_antigravity_tier_uses_matching_model_window():
    from agent_manager.models import Window

    cfg = make_config(providers=("antigravity",))
    cfg.providers["antigravity"].models = {"high": "gemini-pro-high", "low": "Gemini Flash"}
    usage = ProviderUsage(
        provider="antigravity",
        quality=Quality.EXACT,
        windows=[
            Window(
                name="model:Gemini Pro (High)",
                used=0.98,
                label="Gemini Pro (High)",
                resets_at=NOW + timedelta(hours=3),
            ),
            Window(
                name="model:Gemini Flash",
                used=0.1,
                label="Gemini Flash",
                resets_at=NOW + timedelta(hours=3),
            ),
        ],
    )
    tasks = [
        Task(id="hi", title="hi", tier="high", size="S"),
        Task(id="lo", title="lo", tier="low", size="S"),
    ]
    plan = make_plan(cfg, [usage], tasks, at=NOW)
    planned = {a.task_id for a in plan.today + plan.this_window}
    assert "lo" in planned and "hi" not in planned


def test_antigravity_weekly_group_beats_per_model_windows():
    """With a shared weekly limit known, a nearly-free per-model 5h entry must not drive the plan."""
    from agent_manager.models import Window

    cfg = make_config(providers=("antigravity",))
    usage = ProviderUsage(
        provider="antigravity",
        quality=Quality.EXACT,
        windows=[
            Window(
                name="model:Gemini 4 Hydrogen (Low)",
                used=0.0,
                label="Gemini 4 Hydrogen (Low)",
                resets_at=NOW + timedelta(hours=3),
            ),
            Window(
                name="weekly:Gemini Models",
                used=0.95,
                resets_at=NOW + timedelta(days=4),
                length_seconds=7 * 24 * 3600,
            ),
        ],
    )
    plan = make_plan(cfg, [usage], [Task(id="lo", title="lo", tier="low", size="M")], at=NOW)
    assert [d.task_id for d in plan.deferred] == ["lo"]  # weekly is (nearly) used up
