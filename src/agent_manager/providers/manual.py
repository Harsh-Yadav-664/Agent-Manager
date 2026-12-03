"""Manual readings entered with `agm usage set` (fallback for every provider)."""

from __future__ import annotations

from agent_manager import store
from agent_manager.config import ProviderConfig
from agent_manager.models import ProviderUsage, Quality, Window, now
from agent_manager.providers._util import FIVE_HOURS, WEEK, month_window, parse_time, roll_forward


def from_manual(name: str, cfg: ProviderConfig) -> ProviderUsage | None:
    data = store.get_manual(name)
    if not data:
        return None
    at = now()
    usage = ProviderUsage(provider=name, kind=cfg.kind, quality=Quality.MANUAL, source="manual")
    if cfg.kind == "api":
        spent = data.get("spent_usd")
        if spent is None or not cfg.monthly_budget_usd:
            return None
        entered = parse_time(data.get("entered_at")) or at
        if entered.month != at.month or entered.year != at.year:
            spent = 0.0  # new month since the reading
        usage.spent_usd = float(spent)
        usage.budget_usd = cfg.monthly_budget_usd
        usage.windows.append(month_window(float(spent), cfg.monthly_budget_usd, at))
        return usage

    for key, name_, length in (("weekly", "weekly", WEEK), ("five_hour", "5h", FIVE_HOURS)):
        pct = data.get(f"{key}_pct")
        if pct is None:
            continue
        resets = parse_time(data.get(f"{key}_resets_at"))
        used = float(pct) / 100.0
        if resets is not None and resets <= at:
            # The window reset after this reading; old usage no longer counts.
            resets = roll_forward(resets, length, at)
            used = 0.0
            usage.details[f"{key}_note"] = "manual reading expired at reset"
        usage.windows.append(Window(name=name_, used=used, resets_at=resets, length_seconds=length))
    return usage if usage.windows else None


def unknown(name: str, cfg: ProviderConfig, errors: list[str] | None = None) -> ProviderUsage:
    return ProviderUsage(provider=name, kind=cfg.kind, quality=Quality.UNKNOWN, errors=errors or [])


def collect_subscription(name: str, cfg: ProviderConfig) -> ProviderUsage:
    return from_manual(name, cfg) or unknown(name, cfg, ["no automatic source for this provider"])


def collect_api(name: str, cfg: ProviderConfig) -> ProviderUsage:
    return from_manual(name, cfg) or unknown(name, cfg, ["no automatic source for this provider"])
