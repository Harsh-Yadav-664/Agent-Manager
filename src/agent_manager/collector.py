"""Collect usage from every enabled provider in parallel, with last-known-good fallback."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta

from agent_manager import store
from agent_manager.config import Config, ProviderConfig
from agent_manager.models import ProviderUsage, Quality, Window, now
from agent_manager.providers import collector_for
from agent_manager.providers._util import roll_forward

LAST_GOOD_MAX_AGE = timedelta(days=7)
COLLECT_TIMEOUT = 45.0


def _reuse_last_good(fresh: ProviderUsage, previous: ProviderUsage | None) -> ProviderUsage:
    """If the live read failed, keep the previous exact reading (usage only grows until reset)."""
    if fresh.quality == Quality.EXACT or previous is None:
        return fresh
    if previous.quality != Quality.EXACT:
        return fresh
    at = now()
    if at - previous.fetched_at > LAST_GOOD_MAX_AGE:
        return fresh
    if fresh.quality == Quality.MANUAL and fresh.fetched_at > previous.fetched_at:
        return fresh  # a newer manual reading wins
    windows: list[Window] = []
    for w in previous.windows:
        if w.resets_at is not None and w.resets_at <= at:
            if not w.length_seconds:
                continue
            w = w.model_copy(
                update={"used": 0.0, "resets_at": roll_forward(w.resets_at, w.length_seconds, at)}
            )
        windows.append(w)
    if not windows:
        return fresh
    age = int((at - previous.fetched_at).total_seconds() // 60)
    return previous.model_copy(
        update={
            "windows": windows,
            "errors": fresh.errors,
            "details": {**previous.details, "stale_minutes": age, "live_read_failed": True},
        }
    )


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
        except TimeoutError:
            pass
        for fut, name in futures.items():
            if name not in results:
                fut.cancel()
                fresh = ProviderUsage(provider=name, quality=Quality.UNKNOWN, errors=["timed out"])
                results[name] = _reuse_last_good(fresh, previous.get(name))
    merged = {**{k: v for k, v in previous.items() if k in config.providers}, **results}
    ordered = [merged[n] for n in config.providers if n in merged and config.providers[n].enabled]
    store.save_usage(ordered)
    return ordered


def cached_or_collect(
    config: Config, max_age: timedelta = timedelta(minutes=10)
) -> list[ProviderUsage]:
    cached = store.load_usage()
    enabled = set(config.enabled_providers())
    if cached and {u.provider for u in cached} >= enabled:
        newest = max(u.fetched_at for u in cached)
        if now() - newest < max_age:
            return [u for u in cached if u.provider in enabled]
    return collect(config)
