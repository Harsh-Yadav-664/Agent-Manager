"""What a task really cost: the change in an agent's usage between its start and its end.

A percentage of a shared subscription can't be split between two things running at once, so the
change only counts when nothing else we know of ran on that agent. Every other case is recorded with
the reason and falls back to the planned cost. It never becomes a lesson about task costs.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from agent_manager import collector, paths, store
from agent_manager import tasks as tasks_mod
from agent_manager.config import Config
from agent_manager.models import Quality, Task, now
from agent_manager.providers._util import parse_time

STARTS_FILE = "task_starts.json"
SAMPLE_AGE = timedelta(minutes=5)  # how old a reading may be to mark a start or an end
SAME_RESET = timedelta(hours=1)  # vendors round reset times differently from one read to the next


def _read_starts() -> dict[str, Any]:
    return store.read_json(paths.state_dir() / STARTS_FILE, {}) or {}


def _write_starts(starts: dict[str, Any]) -> None:
    store.write_json(paths.state_dir() / STARTS_FILE, starts)


def snapshot(provider: str, tier: str, cfg: Config) -> dict[str, Any] | None:
    """The agent's usage right now, or None if it can't be measured.."""

    def recent(usages: list) -> Any:
        u = next((x for x in usages if x.provider == provider), None)
        at = now()
        if u is None or u.quality != Quality.EXACT or not u.confirmed(at):
            return None
        return u if at - u.fetched_at <= SAMPLE_AGE else None

    if provider not in cfg.enabled_providers():
        return None
    u = recent(collector.collect(cfg, only=[provider]))
    long = u.limits_for(cfg.providers[provider].models.get(tier)).long if u else []
    w = long[0] if long else None
    if w is None:
        return None
    return {
        "used": w.used,
        "name": w.name,
        "window": w.resets_at.isoformat() if w.resets_at else "",
    }


def record_start(
    task: Task, provider: str, before: dict[str, Any] | None, resumed: bool = False
) -> None:
    """Remember where usage stood. `resumed`: the task was already in progress, so keep its start."""
    with store.locked():
        _record_start(task, provider, before, resumed)


def _record_start(task: Task, provider: str, before: dict | None, resumed: bool) -> None:
    starts = _read_starts()
    old = starts.get(task.id)
    entry: dict[str, Any] = {
        "provider": provider,
        "attempt": task.attempt,
        "used": None,
        "at": now().isoformat(),
        **(before or {}),
    }
    if resumed and old and old.get("attempt", 1) == task.attempt:
        if old.get("provider") == provider:
            return
        entry |= {"used": None, "problem": "moved between agents"}
    starts[task.id] = entry
    _write_starts(starts)


def pop_start(task_id: str) -> dict[str, Any] | None:
    with store.locked():
        starts = _read_starts()
        start = starts.pop(task_id, None)
        if start is not None:
            _write_starts(starts)
    return start


def _overlapped(task: Task, provider: str, since: datetime) -> bool:
    if any(e.provider == provider and e.task_id != task.id for e in store.read_ledger(since)):
        return True
    doing = {t.id for t in tasks_mod.load() if t.status == "doing"}
    return any(
        task_id != task.id and task_id in doing and s.get("provider") == provider
        for task_id, s in _read_starts().items()
    )


def _same_window(start: dict[str, Any], end: dict[str, Any]) -> bool:
    if start.get("name", end["name"]) != end["name"]:
        return False
    a, b = parse_time(start.get("window") or None), parse_time(end["window"] or None)
    return a == b if a is None or b is None else abs(a - b) < SAME_RESET


def measure(
    task: Task, provider: str, start: dict[str, Any] | None, cfg: Config
) -> tuple[float | None, str]:
    """(measured cost, "clean"), or why this attempt can't teach task costs (cost usually None)."""
    if start is None:
        return None, "no start recorded"
    if start.get("problem"):
        return None, str(start["problem"])
    if start.get("provider") != provider:
        return None, "moved between agents"
    began = parse_time(start.get("at"))
    if start.get("used") is None or began is None:
        return None, "no live reading at the start"
    if _overlapped(task, provider, began):
        return None, "other work ran on this agent"
    end = snapshot(provider, task.tier, cfg)
    if end is None:
        return None, "no live reading at the end"
    if not _same_window(start, end):
        return None, "the quota window reset"
    delta = end["used"] - float(start["used"])
    if delta < 0:
        return None, "usage went down"
    if delta == 0:
        return None, "too small to show in the usage reading"
    previous = [e for e in store.attempts() if e.task_id == task.id and e.attempt < task.attempt]
    if previous and max(previous, key=lambda e: e.attempt).status == "blocked":
        return delta, "continues blocked work"  # real spend, but only part of the task's cost
    return delta, store.CLEAN
