"""Usage collectors. Each provider tries its sources in order and labels the result's quality."""

from __future__ import annotations

from collections.abc import Callable

from agent_manager.config import ProviderConfig
from agent_manager.models import ProviderUsage

Collector = Callable[[str, ProviderConfig], ProviderUsage]


def registry() -> dict[str, Collector]:
    from agent_manager.providers import antigravity, api, claude, codex

    return {
        "claude": claude.collect,
        "codex": codex.collect,
        "antigravity": antigravity.collect,
        "anthropic-api": api.collect_anthropic,
        "openai-api": api.collect_openai,
    }


def collector_for(name: str, cfg: ProviderConfig) -> Collector:
    from agent_manager.providers import manual

    found = registry().get(name)
    if found:
        return found
    return manual.collect_api if cfg.kind == "api" else manual.collect_subscription
