"""How long a usage reading may be trusted, provider by provider (roadmap R03)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from agent_manager import collector, store
from agent_manager.models import Freshness, ProviderUsage, Quality, Task, Window, now
from agent_manager.planner import make_plan
from agent_manager.providers import manual
from tests.conftest import WEEK, make_config


def reading(name="claude", used=0.8, age=timedelta(0), resets_in=timedelta(days=3), **kw):
    """An exact weekly reading measured `age` ago; `resets_in` is relative to now."""
    kw.setdefault("quality", Quality.EXACT)
    return ProviderUsage(
        provider=name,
        source="test",
        fetched_at=now() - age,
        windows=[
            Window(name="weekly", used=used, resets_at=now() + resets_in, length_seconds=WEEK)
        ],
        **kw,
    )


@pytest.fixture
def probes(monkeypatch):
    """Replace the vendor collectors. probes.results[name] is what a live read returns."""

    class Probes:
        results: dict[str, ProviderUsage] = {}
        calls: list[str] = []

    p = Probes()
    p.results, p.calls = {}, []

    def collector_for(name, cfg):
        def run(name, cfg):
            p.calls.append(name)
            failed = ProviderUsage(provider=name, quality=Quality.UNKNOWN, errors=["offline"])
            return p.results.get(name, failed)

        return run

    monkeypatch.setattr(collector, "collector_for", collector_for)
    return p


def test_a_fresh_provider_does_not_hide_an_old_one(probes):
    store.save_usage([reading("claude", age=timedelta(days=20)), reading("codex", 0.1)])
    probes.results["claude"] = reading("claude", 0.3)
    by = {u.provider: u for u in collector.cached_or_collect(make_config())}
    assert probes.calls == ["claude"]  # only the stale one is re-read
    assert by["claude"].budget_window().used == 0.3
    assert by["codex"].budget_window().used == 0.1


def test_failed_read_before_the_reset_keeps_the_number_but_not_the_trust(probes):
    old = reading(used=0.8, age=timedelta(hours=2))
    store.save_usage([old])
    u = collector.cached_or_collect(make_config(("claude",)))[0]
    assert u.quality == Quality.EXACT  # how it was measured does not change
    assert u.fetched_at == old.fetched_at  # nor when
    assert u.budget_window().used == 0.8
    assert u.freshness(now()) == Freshness.STALE
    assert not u.confirmed(now())


def test_failed_read_after_the_reset_is_not_an_exact_zero(probes):
    store.save_usage([reading(used=0.8, age=timedelta(hours=2), resets_in=-timedelta(hours=1))])
    u = collector.cached_or_collect(make_config(("claude",)))[0]
    w = u.budget_window()
    assert w.reset_inferred and w.last_used == 0.8
    assert w.resets_at > now()
    assert u.freshness(now()) == Freshness.RESET_UNVERIFIED
    assert not u.confirmed(now())
    # ... and it stays unverified through later failed attempts.
    again = collector.collect(make_config(("claude",)))[0]
    assert again.freshness(now()) == Freshness.RESET_UNVERIFIED
    assert again.budget_window().last_used == 0.8


def test_crossing_a_reset_makes_a_recent_reading_due(probes):
    u = reading(age=timedelta(minutes=2), resets_in=-timedelta(minutes=1))
    u.checked_at = u.fetched_at
    store.save_usage([u])
    probes.results["claude"] = reading(used=0.0)
    out = collector.cached_or_collect(make_config(("claude",)))[0]
    assert probes.calls == ["claude"]
    assert out.confirmed(now())


def test_a_failing_provider_is_not_probed_on_every_call(probes):
    store.save_usage([reading(age=timedelta(hours=2))])
    cfg = make_config(("claude",))
    collector.cached_or_collect(cfg)
    out = collector.cached_or_collect(cfg)[0]
    assert probes.calls == ["claude"]
    assert out.freshness(now()) == Freshness.STALE


def test_older_snapshot_does_not_replace_a_newer_reading(probes):
    """Codex falls back to session logs, whose last number can predate our last live read."""
    store.save_usage([reading("codex", 0.6, age=timedelta(hours=1))])
    probes.results["codex"] = reading("codex", 0.2, age=timedelta(days=2))
    out = collector.collect(make_config(("codex",)))[0]
    assert out.budget_window().used == 0.6
    assert out.freshness(now()) == Freshness.STALE


def test_reading_from_the_future_is_not_trusted(probes):
    u = reading(age=-timedelta(hours=3))  # the clock was set back since
    assert u.freshness(now()) == Freshness.STALE
    assert collector.needs_refresh(u, now())
    fresh = ProviderUsage(provider="claude", errors=["offline"])
    assert collector._reuse_last_good(fresh, u) is fresh


def test_newer_manual_reading_wins_and_older_one_does_not(probes):
    cfg = make_config(("claude",))
    store.save_usage([reading(used=0.8, age=timedelta(hours=2))])
    store.set_manual("claude", {"weekly_pct": 55})
    probes.results["claude"] = manual.from_manual("claude", cfg.providers["claude"])
    out = collector.collect(cfg)[0]
    assert (out.quality, out.budget_window().used) == (Quality.MANUAL, 0.55)
    assert out.confirmed(now())

    store.save_usage([reading(used=0.8, age=timedelta(hours=2))])
    entry = store.get_manual("claude")
    entry["entered_at"] = (now() - timedelta(hours=5)).isoformat()
    store.write_json(collector.store.paths.manual_usage_file(), {"claude": entry})
    probes.results["claude"] = manual.from_manual("claude", cfg.providers["claude"])
    assert collector.collect(cfg)[0].budget_window().used == 0.8


def test_entering_a_manual_reading_makes_the_provider_due(probes):
    u = reading(age=timedelta(minutes=1))
    u.checked_at = u.fetched_at
    assert not collector.needs_refresh(u, now())
    store.set_manual("claude", {"weekly_pct": 55})
    assert collector.needs_refresh(u, now())


def test_manual_reading_keeps_its_own_age():
    cfg = make_config(("claude",)).providers["claude"]
    entered = now() - timedelta(days=2)
    store.write_json(
        store.paths.manual_usage_file(),
        {"claude": {"weekly_pct": 40, "entered_at": entered.isoformat()}},
    )
    u = manual.from_manual("claude", cfg)
    assert u.fetched_at == entered
    assert u.freshness(now()) == Freshness.STALE


def test_manual_api_spend_from_last_month_is_unverified():
    cfg = make_config(("openai-api",)).providers["openai-api"]
    entered = now() - timedelta(days=40)
    store.write_json(
        store.paths.manual_usage_file(),
        {"openai-api": {"spent_usd": 25, "entered_at": entered.isoformat()}},
    )
    u = manual.from_manual("openai-api", cfg)
    assert u.spent_usd == 0
    assert u.window("monthly").last_used == pytest.approx(0.5)
    assert u.freshness(now()) == Freshness.RESET_UNVERIFIED


@pytest.mark.parametrize(
    ("usage", "confirmed"),
    [
        (reading(used=0.1), True),
        (reading(used=0.1, age=timedelta(hours=2)), False),
        (reading(used=0.1, age=timedelta(hours=2), resets_in=-timedelta(hours=1)), False),
        (reading(used=0.1, quality=Quality.ESTIMATED), False),
        (ProviderUsage(provider="claude"), False),
    ],
    ids=["live", "stale", "reset", "estimated", "unknown"],
)
def test_only_a_current_measurement_confirms_an_assignment(usage, confirmed):
    plan = make_plan(make_config(("claude",)), [usage], [Task(title="x", priority=0)])
    assert plan.today[0].confirmed is confirmed


def test_text_outputs_never_call_an_unverified_reading_live():
    from agent_manager import render

    usage = reading(used=0.8, age=timedelta(hours=2), resets_in=-timedelta(hours=1))
    plan = make_plan(make_config(("claude",)), [usage], [Task(title="x", priority=0)])
    text = render.to_markdown(plan)
    row = next(line for line in text.splitlines() if line.startswith("| Claude"))
    assert "reset, not re-read" in row and "was 80%" in row and "live" not in row
    assert "UNCONFIRMED **x**" in text
