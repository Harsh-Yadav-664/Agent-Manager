"""Turn a Plan into PLAN.md (for agents and humans) and rich terminal output."""

from __future__ import annotations

from datetime import datetime

from rich.console import Console
from rich.table import Table

from agent_manager import store
from agent_manager.models import Freshness, now
from agent_manager.planner import Assignment, Plan, ProviderSummary, fmt_age

QUALITY_MARK = {"exact": "live", "estimated": "estimate", "manual": "manual", "unknown": "unknown"}


def data_label(
    quality: str, freshness: str, fetched_at: datetime | None, at: datetime | None = None
) -> str:
    """One wording for how far a reading can be trusted, shared by every text output."""
    if freshness == Freshness.RESET_UNVERIFIED.value:
        return "reset, not re-read"
    if freshness == Freshness.STALE.value and fetched_at is not None:
        return f"{fmt_age((at or now()) - fetched_at)} old"
    return QUALITY_MARK[quality]


def _used(s: ProviderSummary) -> str:
    if s.freshness == Freshness.RESET_UNVERIFIED.value:
        return "?" if s.last_used is None else f"? (was {_pct(s.last_used)})"
    return _pct(s.used)


def _pct(v: float | None) -> str:
    return "—" if v is None else f"{v * 100:.0f}%"


def _when(dt: datetime | None) -> str:
    return dt.astimezone().strftime("%a %d %b %H:%M") if dt else "—"


def _provider_line(s: ProviderSummary, at: datetime) -> str:
    if s.used is None:
        return f"| {s.name} | unknown | — | — | — | {QUALITY_MARK[s.quality]} |"
    short = f"{_pct(s.short_used)}" if s.short_used is not None else "—"
    return (
        f"| {s.name} | {_used(s)} used | {_pct(s.plannable)} plannable, "
        f"{_pct(s.allocated)} planned | {short} | {_when(s.resets_at)} | "
        f"{data_label(s.quality, s.freshness, s.fetched_at, at)} ({s.source}) |"
    )


def cost_basis(a: Assignment) -> str:
    if a.cost_samples >= store.MIN_SAMPLES:
        return f"from {a.cost_samples} measured tasks"
    return f"default guess, {a.cost_samples} of {store.MIN_SAMPLES} tasks measured"


def _task_line(a: Assignment) -> str:
    mark = "" if a.confirmed else "UNCONFIRMED "
    if not a.ready:
        mark = f"WAIT until {_when(a.retry_at)} " if a.retry_at else "WAIT "
    parts = [f"- [ ] {mark}**{a.title}** `{a.task_id}` — {a.project}, P{a.priority}"]
    if a.deadline:
        parts.append(f", due {a.deadline}")
    model = f"{a.provider_name} · {a.tier} tier"
    if a.model:
        model += f" (`{a.model}`)"
    parts.append(f"\n  - Agent: {model}")
    if a.cost is not None:
        parts.append(f", est. {a.cost * 100:.0f}% of window ({cost_basis(a)})")
    if a.launch:
        parts.append(f"\n  - Start: `{a.launch}`")
    parts.append(f"\n  - Why: {a.reason}")
    return "".join(parts)


