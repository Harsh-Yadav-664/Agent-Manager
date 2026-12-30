"""What happened in the last days: finished, stuck, and where the quota went. Local history only."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from agent_manager import config as config_mod
from agent_manager import store
from agent_manager import tasks as tasks_mod
from agent_manager.models import now
from agent_manager.planner import LONG_RUNNING


def _cost(e: store.LedgerEntry) -> float:
    if e.actual_cost is not None:
        return e.actual_cost
    return 0.0 if e.status == "blocked" else e.planned_cost or 0.0


def review(days: int = 7, at: datetime | None = None) -> dict[str, Any]:
    """Shares are fractions of each agent's own window, so they are never added across agents."""
    at = at or now()
    since = at - timedelta(days=days)
    tasks = {t.id: t for t in tasks_mod.load()}
    cfg = config_mod.load()
    entries = store.attempts(since)

    finished = [
        {
            "task_id": t.id,
            "title": t.title,
            "project": t.project,
            "done_at": t.done_at,
            "late": bool((due := t.deadline_dt()) and t.done_at > due),
        }
        for t in tasks.values()
        if t.status == "done" and t.done_at and t.done_at >= since
    ]
    finished.sort(key=lambda x: x["done_at"], reverse=True)

    stuck = []
    for t in tasks.values():
        if t.status == "blocked":
            stuck.append({"task_id": t.id, "title": t.title, "why": t.notes or "Blocked"})
        elif t.status == "doing" and t.started_at and at - t.started_at >= LONG_RUNNING:
            stuck.append({"task_id": t.id, "title": t.title, "why": "In progress for over a day"})
        elif t.open and (due := t.deadline_dt()) and due < at:
            stuck.append({"task_id": t.id, "title": t.title, "why": "Overdue"})

    agents: dict[str, dict[str, Any]] = {}
    for e in entries:
        p = cfg.providers.get(e.provider)
        a = agents.setdefault(
            e.provider,
            {"agent": e.provider, "name": (p and p.display_name) or e.provider, "projects": {}},
        )
        a["projects"][e.project] = a["projects"].get(e.project, 0.0) + _cost(e)
    for a in agents.values():
        shares = sorted(a["projects"].items(), key=lambda x: -x[1])
        a["projects"] = [{"project": k, "share": v} for k, v in shares if v > 0]
        a["total"] = sum(v for _, v in shares)

    done = [e for e in entries if e.status == "done" and not e.task_id.startswith("ask-")]
    measured = [e for e in done if e.sample in store.TEACHES and e.planned_cost]
    return {
        "days": days,
        "finished": finished,
        "stuck": stuck,
        "agents": sorted(agents.values(), key=lambda a: -a["total"]),
        "measured": len(measured),
        "recorded": len(done),
        "off_by": (
            sum(abs(e.actual_cost - e.planned_cost) for e in measured) / len(measured)
            if measured
            else None
        ),
        "asks": sum(e.task_id.startswith("ask-") for e in entries),
    }
