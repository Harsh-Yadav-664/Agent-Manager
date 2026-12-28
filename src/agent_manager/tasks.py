"""Task list stored as human-editable YAML (tasks.yaml)."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import yaml

from agent_manager import paths
from agent_manager.models import Task, now

HEADER = """\
# Agent Manager tasks. Edit by hand or with `agm task add`.
# priority: P0 (urgent) .. P3 (someday)   size: S | M | L | XL   tier: low | mid | high
# deadline: 2026-12-12 or "2026-12-12 18:00"   agents: [claude, codex, antigravity] (empty = any)
# status: todo | doing | blocked | done
"""


def load(path: Path | None = None) -> list[Task]:
    path = path or paths.tasks_file()
    if not path.exists():
        return []
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    items = raw.get("tasks", raw) if isinstance(raw, dict) else raw
    out: list[Task] = []
    for item in items or []:
        if isinstance(item, dict):
            out.append(Task.model_validate(item))
    return out


def _dump(task: Task) -> dict:
    data = task.model_dump(mode="json", exclude_none=True)
    data["priority"] = f"P{task.priority}"
    if task.attempt == 1:
        data.pop("attempt", None)
    if not data.get("agents"):
        data.pop("agents", None)
    return data


def save(tasks: list[Task], path: Path | None = None) -> None:
    path = path or paths.tasks_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump({"tasks": [_dump(t) for t in tasks]}, sort_keys=False, allow_unicode=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix="tasks", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(HEADER + body)
    os.replace(tmp, path)


def find(tasks: list[Task], task_id: str) -> Task | None:
    task_id = task_id.strip()
    exact = next((t for t in tasks if t.id == task_id), None)
    if exact:
        return exact
    matches = [t for t in tasks if t.id.startswith(task_id)]
    return matches[0] if len(matches) == 1 else None


def add(task: Task, path: Path | None = None) -> Task:
    tasks = load(path)
    tasks.append(task)
    save(tasks, path)
    return task


def update(task_id: str, path: Path | None = None, **changes) -> Task:
    tasks = load(path)
    t = find(tasks, task_id)
    if t is None:
        raise KeyError(f"no task with id {task_id!r}")
    data = t.model_dump()
    data.update({k: v for k, v in changes.items() if v is not None})
    if data["status"] != "done":
        data["done_at"] = None
    elif not t.done_at:
        data["done_at"] = now()
    if not t.open and data["status"] in ("todo", "doing"):
        data["attempt"] = t.attempt + 1
    new = Task.model_validate(data)
    tasks[tasks.index(t)] = new
    save(tasks, path)
    return new


def example_tasks() -> list[Task]:
    return [
        Task(
            title="Example: finish assignment report",
            project="college",
            priority=0,
            size="M",
            tier="mid",
        ),
        Task(
            title="Example: refactor feature pipeline",
            project="kaggle",
            priority=2,
            size="L",
            tier="mid",
            agents=["codex", "antigravity"],
        ),
        Task(
            title="Example: fix typo in README", project="general", priority=3, size="S", tier="low"
        ),
    ]
