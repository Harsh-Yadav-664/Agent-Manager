"""MCP server so any agent (Claude Code, Codex, Antigravity, ...) can read the plan and report back."""

from __future__ import annotations

from datetime import date
from typing import Any, Literal
from uuid import uuid4

from agent_manager import __version__, agents, render, service
from agent_manager import config as config_mod
from agent_manager import tasks as tasks_mod
from agent_manager.models import Task
from agent_manager.providers.custom import ReportedWindow

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as _Server
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore[no-redef]

INSTRUCTIONS = (
    "Agent Manager schedules work across AI agents by deadline, priority and remaining quota. "
    "At the start of a session call get_next_task with your agent name (claude, codex, "
    "antigravity, or the name the user added you under). If you aren't known yet, ask the user "
    "whether to add you with connect_agent. Before you start, claim the task with report_progress(status='doing'); if it is "
    "already taken, leave it alone. If get_next_task lists `held` tasks, tell the user: work may have "
    "been interrupted there. Work only on that task at the stated model tier. When you "
    "finish or get blocked, call report_progress again. Never edit PLAN.md yourself."
)

SESSION = uuid4().hex[:12]  # each agent session runs its own copy of this server

server = _Server(name="agent-manager", instructions=INSTRUCTIONS, version=__version__)


UNCONFIRMED = "This is a suggestion: the agent's quota could not be verified. Ask the user before starting it."


def _plan(refresh: bool = False):
    return service.build_plan(refresh=True) if refresh else service.current_plan()


@server.tool()
def get_plan(project: str | None = None, refresh: bool = False) -> str:
    """Return the current plan as Markdown, optionally for one project. refresh=True re-reads usage."""
    return render.to_markdown(_plan(refresh), project=project)


@server.tool()
def get_budget(refresh: bool = False) -> list[dict[str, Any]]:
    """Remaining quota per agent: used, plannable, planned share, reset time, data quality."""
    return [s.model_dump(mode="json") for s in _plan(refresh).providers]


@server.tool()
def get_next_task(
    agent: str, project: str | None = None, include_later: bool = False
) -> dict[str, Any]:
    """The next task assigned to `agent` (claude | codex | antigravity | the name the user gave it).

    Looking doesn't reserve it: claim it with report_progress(status="doing") before you start.

    status: confirmed (go ahead) | unconfirmed (ask the user first) | waiting (no quota until
    retry_at) | later (nothing left for today) | no_task | unavailable |
    unknown_agent (ask the user, then use connect_agent).
    held: tasks another session of this agent has in progress. If that session was closed or
    crashed they are unfinished: ask the user, then claim one with take_over=True.
    include_later=True also offers work planned for later; use it only if the user agrees.
    """
    try:
        plan = _plan()
    except service.PlanUnavailable as exc:
        return {"task": None, "status": "unavailable", "message": f"No current plan: {exc}"}
    known = agents.resolve(config_mod.load(), agent)
    if known is None:
        names = ", ".join(p.provider for p in plan.providers)
        return {
            "task": None,
            "status": "unknown_agent",
            "message": f"No agent is called '{agent}'. Known: {names}. If you are a different "
            "tool, ask the user whether to add you, then call connect_agent.",
        }
    step = plan.next_step(known, project, pull_forward=include_later, session=SESSION)
    out = step.model_dump(mode="json", exclude={"task"}, exclude_none=True)
    out["task"] = step.task and step.task.model_dump(mode="json")
    out["alerts"] = [x.message for x in plan.alerts[:3]]
    if step.status == "unconfirmed":
        out["message"] = UNCONFIRMED
    return out


