"""Pay-as-you-go API spend via the providers' official Admin APIs (month to date)."""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any

import httpx

from agent_manager import __version__
from agent_manager.config import ProviderConfig
from agent_manager.models import ProviderUsage, Quality, now
from agent_manager.providers import manual
from agent_manager.providers._util import month_start, month_window

ANTHROPIC_COST_URL = "https://api.anthropic.com/v1/organizations/cost_report"
OPENAI_COST_URL = "https://api.openai.com/v1/organization/costs"
MAX_PAGES = 20


def _key(cfg: ProviderConfig) -> str | None:
    return os.environ.get(cfg.admin_key_env) if cfg.admin_key_env else None


def anthropic_month_spend(key: str, at: datetime, client: httpx.Client | None = None) -> float:
    client = client or httpx.Client(timeout=20)
    params: dict[str, Any] = {
        "starting_at": month_start(at).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bucket_width": "1d",
        "limit": 31,
    }
    headers = {
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
        "User-Agent": f"agent-manager/{__version__}",
    }
    total_cents = 0.0
    for _ in range(MAX_PAGES):
        resp = client.get(ANTHROPIC_COST_URL, params=params, headers=headers)
        resp.raise_for_status()
        body = resp.json()
        total_cents += sum_anthropic_costs(body)
        if not body.get("has_more") or not body.get("next_page"):
            break
        params["page"] = body["next_page"]
    return total_cents / 100.0


def sum_anthropic_costs(body: dict[str, Any]) -> float:
    """Amounts are decimal strings in cents."""
    total = 0.0
    for bucket in body.get("data") or []:
        for r in bucket.get("results") or []:
            amount = r.get("amount")
            if isinstance(amount, dict):
                amount = amount.get("value")
            try:
                total += float(amount)
            except (TypeError, ValueError):
                continue
    return total


def openai_month_spend(key: str, at: datetime, client: httpx.Client | None = None) -> float:
    client = client or httpx.Client(timeout=20)
    params: dict[str, Any] = {
        "start_time": int(month_start(at).timestamp()),
        "bucket_width": "1d",
        "limit": 31,
    }
    headers = {"Authorization": f"Bearer {key}", "User-Agent": f"agent-manager/{__version__}"}
    total = 0.0
    for _ in range(MAX_PAGES):
        resp = client.get(OPENAI_COST_URL, params=params, headers=headers)
        resp.raise_for_status()
        body = resp.json()
        total += sum_openai_costs(body)
        if not body.get("has_more") or not body.get("next_page"):
            break
        params["page"] = body["next_page"]
    return total


def sum_openai_costs(body: dict[str, Any]) -> float:
    """Amounts are USD values under results[].amount.value."""
    total = 0.0
    for bucket in body.get("data") or []:
        for r in bucket.get("results") or []:
            amount = r.get("amount") or {}
            value = amount.get("value") if isinstance(amount, dict) else amount
            try:
                total += float(value)
            except (TypeError, ValueError):
                continue
    return total


def _collect(name: str, cfg: ProviderConfig, fetch, source: str) -> ProviderUsage:
    at = now()
    errors: list[str] = []
    if not cfg.monthly_budget_usd:
        errors.append("monthly_budget_usd is not set")
        return manual.unknown(name, cfg, errors)
    key = _key(cfg)
    if key:
        try:
            spent = fetch(key, at)
            return ProviderUsage(
                provider=name,
                kind="api",
                quality=Quality.EXACT,
                source=source,
                spent_usd=spent,
                budget_usd=cfg.monthly_budget_usd,
                windows=[month_window(spent, cfg.monthly_budget_usd, at)],
            )
        except Exception as exc:
            errors.append(f"{source}: {exc}")
    else:
        errors.append(f"set {cfg.admin_key_env} to an Admin API key for exact spend")
    result = manual.from_manual(name, cfg)
    if result is None:
        return manual.unknown(name, cfg, errors)
    result.errors = errors
    return result


def collect_anthropic(name: str, cfg: ProviderConfig) -> ProviderUsage:
    return _collect(name, cfg, anthropic_month_spend, "anthropic-admin-cost-report")


def collect_openai(name: str, cfg: ProviderConfig) -> ProviderUsage:
    return _collect(name, cfg, openai_month_spend, "openai-admin-costs")
