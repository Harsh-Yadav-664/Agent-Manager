"""Collect usage from every enabled provider in parallel, with last-known-good fallback."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout  # not the builtin before 3.11
from datetime import datetime, timedelta

from agent_manager import launcher, store
from agent_manager.config import Config, ProviderConfig
from agent_manager.models import CLOCK_SKEW, Freshness, ProviderUsage, Quality, now
from agent_manager.providers import collector_for
from agent_manager.providers._util import parse_time

LAST_GOOD_MAX_AGE = timedelta(days=7)
COLLECT_TIMEOUT = 45.0
MAX_AGE = timedelta(minutes=10)  # re-read a provider after this long


def _reuse_last_good(fresh: ProviderUsage, previous: ProviderUsage | None) -> ProviderUsage:
    """Keep the previous exact reading when the live read failed or only found older numbers.

    Usage only grows until the reset, so an old reading is still a useful lower bound. It keeps its
    own quality and measurement time and is marked `live_read_failed`; see `freshness()`.
    """
    at = now()
    if previous is None or previous.quality != Quality.EXACT:
        return fresh
    age = at - previous.fetched_at
    if age > LAST_GOOD_MAX_AGE or age < -CLOCK_SKEW:
        return fresh
    if fresh.quality in (Quality.EXACT, Quality.MANUAL) and fresh.fetched_at >= previous.fetched_at:
        return fresh
    aged = previous.as_of(at)
    if (
        aged.freshness(at) == Freshness.RESET_UNVERIFIED
        and fresh.known
        and fresh.freshness(at) != Freshness.RESET_UNVERIFIED
    ):
        return fresh  # an estimate of the new window beats an exact reading of the old one
    return aged.model_copy(
        update={
            "errors": fresh.errors or previous.errors,
            "details": {**previous.details, "live_read_failed": True},
        }
    )


def needs_refresh(usage: ProviderUsage, at: datetime, max_age: timedelta = MAX_AGE) -> bool:
    """Whether one provider is due for another read, judged on its own."""
    checked = usage.checked_at or usage.fetched_at
    if at - checked >= max_age or checked - at > CLOCK_SKEW:
        return True
    # It was live when read and has since gone stale or crossed a reset.
    if usage.confirmed(checked) and not usage.confirmed(at):
        return True
    entry = store.get_manual(usage.provider)
    if entry is None:
        return usage.quality == Quality.MANUAL  # cleared by the user
    entered = parse_time(entry.get("entered_at"))
    return entered is not None and entered > checked


def collect_one(name: str, cfg: ProviderConfig) -> ProviderUsage:
    try:
        usage = collector_for(name, cfg)(name, cfg)
    except Exception as exc:  # a provider must never break the whole run
        usage = ProviderUsage(
            provider=name,
            kind=cfg.kind,
            quality=Quality.UNKNOWN,
            errors=[f"collector crashed: {exc}"],
        )
    usage.provider = name
    usage.kind = cfg.kind
    # No reading and no CLI: nothing says this agent exists here. A desktop app or a manual
    # reading does, so a missing CLI alone is not enough.
    started_here = name in launcher.AGENTS or cfg.open or cfg.ask
    no_reading = not usage.known or cfg.kind == "local"
    if no_reading and started_here and launcher.find_binary(name) is None:
        usage.details["not_here"] = True
    return usage


def collect(config: Config, only: list[str] | None = None) -> list[ProviderUsage]:
    previous = {u.provider: u for u in store.load_usage()}
    providers = {k: v for k, v in config.enabled_providers().items() if only is None or k in only}
    results: dict[str, ProviderUsage] = {}
    with ThreadPoolExecutor(max_workers=max(1, len(providers))) as pool:
        futures = {pool.submit(collect_one, n, c): n for n, c in providers.items()}
        try:
            for fut in as_completed(futures, timeout=COLLECT_TIMEOUT):
                name = futures[fut]
                results[name] = _reuse_last_good(fut.result(), previous.get(name))
        except FuturesTimeout:
            pass
        for fut, name in futures.items():
            if name not in results:
                fut.cancel()
                fresh = ProviderUsage(provider=name, quality=Quality.UNKNOWN, errors=["timed out"])
                results[name] = _reuse_last_good(fresh, previous.get(name))
    at = now()
    for usage in results.values():
        usage.checked_at = at
    with store.locked():
        # Read again: another process may have stored other providers while we were probing.
        merged = {**{u.provider: u for u in store.load_usage()}, **results}
        ordered = [merged[n] for n in config.enabled_providers() if n in merged]
        store.save_usage(ordered)
    return ordered


def cached(config: Config) -> list[ProviderUsage]:
    """Last known readings of the enabled providers, aged to now. Never runs a probe."""
    at = now()
    known = {u.provider: u for u in store.load_usage()}
    return [known[n].as_of(at) for n in config.enabled_providers() if n in known]


def cached_or_collect(config: Config, max_age: timedelta = MAX_AGE) -> list[ProviderUsage]:
    """Cached readings, re-reading only the providers that are due."""
    at = now()
    known = {u.provider: u for u in store.load_usage()}
    due = [
        n
        for n in config.enabled_providers()
        if n not in known or needs_refresh(known[n], at, max_age)
    ]
    return collect(config, only=due) if due else cached(config)
