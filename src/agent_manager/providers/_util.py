"""Helpers shared by provider collectors."""

from __future__ import annotations

import calendar
import json
import os
import subprocess
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from agent_manager.models import Window

UTC = timezone.utc
FIVE_HOURS = 5 * 3600
WEEK = 7 * 24 * 3600
# Without this, a background run on Windows flashes a console window for every command.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def cli_probes_enabled() -> bool:
    """Vendor CLI probes (claude/agy /usage) can be switched off, e.g. in tests or CI."""
    return os.environ.get("AGM_DISABLE_CLI_PROBES", "").lower() not in ("1", "true", "yes")


def parse_time(value: Any) -> datetime | None:
    """Accept epoch seconds/milliseconds or ISO-8601 strings."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        if v > 1e12:  # milliseconds
            v /= 1000.0
        try:
            return datetime.fromtimestamp(v, UTC)
        except (OverflowError, OSError, ValueError):  # Windows refuses years after 3000
            return None
    if isinstance(value, str):
        s = value.strip()
        if s.replace(".", "", 1).isdigit():
            return parse_time(float(s))
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    return None


def pct_to_fraction(value: Any) -> float | None:
    """Convert a 0-100 percentage to a 0-1 fraction."""
    if value is None:
        return None
    try:
        return float(value) / 100.0
    except (TypeError, ValueError):
        return None


def window_name_for_minutes(minutes: float | None) -> str:
    if minutes is None:
        return "unknown"
    if minutes <= 6 * 60:
        return "5h"
    if 6 * 24 * 60 <= minutes <= 8 * 24 * 60:
        return "weekly"
    if minutes >= 27 * 24 * 60:
        return "monthly"
    return f"{int(minutes)}m"


def roll_forward(resets_at: datetime | None, length_seconds: int, at: datetime) -> datetime | None:
    """If a window's reset time has passed, advance it by whole window lengths."""
    if resets_at is None:
        return None
    if resets_at > at:
        return resets_at
    steps = int((at - resets_at).total_seconds() // length_seconds) + 1
    return resets_at + timedelta(seconds=steps * length_seconds)


def month_window(spent: float, budget: float, at: datetime) -> Window:
    start = at.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    days = calendar.monthrange(start.year, start.month)[1]
    end = start + timedelta(days=days)
    used = spent / budget if budget > 0 else 0.0
    return Window(
        name="monthly",
        used=used,
        resets_at=end,
        length_seconds=int((end - start).total_seconds()),
        label=f"${spent:,.2f} of ${budget:,.2f}",
    )


def month_start(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    yield obj
    except OSError:
        return


def tail_lines(path: Path, max_bytes: int = 2_000_000) -> list[str]:
    """Read the last part of a (possibly large) text file."""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()  # drop partial line
            data = fh.read()
    except OSError:
        return []
    return data.decode("utf-8", errors="replace").splitlines()


def dig(obj: Any, *keys: str, default: Any = None) -> Any:
    cur = obj
    for k in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k)
        if cur is None:
            return default
    return cur
