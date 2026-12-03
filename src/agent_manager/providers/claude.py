"""Claude subscription usage (Claude Code, claude.ai chat and Desktop share one pool).

Order: status line hook (exact, official) -> OAuth usage endpoint (exact, opt-in)
-> local transcript estimate (estimated) -> manual.
"""

from __future__ import annotations

import json
import os
import platform
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from agent_manager import __version__, paths, store
from agent_manager.config import ProviderConfig
from agent_manager.models import ProviderUsage, Quality, Window, now
from agent_manager.providers import manual
from agent_manager.providers._util import (
    FIVE_HOURS,
    WEEK,
    dig,
    iter_jsonl,
    parse_time,
    pct_to_fraction,
    roll_forward,
)

OAUTH_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
STATUSLINE_MAX_AGE = timedelta(days=7)


def claude_dir() -> Path:
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(env).expanduser() if env else paths.user_home() / ".claude"


# ------------------------------------------------------------------ status line


def parse_statusline_rate_limits(rate_limits: dict[str, Any], at: datetime) -> list[Window]:
    windows: list[Window] = []
    for key, name, length in (("five_hour", "5h", FIVE_HOURS), ("seven_day", "weekly", WEEK)):
        w = rate_limits.get(key) if isinstance(rate_limits, dict) else None
        if not isinstance(w, dict):
            continue
        used = pct_to_fraction(w.get("used_percentage", w.get("utilization")))
        resets = parse_time(w.get("resets_at"))
        if used is None:
            continue
        if resets is not None and resets <= at:
            # Window rolled over since the snapshot; usage restarted from zero.
            resets = roll_forward(resets, length, at)
            used = 0.0
        windows.append(Window(name=name, used=used, resets_at=resets, length_seconds=length))
    return windows


