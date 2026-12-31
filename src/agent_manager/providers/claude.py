"""Claude subscription usage (Claude Code, claude.ai chat and Desktop share one pool).

Order: fresh status line snapshot (exact) -> `claude -p /usage` (exact, official CLI, works
with no Claude Code session open, 0 tokens) -> older status line snapshot -> OAuth usage
endpoint (exact, opt-in) -> local transcript estimate (estimated) -> manual.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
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
    NO_WINDOW,
    WEEK,
    cli_probes_enabled,
    dig,
    iter_jsonl,
    parse_time,
    pct_to_fraction,
    roll_forward,
)

OAUTH_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
STATUSLINE_MAX_AGE = timedelta(days=7)
STATUSLINE_FRESH = timedelta(minutes=30)
CLI_TIMEOUT = 40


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
        window = Window(name=name, used=used, resets_at=resets, length_seconds=length)
        windows.append(window.rolled(at))
    return windows


def from_statusline(at: datetime, max_age: timedelta = STATUSLINE_MAX_AGE) -> ProviderUsage | None:
    data = store.read_json(paths.claude_statusline_cache())
    if not isinstance(data, dict) or not data.get("rate_limits"):
        return None
    received = parse_time(data.get("received_at")) or at
    if at - received > max_age:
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


# ------------------------------------------------------------------ claude CLI (/usage)

USAGE_LINE = re.compile(
    r"^Current (?P<kind>session|week)(?: \((?P<scope>[^)]*)\))?:\s*(?P<pct>\d+(?:\.\d+)?)%\s*used"
    r"(?:\s*[·•]\s*(?!\s*resets\b)[^·•]+?)*"  # extra parts, such as "1h of 5h" or "day 5 of 7"
    r"(?:\s*[·•-]\s*resets\s+(?P<when>.+?))?\s*$",
    re.IGNORECASE,
)
WHEN = re.compile(
    r"^(?:(?P<mon>[A-Za-z]{3})[a-z]*\s+(?P<day>\d{1,2}),?\s+(?:(?P<year>\d{4}),?\s+)?)?(?P<h>\d{1,2})(?::(?P<m>\d{2}))?"
    r"\s*(?P<ampm>am|pm)?\s*(?:\((?P<tz>[^)]+)\))?$",
    re.IGNORECASE,
)
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def _zone(name: str | None):
    if name:
        try:
            from zoneinfo import ZoneInfo

            return ZoneInfo(name.strip())
        except Exception:  # unknown zone or no tz database: the CLI prints local time
            pass
    return datetime.now().astimezone().tzinfo


def parse_reset_text(text: str | None, at: datetime) -> datetime | None:
    """'Dec 5, 1:30am (Asia/Kolkata)' or '7:20pm (Asia/Kolkata)' -> the next such moment."""
    if not text:
        return None
    m = WHEN.match(text.strip())
    if not m:
        return None
    tz = _zone(m.group("tz"))
    local_now = at.astimezone(tz)
    hour, minute = int(m.group("h")), int(m.group("m") or 0)
    ampm = (m.group("ampm") or "").lower()
    if ampm == "pm" and hour < 12:
        hour += 12
    if ampm == "am" and hour == 12:
        hour = 0
    if m.group("mon"):
        month = MONTHS.index(m.group("mon").lower()[:3]) + 1
        year = int(m.group("year") or local_now.year)
        dt = datetime(year, month, int(m.group("day")), hour, minute, tzinfo=tz)
        if not m.group("year") and dt < local_now - timedelta(days=2):
            dt = dt.replace(year=dt.year + 1)  # "Jan 2" read in late December
    else:
        dt = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if dt < local_now:
            dt += timedelta(days=1)
    return dt


def parse_cli_usage(text: str, at: datetime) -> list[Window]:
    """Parse the text Claude Code's `/usage` command prints.

    Verified with Claude Code 2.1 (Dec 2026):
      Current session: 37% used · resets Dec 4, 7:20pm (Asia/Kolkata)
      Current week (all models): 74% used · resets Dec 5, 1:30am (Asia/Kolkata)
    and with 2.1.358, which adds a part and prints the year when it isn't this one:
      Current week (all models): 18% used · day 5 of 7 · resets Jan 2, 2027, 1:30am (Asia/Kolkata)
    """
    windows: list[Window] = []
    for line in text.splitlines():
        m = USAGE_LINE.match(line.strip())
        if not m:
            continue
        used = float(m.group("pct")) / 100
        resets = parse_reset_text(m.group("when"), at)
        scope = (m.group("scope") or "").strip()
        if m.group("kind").lower() == "session":
            name, length, label = "5h", FIVE_HOURS, None
        elif not scope or scope.lower() in ("all models", "all"):
            name, length, label = "weekly", WEEK, None
        else:
            name, length, label = f"weekly:{scope}", WEEK, f"weekly ({scope})"
        if any(w.name == name for w in windows):
            continue
        windows.append(
            Window(name=name, used=used, resets_at=resets, length_seconds=length, label=label)
        )
    return windows


def find_claude() -> str | None:
    found = shutil.which("claude")
    if found:
        return found
    home = paths.user_home()
    for c in (home / ".local" / "bin" / "claude.exe", home / ".local" / "bin" / "claude"):
        if c.is_file():
            return str(c)
    return None


def from_cli(at: datetime) -> ProviderUsage | None:
    """Run Claude Code's own `/usage` command headless. Local command: no model call, 0 tokens."""
    if not cli_probes_enabled():
        raise RuntimeError("CLI probes disabled (AGM_DISABLE_CLI_PROBES)")
    binary = find_claude()
    if not binary:
        raise FileNotFoundError("claude CLI not found")
    out = subprocess.run(
        [binary, "-p", "/usage", "--output-format", "json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=CLI_TIMEOUT,
        cwd=tempfile.gettempdir(),
        stdin=subprocess.DEVNULL,
        creationflags=NO_WINDOW,
        check=False,
    )
    try:
        data = json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise RuntimeError(f"claude /usage gave no JSON (exit {out.returncode})") from exc
    # Only trust the local command; if /usage ever reached the model, its answer is not data.
    if data.get("local_command") != "usage" or data.get("is_error"):
        raise RuntimeError("claude /usage did not run as a local command")
    windows = parse_cli_usage(str(data.get("result") or ""), at)
    if not windows:
        raise RuntimeError("claude /usage output had no usage lines")
    return ProviderUsage(
        provider="claude", quality=Quality.EXACT, source="claude-cli-usage", windows=windows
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
        window = Window(name=name, used=used, resets_at=resets, length_seconds=length)
        windows.append(window.rolled(at))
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
CAPACITY_MAX_AGE = timedelta(days=14)  # a plan change or new limits make an older one misleading


def _capacity_path() -> Path:
    return paths.state_dir() / CAPACITY_FILE


def _inside(cwd: object, folder: str) -> bool:
    if not isinstance(cwd, str):
        return False
    parent, child = (os.path.normcase(os.path.normpath(p)) for p in (folder, cwd))
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def tokens_since(
    start: datetime, projects_dir: Path | None = None, folder: str | None = None
) -> float:
    """Weighted token total from Claude Code transcripts since `start` (deduplicated).

    `folder`: only count sessions working in that folder or below it.
    """
    projects_dir = projects_dir or (claude_dir() / "projects")
    if not projects_dir.exists():
        return 0.0
    cutoff = start.timestamp() - 2  # file times are coarser than the clock; rows are checked below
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
            if folder is not None and not _inside(row.get("cwd"), folder):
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


def share_since(start: datetime, folder: str, cfg: ProviderConfig, at: datetime) -> float | None:
    """Share of the weekly quota used by sessions in `folder` since `start`, or None if unknown."""
    cal = store.read_json(_capacity_path(), {}) or {}
    learned = parse_time(cal.get("updated_at"))
    recent = learned is not None and at - learned <= CAPACITY_MAX_AGE
    capacity = cfg.capacity_tokens_weekly or (cal.get("capacity_tokens") if recent else None)
    if not capacity:
        return None
    tokens = tokens_since(start, folder=folder)
    return tokens / float(capacity) if tokens > 0 else None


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

    result = from_statusline(at, STATUSLINE_FRESH)

    if result is None and cfg.use_cli:
        try:
            result = from_cli(at)
        except Exception as exc:  # missing CLI, timeout, changed output: fall through
            errors.append(f"claude /usage: {exc}")

    if result is None:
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