@server.tool()
def report_progress(
    task_id: str,
    status: Literal["doing", "done", "blocked"],
    note: str | None = None,
    agent: str | None = None,
    attempt: int | None = None,
    take_over: bool = False,
) -> dict[str, Any]:
    """Claim a task (doing), or report it finished (done) or blocked. Refreshes the plan.

    `error: taken` means another session has the task: don't work on it. take_over=True moves it
    to you; use it only when the user says the other session has stopped.
    Pass the `attempt` you got back from doing, so a late report can't close reopened work.
    """
    agent = (agents.resolve(config_mod.load(), agent) or agent) if agent else None
    try:
        if status == "doing":
            t = service.start_task(task_id, agent, SESSION, take_over)
        else:
            t = service.finish_task(task_id, status, note, agent, SESSION, attempt)
    except service.TaskTaken as exc:
        return {"error": "taken", "message": str(exc)}
    if status != "doing" and attempt is not None and t.attempt != attempt:
        return {"error": "outdated", "message": "This task was reopened since; nothing changed."}
    plan = service.build_plan(refresh=False)
    nxt = plan.next_step(agent, session=SESSION).task if agent else None
    return {
        "task": t.model_dump(mode="json"),
        "attempt": t.attempt,
        "next_task": nxt.model_dump(mode="json") if nxt else None,
    }


@server.tool()
def add_task(
    title: str,
    project: str = "general",
    priority: Literal["P0", "P1", "P2", "P3"] = "P2",
    deadline: str | None = None,
    size: Literal["S", "M", "L", "XL"] = "M",
    tier: Literal["low", "mid", "high"] = "mid",
    agents: list[str] | None = None,
) -> dict[str, Any]:
    """Add a task. deadline: YYYY-MM-DD or ISO datetime. tier = minimum model tier needed."""
    t = Task(
        title=title,
        project=project,
        priority=priority,
        deadline=date.fromisoformat(deadline) if deadline and len(deadline) == 10 else deadline,
        size=size,
        tier=tier,
        agents=agents or [],
    )
    tasks_mod.add(t)
    service.build_plan(refresh=False)
    return t.model_dump(mode="json")


@server.tool()
def connect_agent(
    name: str, kind: Literal["subscription", "api", "local"] = "subscription"
) -> dict[str, Any]:
    """Add yourself to Agent Manager, so tasks can be planned for you. Only when the user agrees.

    name: what the user calls you, such as "OpenCode". kind: subscription (a quota that resets),
    api (paid per use) or local (runs on the user's computer, no limit).
    """
    cfg = config_mod.load()
    known = agents.resolve(cfg, name)
    if known is None:
        try:
            known = agents.save(agents.Definition(name=name, kind=kind))
        except ValueError as exc:
            return {"error": "invalid", "message": str(exc)}
        service.reread(known)
        message = f"Added. Use '{known}' as your agent name."
    elif not cfg.providers[known].enabled:
        message = f"The user has turned {known} off in Agent Manager, so it gets no tasks."
    else:
        message = f"Already known. Use '{known}' as your agent name."
    return {"agent": known, "message": message}


@server.tool()
def report_usage(
    agent: str, windows: list[ReportedWindow] | None = None, spent_usd: float | None = None
) -> dict[str, Any]:
    """Report how much of your quota is used, so the plan fits what is left.

    Only pass numbers your tool shows you. Never estimate or make them up: if you can't see your
    usage, don't call this. Not needed for claude, codex or antigravity.
    windows: one per limit, e.g. [{"name": "weekly", "used_pct": 42, "resets_at":
    "2027-01-04T09:00:00Z"}] or {"name": "monthly", "used": 120, "limit": 300}.
    spent_usd: spent this month, for a pay-as-you-go agent.
    """
    report: dict[str, Any] = {
        "windows": [w.model_dump(mode="json", exclude_none=True) for w in windows or []]
    }
    if spent_usd is not None:
        report["spent_usd"] = spent_usd
    try:
        service.report_usage(agent, report, by="agent")
    except KeyError as exc:
        return {"error": "unknown_agent", "message": str(exc.args[0])}
    except ValueError as exc:
        return {"error": "invalid", "message": str(exc)}
    return {"ok": True, "message": "Saved. The user sees it as reported by you, not verified."}


def run() -> None:
    server.run()