def from_statusline(at: datetime) -> ProviderUsage | None:
    data = store.read_json(paths.claude_statusline_cache())
    if not isinstance(data, dict) or not data.get("rate_limits"):
        return None
    received = parse_time(data.get("received_at")) or at
    if at - received > STATUSLINE_MAX_AGE:
        return None
    windows = parse_statusline_rate_limits(data["rate_limits"], at)
    if not windows:
        return None
    age_min = int((at - received).total_seconds() // 60)
    return ProviderUsage(
        provider="claude",
        quality=Quality.EXACT,
        source="claude-code-statusline",
        fetched_at=received,
        windows=windows,
        details={"snapshot_age_minutes": age_min},
    )


def record_statusline(payload: dict[str, Any]) -> None:
    """Called by the status line hook with Claude Code's JSON payload."""
    rl = payload.get("rate_limits")
    if not rl:
        return
    store.write_json(
        paths.claude_statusline_cache(),
        {
            "received_at": now().isoformat(),
            "rate_limits": rl,
            "model": dig(payload, "model", "id"),
            "cwd": payload.get("cwd"),
        },
    )


# ------------------------------------------------------------------ OAuth (opt-in)


def _read_oauth_token() -> str | None:
    cred = claude_dir() / ".credentials.json"
    data: Any = store.read_json(cred)
    if data is None and platform.system() == "Darwin":
        try:
            out = subprocess.run(
                ["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if out.returncode == 0:
                data = json.loads(out.stdout)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
            data = None
    token = dig(data, "claudeAiOauth", "accessToken")
    return token if isinstance(token, str) else None


def parse_oauth_usage(data: dict[str, Any], at: datetime) -> list[Window]:
    windows: list[Window] = []
    mapping = (
        ("five_hour", "5h", FIVE_HOURS),
        ("seven_day", "weekly", WEEK),
        ("seven_day_opus", "weekly:opus", WEEK),
        ("seven_day_sonnet", "weekly:sonnet", WEEK),
    )
    for key, name, length in mapping:
        w = data.get(key)
        if not isinstance(w, dict) or w.get("utilization") is None:
            continue
        used = pct_to_fraction(w["utilization"])
        if used is None:
            continue
        resets = parse_time(w.get("resets_at"))
        if resets is not None and resets <= at:
            resets, used = roll_forward(resets, length, at), 0.0
        windows.append(Window(name=name, used=used, resets_at=resets, length_seconds=length))
    return windows


def from_oauth(at: datetime) -> ProviderUsage | None:
    token = _read_oauth_token()
    if not token:
        raise RuntimeError("no Claude Code OAuth credentials found")
    resp = httpx.get(
        OAUTH_USAGE_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": f"agent-manager/{__version__}",
        },
        timeout=10,
    )
    resp.raise_for_status()
    windows = parse_oauth_usage(resp.json(), at)
    if not windows:
        return None
    return ProviderUsage(
        provider="claude", quality=Quality.EXACT, source="oauth-usage-endpoint", windows=windows
    )


# ------------------------------------------------------------------ transcript estimate

CAPACITY_FILE = "claude_capacity.json"


def _capacity_path() -> Path:
    return paths.state_dir() / CAPACITY_FILE


def tokens_since(start: datetime, projects_dir: Path | None = None) -> float:
    """Weighted token total from Claude Code transcripts since `start` (deduplicated)."""
    projects_dir = projects_dir or (claude_dir() / "projects")
    if not projects_dir.exists():
        return 0.0
    cutoff = start.timestamp()
    seen: set[str] = set()
    total = 0.0
    for f in projects_dir.rglob("*.jsonl"):
        try:
            if f.stat().st_mtime < cutoff:
                continue
        except OSError:
            continue
        for row in iter_jsonl(f):
            usage = dig(row, "message", "usage")
            if not isinstance(usage, dict):
                continue
            ts = parse_time(row.get("timestamp"))
            if ts is None or ts < start:
                continue
            key = f"{dig(row, 'message', 'id')}:{row.get('requestId')}"
            if key in seen:
                continue
            seen.add(key)
            total += (
                float(usage.get("input_tokens") or 0)
                + float(usage.get("output_tokens") or 0)
                + float(usage.get("cache_creation_input_tokens") or 0)
                + 0.1 * float(usage.get("cache_read_input_tokens") or 0)
            )
    return total


def calibrate_capacity(weekly: Window, at: datetime) -> None:
    """Learn tokens-per-weekly-quota from an exact reading, for later estimates."""
    if weekly.resets_at is None or weekly.used < 0.05:
        return
    start = weekly.resets_at - timedelta(seconds=WEEK)
    tokens = tokens_since(start)
    if tokens <= 0:
        return
    capacity = tokens / weekly.used
    prev = store.read_json(_capacity_path(), {}) or {}
    if prev.get("capacity_tokens"):
        capacity = 0.7 * float(prev["capacity_tokens"]) + 0.3 * capacity
    store.write_json(
        _capacity_path(),
        {
            "capacity_tokens": capacity,
            "weekly_resets_at": weekly.resets_at.isoformat(),
            "updated_at": at.isoformat(),
        },
    )


def from_transcripts(cfg: ProviderConfig, at: datetime) -> ProviderUsage | None:
    cal = store.read_json(_capacity_path(), {}) or {}
    capacity = cfg.capacity_tokens_weekly or cal.get("capacity_tokens")
    resets = parse_time(cal.get("weekly_resets_at"))
    if not capacity or resets is None:
        return None
    resets = roll_forward(resets, WEEK, at)
    start = resets - timedelta(seconds=WEEK)
    used = tokens_since(start) / float(capacity)
    return ProviderUsage(
        provider="claude",
        quality=Quality.ESTIMATED,
        source="claude-code-transcripts",
        windows=[Window(name="weekly", used=used, resets_at=resets, length_seconds=WEEK)],
        details={"note": "claude.ai chat usage is not in local transcripts; real usage is higher"},
    )


# ------------------------------------------------------------------ entry point


def collect(name: str, cfg: ProviderConfig) -> ProviderUsage:
    at = now()
    errors: list[str] = []

    result = from_statusline(at)
    if result is None:
        errors.append("status line hook: no recent snapshot (run `agm hook install claude`)")

    if result is None and cfg.allow_oauth_probe:
        try:
            result = from_oauth(at)
        except Exception as exc:  # network/auth/format errors all fall through
            errors.append(f"oauth usage endpoint: {exc}")

    if result is not None:
        weekly = result.window("weekly")
        if weekly is not None:
            try:
                calibrate_capacity(weekly, at)
            except OSError as exc:
                errors.append(f"calibration: {exc}")
    else:
        try:
            result = from_transcripts(cfg, at)
        except OSError as exc:
            errors.append(f"transcripts: {exc}")
        if result is None:
            errors.append("transcript estimate: not calibrated yet")

    if result is None:
        result = manual.from_manual(name, cfg)
    if result is None:
        return manual.unknown(name, cfg, errors)
    result.provider = name
    result.errors = errors if result.quality != Quality.EXACT else []
    return result