def to_markdown(plan: Plan, project: str | None = None) -> str:
    today = [a for a in plan.today if project is None or a.project == project]
    later = [a for a in plan.this_window if project is None or a.project == project]
    deferred = [d for d in plan.deferred if project is None or d.project == project]
    title = f"Plan — {project}" if project else "Plan"
    out = [
        f"# {title}",
        "",
        f"_Generated {_when(plan.generated_at)} by Agent Manager. Do not edit by hand; "
        "run `agm plan` to refresh._",
        "",
        f"_Valid until {_when(plan.valid_until)}, or until a task or setting changes. After that, "
        "ask `get_next_task` or run `agm next`._",
        "",
        "## Agent rules",
        "",
        "1. Work on the first task under Today that is assigned to you and not marked WAIT. Use the "
        "stated model tier. Start work listed under Later only if the user asks.",
        "2. Do not start tasks assigned to other agents or marked deferred. Ask the user before "
        "starting one marked UNCONFIRMED: its quota could not be verified.",
        "3. When you finish or get blocked, report it: MCP tool `report_progress`, or "
        "`agm done <task-id>` / `agm block <task-id> --note ...`.",
        "4. Keep the repo's `STATUS.md` up to date (done / next / blockers) before ending a session.",
        "",
    ]
    if plan.alerts and project is None:
        out += ["## Alerts", ""]
        icon = {"critical": "🔴", "warning": "🟠", "info": "🔵"}
        out += [f"- {icon[a.level]} {a.message}" for a in plan.alerts]
        out.append("")
    out += [
        "## Budgets",
        "",
        "| Agent | Window | Plan | 5h | Resets | Data |",
        "|---|---|---|---|---|---|",
    ]
    out += [_provider_line(s, plan.generated_at) for s in plan.providers]
    out += ["", "## Today", ""]
    out += [_task_line(a) for a in today] or ["_Nothing scheduled for today._"]
    out += ["", "## Later this window", ""]
    out += [_task_line(a) for a in later] or ["_Nothing else queued._"]
    if deferred:
        out += ["", "## Deferred (no budget before reset)", ""]
        for d in deferred:
            flag = " ⚠ deadline at risk" if d.at_risk else ""
            out.append(f"- {d.title} `{d.task_id}` — {d.project}, P{d.priority}{flag}")
            out += [f"  - {r}" for r in d.reasons[:3]]
    if project is None and (plan.blocked or plan.paused):
        out += ["", "## Blocked / paused", ""]
        out += [f"- blocked: {b}" for b in plan.blocked]
        out += [f"- paused: {p}" for p in plan.paused]
    out.append("")
    return "\n".join(out)


def print_plan(plan: Plan, console: Console | None = None) -> None:
    console = console or Console()
    t = Table(title="Budgets", show_lines=False)
    for col in ("Agent", "Used", "Plannable", "Planned", "5h", "Resets", "Data"):
        t.add_column(col)
    for s in plan.providers:
        color = {"exact": "green", "estimated": "yellow", "manual": "cyan", "unknown": "red"}[
            s.quality
        ]
        if s.freshness in (Freshness.STALE.value, Freshness.RESET_UNVERIFIED.value):
            color = "yellow"
        t.add_row(
            s.name,
            _used(s),
            _pct(s.plannable),
            _pct(s.allocated) if s.used is not None else "—",
            _pct(s.short_used),
            _when(s.resets_at),
            f"[{color}]{data_label(s.quality, s.freshness, s.fetched_at, plan.generated_at)}[/{color}]",
        )
    console.print(t)
    style = {"critical": "bold red", "warning": "yellow", "info": "cyan"}
    for a in plan.alerts:
        console.print(f"[{style[a.level]}]• {a.message}[/{style[a.level]}]")

    def table(title: str, items: list[Assignment]) -> None:
        if not items:
            return
        tt = Table(title=title)
        for col in ("ID", "Task", "Project", "P", "Due", "Agent", "Tier/model", "Cost"):
            tt.add_column(col)
        for a in items:
            tt.add_row(
                a.task_id,
                a.title,
                a.project,
                f"P{a.priority}",
                a.deadline or "",
                a.provider
                + ("" if a.ready else " (waiting)")
                + ("" if a.confirmed else " (unconfirmed)"),
                f"{a.tier} · {a.model or ''}",
                "?" if a.cost is None else f"{a.cost * 100:.0f}%",
            )
        console.print(tt)

    table("Today", plan.today)
    table("Later this window", plan.this_window)
    if plan.deferred:
        tt = Table(title="Deferred")
        for col in ("ID", "Task", "Why"):
            tt.add_column(col)
        for d in plan.deferred:
            tt.add_row(d.task_id, d.title, "; ".join(d.reasons[:2]))
        console.print(tt)
    if not (plan.today or plan.this_window or plan.deferred):
        console.print(
            'No open tasks. Add one: [bold]agm task add "Title" -p P1 --due 2026-12-12[/bold]'
        )
