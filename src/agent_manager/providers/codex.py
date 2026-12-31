"""Codex (ChatGPT plan) usage.

Order: `codex app-server` account/rateLimits/read (exact) -> latest token_count event in
~/.codex/sessions (exact snapshot) -> manual.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from agent_manager import __version__, paths
from agent_manager.config import ProviderConfig
from agent_manager.models import UTC, ProviderUsage, Quality, Window, now
from agent_manager.providers import manual
from agent_manager.providers._util import (
    NO_WINDOW,
    parse_time,
    pct_to_fraction,
    tail_lines,
    window_name_for_minutes,
)

APP_SERVER_TIMEOUT = 20.0


def codex_home() -> Path:
    env = os.environ.get("CODEX_HOME")
    return Path(env).expanduser() if env else paths.user_home() / ".codex"


def _window(raw: dict[str, Any], at: datetime, ref_time: datetime | None = None) -> Window | None:
    used = pct_to_fraction(raw.get("usedPercent", raw.get("used_percent")))
    if used is None:
        return None
    minutes = raw.get("windowDurationMins", raw.get("window_minutes"))
    minutes = float(minutes) if minutes is not None else None
    resets = parse_time(raw.get("resetsAt", raw.get("resets_at")))
    if resets is None and raw.get("resets_in_seconds") is not None and ref_time is not None:
        resets = ref_time + timedelta(seconds=float(raw["resets_in_seconds"]))
    length = int(minutes * 60) if minutes else None
    return Window(
        name=window_name_for_minutes(minutes),
        used=used,
        resets_at=resets,
        length_seconds=length,
    ).rolled(at)


def parse_rate_limits(
    rl: dict[str, Any], at: datetime, ref: datetime | None = None
) -> list[Window]:
    windows: list[Window] = []
    for key in ("primary", "secondary"):
        raw = rl.get(key)
        if isinstance(raw, dict):
            w = _window(raw, at, ref)
            if w is not None:
                windows.append(w)
    return windows


# ------------------------------------------------------------------ app-server


def _find_codex() -> str | None:
    return shutil.which("codex") or shutil.which("codex.cmd") or shutil.which("codex.exe")


def read_app_server(binary: str, timeout: float = APP_SERVER_TIMEOUT) -> dict[str, Any]:
    """Speak Codex's app-server JSON-RPC over stdio and return the rate-limit result."""
    proc = subprocess.Popen(
        [binary, "app-server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        creationflags=NO_WINDOW,
    )
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()

    def send(msg: dict[str, Any]) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def wait_for(msg_id: int, deadline: float) -> dict[str, Any]:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("codex app-server did not answer in time")
            try:
                line = lines.get(timeout=remaining)
            except queue.Empty as exc:
                raise TimeoutError("codex app-server did not answer in time") from exc
            if line is None:
                raise RuntimeError("codex app-server exited")
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == msg_id:
                if "error" in msg:
                    err = msg["error"]
                    detail = err.get("message", err) if isinstance(err, dict) else err
                    raise RuntimeError(f"codex app-server: {detail}")
                return msg.get("result") or {}

    deadline = time.monotonic() + timeout
    try:
        send(
            {
                "id": 0,
                "method": "initialize",
                "params": {
                    "clientInfo": {
                        "name": "agent-manager",
                        "title": "Agent Manager",
                        "version": __version__,
                    }
                },
            }
        )
        wait_for(0, deadline)
        send({"method": "initialized"})
        send({"id": 1, "method": "account/rateLimits/read", "params": {}})
        return wait_for(1, deadline)
    finally:
        with contextlib.suppress(OSError):
            proc.kill()


def from_app_server(at: datetime) -> ProviderUsage | None:
    binary = _find_codex()
    if not binary:
        raise FileNotFoundError("codex CLI not found on PATH")
    result = read_app_server(binary)
    rl = result.get("rateLimits") or result.get("rate_limits") or {}
    windows = parse_rate_limits(rl, at)
    if not windows:
        return None
    return ProviderUsage(
        provider="codex",
        quality=Quality.EXACT,
        source="codex-app-server",
        windows=windows,
        plan_name=rl.get("planType") or rl.get("plan_type"),
    )


# ------------------------------------------------------------------ session logs


def latest_session_rate_limits(sessions: Path | None = None) -> tuple[dict, datetime] | None:
    sessions = sessions or codex_home() / "sessions"
    if not sessions.exists():
        return None
    files = sorted(sessions.rglob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    for f in files[:20]:
        for line in reversed(tail_lines(f)):
            if '"rate_limits"' not in line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = row.get("payload") if isinstance(row.get("payload"), dict) else row
            rl = payload.get("rate_limits") if isinstance(payload, dict) else None
            if isinstance(rl, dict) and (rl.get("primary") or rl.get("secondary")):
                # Without a timestamp the file's own age is the best we have; never "now".
                written = datetime.fromtimestamp(f.stat().st_mtime, UTC)
                return rl, parse_time(row.get("timestamp")) or written
    return None


def from_sessions(at: datetime) -> ProviderUsage | None:
    found = latest_session_rate_limits()
    if not found:
        return None
    rl, ts = found
    windows = parse_rate_limits(rl, at, ts)
    if not windows:
        return None
    return ProviderUsage(
        provider="codex",
        quality=Quality.EXACT,
        source="codex-session-log",
        fetched_at=ts,
        windows=windows,
        plan_name=rl.get("plan_type"),
        details={"note": "snapshot from your last Codex session"},
    )


def collect(name: str, cfg: ProviderConfig) -> ProviderUsage:
    at = now()
    errors: list[str] = []
    result: ProviderUsage | None = None
    try:
        result = from_app_server(at)
    except Exception as exc:
        errors.append(f"app-server: {exc}")
    if result is None:
        try:
            result = from_sessions(at)
        except OSError as exc:
            errors.append(f"session logs: {exc}")
        if result is None:
            errors.append("session logs: no rate-limit snapshot found")
    if result is None:
        result = manual.from_manual(name, cfg)
    if result is None:
        return manual.unknown(name, cfg, errors)
    result.provider = name
    if result.source != "codex-app-server":
        result.errors = errors
    return result
