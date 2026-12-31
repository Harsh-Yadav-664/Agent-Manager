"""Filesystem locations. Everything lives under one home folder (override with AGM_HOME)."""

from __future__ import annotations

import os
from pathlib import Path


def home() -> Path:
    env = os.environ.get("AGM_HOME")
    base = Path(env).expanduser() if env else Path.home() / ".agent-manager"
    return base


def ensure_home() -> Path:
    h = home()
    (h / "state").mkdir(parents=True, exist_ok=True)
    return h


def config_file() -> Path:
    return home() / "config.yaml"


def tasks_file() -> Path:
    return home() / "tasks.yaml"


def state_dir() -> Path:
    return home() / "state"


def usage_cache() -> Path:
    return state_dir() / "usage.json"


def ledger_file() -> Path:
    return state_dir() / "ledger.jsonl"


def claude_statusline_cache() -> Path:
    return state_dir() / "claude_statusline.json"


def plan_json() -> Path:
    return home() / "plan.json"


def plan_md() -> Path:
    return home() / "PLAN.md"


def refresh_log() -> Path:
    return state_dir() / "refresh.json"


def links_file() -> Path:
    return state_dir() / "links.json"


def manual_usage_file() -> Path:
    return state_dir() / "manual_usage.json"


def reported_usage_file() -> Path:
    return state_dir() / "reported_usage.json"


def user_home() -> Path:
    return Path.home()
