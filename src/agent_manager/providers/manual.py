"""Manual readings entered with `agm usage set` (fallback for every provider)."""

from __future__ import annotations

from agent_manager import store
from agent_manager.config import ProviderConfig
from agent_manager.models import ProviderUsage, Quality, Window, now
from agent_manager.providers._util import FIVE_HOURS, WEEK, month_window, parse_time


def from_manual(name: str, cfg: ProviderConfig) -> ProviderUsage | None:
    data = store.get_manual(name)
    if not data:
        return None
    at = now()
    entered = parse_time(data.get("entered_at")) or at
    usage = ProviderUsage(
        provider=name, kind=cfg.kind, quality=Quality.MANUAL, source="manual", fetched_at=entered
    )
    if cfg.kind == "api":
        spent = data.get("spent_usd")
        if spent is None or not cfg.monthly_budget_usd:
            return None
        # Built for the month it was entered in, so a new month shows up as an unverified reset.
        window = month_window(float(spent), cfg.monthly_budget_usd, entered)
        if window.resets_at is not None and window.resets_at <= at:
            spent = 0.0
            fresh = month_window(0.0, cfg.monthly_budget_usd, at)
            window = fresh.model_copy(update={"reset_inferred": True, "last_used": window.used})
        usage.spent_usd = float(spent)
        usage.budget_usd = cfg.monthly_budget_usd
        usage.windows.append(window)
        return usage

    for key, name_, length in (("weekly", "weekly", WEEK), ("five_hour", "5h", FIVE_HOURS)):
        pct = data.get(f"{key}_pct")
        if pct is None:
            continue
        resets = parse_time(data.get(f"{key}_resets_at"))
        window = Window(
            name=name_, used=float(pct) / 100.0, resets_at=resets, length_seconds=length
        ).rolled(at)
        if window.reset_inferred:
            usage.details[f"{key}_note"] = "manual reading expired at reset"
        usage.windows.append(window)
    return usage if usage.windows else None


def unknown(name: str, cfg: ProviderConfig, errors: list[str] | None = None) -> ProviderUsage:
    return ProviderUsage(provider=name, kind=cfg.kind, quality=Quality.UNKNOWN, errors=errors or [])


def collect_subscription(name: str, cfg: ProviderConfig) -> ProviderUsage:
    return from_manual(name, cfg) or unknown(name, cfg, ["no automatic source for this provider"])


def collect_api(name: str, cfg: ProviderConfig) -> ProviderUsage:
    return from_manual(name, cfg) or unknown(name, cfg, ["no automatic source for this provider"])
