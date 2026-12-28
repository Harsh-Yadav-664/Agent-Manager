"""What a task really cost: the change in an agent's usage between its start and its end.

A percentage of a shared subscription can't be split between two things running at once, so the
change only counts when nothing else we know of ran on that agent. Every other case is recorded with
the reason and falls back to the planned cost. It never becomes a lesson about task costs.

Claude Code also logs the tokens of every session with its folder. When the reading can't be used,
those give the cost of a task whose project is linked to a repo, even if Claude was busy elsewhere.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from agent_manager import collector, paths, store
from agent_manager import tasks as tasks_mod
from agent_manager.config import Config
from agent_manager.models import Quality, Task, now
from agent_manager.providers import claude
from agent_manager.providers._util import parse_time

CLAUDE = "claude"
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


def _repo(project: str, cfg: Config) -> Path | None:
    repo = cfg.project(project).repo
    return Path(repo).expanduser().resolve() if repo else None


def _shares_repo(task: Task, repo: Path, since: datetime, cfg: Config) -> bool:
    """Whether another task ran on Claude in the same folder, so their tokens can't be told apart."""
    starts = _read_starts()
    projects = {e.project for e in store.read_ledger(since) if _other(e, task)}
    projects |= {
        t.project
        for t in tasks_mod.load()
        if t.id != task.id
        and t.status == "doing"
        and starts.get(t.id, {}).get("provider") == CLAUDE
    }
    folders = [r for p in projects if (r := _repo(p, cfg)) is not None]
    return any(r == repo or r in repo.parents or repo in r.parents for r in folders)


def _other(e: store.LedgerEntry, task: Task) -> bool:
    return e.provider == CLAUDE and e.task_id != task.id


def _from_logs(task: Task, start: dict[str, Any], cfg: Config) -> float | None:
    repo, began = _repo(task.project, cfg), parse_time(start.get("at"))
    if repo is None or began is None or _shares_repo(task, repo, began, cfg):
        return None
    return claude.share_since(began, str(repo), cfg.providers[CLAUDE], now())


def measure(
    task: Task, provider: str, start: dict[str, Any] | None, cfg: Config
) -> tuple[float | None, str]:
    """(measured cost, how), or why this attempt can't teach task costs (cost usually None)."""
    cost, sample = _from_readings(task, provider, start, cfg)
    if cost is None and provider == CLAUDE and start and start.get("provider") == CLAUDE:
        try:
            logged = None if start.get("problem") else _from_logs(task, start, cfg)
        except OSError:
            logged = None
        if logged is not None:
            return logged, _continues(task) or store.FROM_LOGS
    return cost, sample


def _continues(task: Task) -> str | None:
    """Set when this attempt finishes blocked work: real spend, but only part of the task's cost."""
    previous = [e for e in store.attempts() if e.task_id == task.id and e.attempt < task.attempt]
    if previous and max(previous, key=lambda e: e.attempt).status == "blocked":
        return "continues blocked work"
    return None


def _from_readings(
    task: Task, provider: str, start: dict[str, Any] | None, cfg: Config
) -> tuple[float | None, str]:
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
    return delta, _continues(task) or store.CLEAN
