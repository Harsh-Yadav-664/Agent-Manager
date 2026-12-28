"""Small JSON/JSONL state store: usage cache, ledger, calibration, manual readings."""

from __future__ import annotations

import json
import os
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from typing import Any

from pydantic import BaseModel, Field

from agent_manager import paths
from agent_manager.models import ProviderUsage, now


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def write_text(path: Path, text: str) -> None:
    """Atomic write so a crash or concurrent reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        _replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _replace(tmp: str, path: Path) -> None:
    """os.replace, retried: Windows refuses while another process has the target open."""
    for delay in (0.02, 0.05, 0.1, 0.2):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(delay)
    os.replace(tmp, path)


def write_json(path: Path, data: Any) -> None:
    write_text(path, json.dumps(data, indent=2, default=str))


# ---------------------------------------------------------------- usage cache


def save_usage(usages: list[ProviderUsage]) -> None:
    write_json(paths.usage_cache(), [u.model_dump(mode="json") for u in usages])


def load_usage() -> list[ProviderUsage]:
    raw = read_json(paths.usage_cache(), [])
    out: list[ProviderUsage] = []
    for item in raw or []:
        try:
            out.append(ProviderUsage.model_validate(item))
        except ValueError:
            continue
    return out


# ---------------------------------------------------------------- ledger


class LedgerEntry(BaseModel):
    ts: datetime = Field(default_factory=now)
    task_id: str
    attempt: int = 1
    project: str
    provider: str
    tier: str
    size: str
    status: str  # done | blocked | progress
    planned_cost: float | None = None  # fraction of the provider budget window
    actual_cost: float | None = None  # measured fraction (usage delta), if known
    note: str | None = None


def append_ledger(entry: LedgerEntry) -> None:
    p = paths.ledger_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(entry.model_dump_json() + "\n")


def read_ledger(since: datetime | None = None) -> list[LedgerEntry]:
    p = paths.ledger_file()
    if not p.exists():
        return []
    out: list[LedgerEntry] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            e = LedgerEntry.model_validate_json(line)
        except ValueError:
            continue
        if since is None or e.ts >= since:
            out.append(e)
    return out


def attempts(since: datetime | None = None) -> list[LedgerEntry]:
    """The last report of every attempt, so a repeated or corrected report counts once."""
    latest: dict[tuple[str, int, str], LedgerEntry] = {}
    for e in read_ledger(since):
        latest[(e.task_id, e.attempt, e.provider)] = e
    return list(latest.values())


def project_spend(project: str, provider: str, since: datetime | None) -> float:
    """Spend of a project in the current window: measured, or planned for finished work."""
    total = 0.0
    for e in attempts(since):
        if e.project != project or e.provider != provider:
            continue
        if e.actual_cost is not None:
            total += e.actual_cost  # blocked work used quota too
        elif e.status != "blocked":
            total += e.planned_cost or 0.0
    return total


def calibration_factor(provider: str, size: str | None = None) -> float:
    """Median actual/planned ratio from finished tasks; 1.0 when there is no data."""
    ratios = [
        e.actual_cost / e.planned_cost
        for e in attempts(now() - timedelta(days=60))
        if e.provider == provider
        and e.status == "done"  # blocked work says nothing about the cost of finishing
        and e.actual_cost is not None
        and e.planned_cost
        and (size is None or e.size == size)
    ]
    if len(ratios) < 2 and size is not None:
        return calibration_factor(provider, None)
    if not ratios:
        return 1.0
    return float(min(4.0, max(0.25, median(ratios))))


# ---------------------------------------------------------------- manual usage


def set_manual(provider: str, data: dict[str, Any]) -> None:
    cur = read_json(paths.manual_usage_file(), {}) or {}
    data = {**data, "entered_at": now().isoformat()}
    cur[provider] = data
    write_json(paths.manual_usage_file(), cur)


def get_manual(provider: str) -> dict[str, Any] | None:
    cur = read_json(paths.manual_usage_file(), {}) or {}
    return cur.get(provider)


def clear_manual(provider: str) -> None:
    cur = read_json(paths.manual_usage_file(), {}) or {}
    cur.pop(provider, None)
    write_json(paths.manual_usage_file(), cur)
