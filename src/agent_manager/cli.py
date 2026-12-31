"""`agm` command line."""

from __future__ import annotations

import json
import platform
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import typer
import yaml
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table

from agent_manager import (
    __version__,
    agents,
    alerts,
    backup,
    collector,
    integrations,
    launcher,
    paths,
    render,
    service,
    store,
)
from agent_manager import config as config_mod
from agent_manager import tasks as tasks_mod
from agent_manager.models import Task, now
from agent_manager.providers.help import fix, fix_added

app = typer.Typer(
    help="Plan your AI agents' quota around deadlines and priorities.",
    no_args_is_help=True,
    add_completion=False,
)
task_app = typer.Typer(help="Add, list and edit tasks.", no_args_is_help=True)
usage_app = typer.Typer(help="Show or set usage readings.", invoke_without_command=True)
hook_app = typer.Typer(help="Agent hooks (Claude Code status line).", no_args_is_help=True)
alerts_app = typer.Typer(help="Desktop alerts: limits and deadlines.", no_args_is_help=True)
backup_app = typer.Typer(help="Back up and restore your tasks, settings and history.")
schedule_app = typer.Typer(help="Run `agm plan` daily via the OS scheduler.", no_args_is_help=True)
mcp_app = typer.Typer(help="MCP server for agents.", invoke_without_command=True)
agent_app = typer.Typer(help="Add any other agent, model or tool.", no_args_is_help=True)
app.add_typer(task_app, name="task")
app.add_typer(agent_app, name="agent")
app.add_typer(usage_app, name="usage")
app.add_typer(hook_app, name="hook")
app.add_typer(schedule_app, name="schedule")
app.add_typer(backup_app, name="backup")
app.add_typer(alerts_app, name="alerts")
app.add_typer(mcp_app, name="mcp")

console = Console()
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


# ------------------------------------------------------------------ parsing helpers


def parse_when(text: str | None) -> datetime | None:
    """ISO date/time, 'sat 18:00', 'tomorrow 9:00', or relative '2d 4h' / '3h 20m'."""
    if not text:
        return None
    s = text.strip().lower()
    rel = re.fullmatch(r"(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?", s)
    if rel and any(rel.groups()):
        d, h, m = (int(x or 0) for x in rel.groups())
        return now() + timedelta(days=d, hours=h, minutes=m)
    m = re.fullmatch(
        r"(today|tomorrow|mon|tue|wed|thu|fri|sat|sun)[a-z]*\s*(\d{1,2})?(?::(\d{2}))?", s
    )
    if m:
        base = datetime.now().astimezone()
        if m.group(1) == "tomorrow":
            day = base + timedelta(days=1)
        elif m.group(1) == "today":
            day = base
        else:
            ahead = (WEEKDAYS.index(m.group(1)) - base.weekday()) % 7
            day = base + timedelta(days=ahead)
        hh, mm = int(m.group(2) or 23), int(m.group(3) or (59 if m.group(2) is None else 0))
        result = day.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if result < base and m.group(1) not in ("today", "tomorrow"):
            result += timedelta(days=7)
        return result
    try:
        dt = datetime.fromisoformat(text.strip())
    except ValueError as exc:
        raise typer.BadParameter(f"can't read time {text!r}") from exc
    return dt if dt.tzinfo else dt.astimezone()


def parse_deadline(text: str | None) -> date | datetime | None:
    if not text:
        return None
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text.strip()):
        return date.fromisoformat(text.strip())
    return parse_when(text)


def _replan() -> None:
    """Republish PLAN.md after an edit. The edit is already saved, so a failure is only reported."""
    try:
        service.replan()
    except (service.PlanUnavailable, OSError) as exc:
        print(f"Saved, but the plan could not be rebuilt: {exc}")


# ------------------------------------------------------------------ top-level commands


@app.command()
def version() -> None:
    """Print the version."""
    console.print(f"agent-manager {__version__}")


@app.command()
def init(examples: bool = typer.Option(False, help="Add example tasks.")) -> None:
    """Create config.yaml and tasks.yaml in the Agent Manager home folder."""
    paths.ensure_home()
    cfg_path = config_mod.write_default()
    if not paths.tasks_file().exists():
        tasks_mod.save(tasks_mod.example_tasks() if examples else [])
    console.print(f"[green]Ready.[/green] Home: {paths.home()}")
    console.print(f"  config: {cfg_path}\n  tasks:  {paths.tasks_file()}")
    console.print(
        "\nNext steps:\n"
        "  1. agm hook install claude      # exact Claude quota via Claude Code's status line\n"
        '  2. agm task add "Finish report" -P college -p P0 --due 2026-12-12\n'
        "  3. agm plan                      # or: agm dashboard\n"
        "  4. agm link <repo> -P <project>  # point AGENTS.md / CLAUDE.md at the plan\n"
        "  5. agm mcp config                # MCP snippet for your agents\n"
        "  6. agm schedule install --at 09:00"
    )


@app.command()
def plan(
    no_refresh: bool = typer.Option(False, "--no-refresh", help="Use cached usage if recent."),
    as_json: bool = typer.Option(False, "--json", help="Print JSON."),
    quiet: bool = typer.Option(False, "--quiet", help="Only write files (for schedulers)."),
) -> None:
    """Read usage, build the plan, write PLAN.md and plan.json."""
    if no_refresh:
        p = service.build_plan(refresh=False)
    else:
        p = service.refresh_plan("schedule" if quiet else "manual")
    if quiet:
        return
    if as_json:
        print(p.model_dump_json(indent=2))
        return
    render.print_plan(p, console)
    console.print(f"\n[dim]Wrote {paths.plan_md()}[/dim]")


@app.command()
def next(
    agent: str | None = typer.Option(None, "--agent", "-a"),
    project: str | None = typer.Option(None, "--project", "-P"),
    later: bool = typer.Option(False, "--later", help="Also offer work planned for later."),
) -> None:
    """Show the next task (optionally for one agent / project)."""
    try:
        p = service.current_plan()
    except service.PlanUnavailable as exc:
        print(exc)
        raise typer.Exit(2) from exc
    step = p.next_step(agent, project, pull_forward=later)
    a = step.task
    if a is None:
        print(step.message)
        if step.status == "later":
            print("Run `agm next --later` to pull it forward.")
        raise typer.Exit(1)
    console.print(
        f"[bold]{a.title}[/bold] ({a.task_id}) → {a.provider_name}, {a.tier} tier"
        + (f" `{a.model}`" if a.model else "")
        + (" (in progress)" if a.in_progress else "")
    )
    if not a.confirmed:
        console.print("  [yellow]unconfirmed[/yellow]: check the agent's quota before you start")
    if a.launch:
        console.print(f"  start: {a.launch}")
    if a.cost is not None:
        print(f"  estimate: {a.cost * 100:.0f}% of the window ({render.cost_basis(a)})")
    console.print(f"  why: {a.reason}")


TAKE_OVER = "Take a task from an agent or session that has stopped working on it."


@app.command()
def start(
    task_id: str,
    agent: str | None = typer.Option(None, "--agent", "-a"),
    take_over: bool = typer.Option(False, "--take-over", help=TAKE_OVER),
) -> None:
    """Mark a task in progress (records a usage snapshot to learn its real cost)."""
    try:
        t = service.start_task(task_id, agent, take_over=take_over)
    except service.TaskTaken as exc:
        print(exc)
        raise typer.Exit(1) from exc
    _replan()
    console.print(f"Started {t.id}: {t.title}")


@app.command("continue")
def continue_task(
    task_id: str,
    agent: str | None = typer.Option(None, "--with", "-w", help="Default: the best one now."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask."),
) -> None:
    """Carry on with a task in another agent, for example when the first hit its limit."""
    try:
        r = service.route_continue(task_id, agent)
        if not r["ok"]:
            print("Can't continue it elsewhere: " + "; ".join(r["reasons"]))
            raise typer.Exit(1)
        print(f"{r['name']} would get this brief:\n\n{r['brief']}\n")
        for line in r["warnings"]:
            print(f"! {line}.")
        for x in r["affected"]:
            print(f"  - '{x['title']}' {x['effect']}")
        if not yes and not typer.confirm(f"Open {r['name']} with it?"):
            raise typer.Exit(1)
        out = service.open_task(task_id, r["agent"], r["model"], r["brief"], take_over=True)
    except (KeyError, FileNotFoundError, service.PlanUnavailable) as exc:
        print(exc)
        raise typer.Exit(1) from exc
    print(out.output)


@backup_app.callback(invoke_without_command=True)
def backup_main(ctx: typer.Context) -> None:
    """Without a subcommand: make a backup now. One is also made before the first change each day."""
    if ctx.invoked_subcommand is None:
        with store.locked():
            name = backup.create()
        print(f"Saved {name} in {backup.folder()}" if name else "There is nothing to back up yet.")


@backup_app.command("list")
def backup_list() -> None:
    """The backups you can restore, newest first."""
    print("\n".join(reversed(backup.names())) or "No backups yet.")


@backup_app.command("restore")
def backup_restore(
    name: str = typer.Argument(..., help="A name from `agm backup list`."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask."),
) -> None:
    """Put your tasks, settings and history back as they were in a backup."""
    if name not in backup.names():
        print(f"No backup named {name}. `agm backup list` shows them.")
        raise typer.Exit(1)
    if not yes and not typer.confirm(f"Replace your tasks, settings and history with {name}?"):
        raise typer.Exit(1)
    before = backup.restore(name)
    print(f"Restored {name}." + (f" What you had is saved as {before}." if before else ""))
    _replan()


@app.command()
def release(task_id: str) -> None:
    """Put a task in progress back in the queue, because nobody is working on it any more."""
    task = tasks_mod.find(tasks_mod.load(), task_id)
    if task is None:
        raise typer.BadParameter(f"no task {task_id}")
    if task.status != "doing":
        print(f"{task.id} is not in progress.")
        raise typer.Exit(1)
    tasks_mod.update(task.id, status="todo")
    print(f"{task.id} is back in the queue.")
    _replan()


@app.command()
def done(
    task_id: str,
    note: str | None = typer.Option(None, "--note", "-n"),
    agent: str | None = typer.Option(None, "--agent", "-a"),
) -> None:
    """Mark a task done and re-plan."""
    t = service.finish_task(task_id, "done", note, agent)
    service.build_plan(refresh=False)
    console.print(f"[green]Done[/green] {t.id}: {t.title}")


@app.command()
def block(
    task_id: str,
    note: str = typer.Option(..., "--note", "-n"),
    agent: str | None = typer.Option(None, "--agent", "-a"),
) -> None:
    """Mark a task blocked and re-plan."""
    t = service.finish_task(task_id, "blocked", note, agent)
    service.build_plan(refresh=False)
    console.print(f"[yellow]Blocked[/yellow] {t.id}: {t.title}")


@app.command()
def dashboard(
    port: int = typer.Option(7878, help="Local port."),
    no_open: bool = typer.Option(False, "--no-open"),
) -> None:
    """Open the local dashboard (one-click refresh, start/done buttons, add tasks)."""
    from agent_manager.dashboard import serve

    paths.ensure_home()
    serve(port=port, open_browser=not no_open)


@app.command("app")
def desktop_app(
    hidden: bool = typer.Option(False, "--hidden", help="Start in the tray."),
    stop: bool = typer.Option(False, "--stop", help="Close the running app."),
    uninstall: bool = typer.Option(False, "--prepare-uninstall", hidden=True),
    smoke_test: Path | None = typer.Option(None, "--smoke-test", hidden=True),
) -> None:
    """Open the desktop app: its own window and a tray icon."""
    from agent_manager import appstate, desktop, sessions

    paths.ensure_home()
    if stop or uninstall:
        try:
            closed, ended = desktop.stop_running(), desktop.end_other_copies()
        except Exception as exc:  # the installer runs this with nobody watching
            desktop.log_error()
            raise typer.Exit(1) from exc
        print(f"app closed: {'yes' if closed else 'no'}; other copies ended: {ended}")
    if uninstall:
        for what in [
            *integrations.forget_this_copy(),
            *sessions.forget_this_copy(),
            *appstate.forget_this_copy(),
        ]:
            print(f"removed: {what}")
    if not (stop or uninstall):
        raise typer.Exit(desktop.run(hidden, smoke_test))


@app.command()
def link(repo: Path, project: str = typer.Option(..., "--project", "-P")) -> None:
    """Link a repo to a project: writes .agent-manager/PLAN.md there and points AGENTS.md at it."""
    paths.ensure_home()
    changed = service.link_project(repo, project)
    service.build_plan(refresh=False)
    for c in changed:
        console.print(f"  updated {c}")
    console.print(f"[green]Linked[/green] {repo} → project '{project}'")


@app.command()
def doctor() -> None:
    """Check every data source and explain how to fix the missing ones."""
    paths.ensure_home()
    cfg = config_mod.load()
    usages = collector.collect(cfg)
    t = Table(title="Data sources")
    for col in ("Agent", "Data", "Source", "Notes"):
        t.add_column(col)
    for u in usages:
        notes = "; ".join(u.errors) or ", ".join(f"{k}={v}" for k, v in u.details.items()) or "ok"
        label = render.data_label(u.quality.value, u.freshness(now()).value, u.fetched_at)
        t.add_row(u.provider, label, u.source, notes)
    console.print(t)
    health = integrations.schedule_health()
    color = {"ok": "green", "unknown": "dim"}.get(health.state, "yellow")
    console.print(f"[{color}]schedule[/{color}]: ", end="")
    print(health.message + ("" if health.state == "ok" else " See `agm schedule status`."))
    for u in usages:
        here = launcher.find_binary(u.provider) is not None
        if u.confirmed(now()):
            continue
        if agents.is_custom(u.provider):
            step = fix_added(cfg.providers[u.provider], u.errors, here)
        else:
            step = fix(u.provider, u.errors, here and u.provider in launcher.AGENTS)
        if step:
            console.print(f"[yellow]{u.provider}[/yellow]: {step}")
            console.print(f"  By hand: agm usage set {u.provider} --help", style="dim")


@app.command()
def ask(
    prompt: str,
    tier: str = typer.Option("low", "--tier", "-t", help="low | mid | high"),
    agent: str | None = typer.Option(None, "--agent", "-a", help="Force an agent."),
    run: bool = typer.Option(False, "--run", help="Run it now, headless and read-only."),
    open_: bool = typer.Option(False, "--open", help="Open an interactive session with it."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask, even if planned work moves."),
) -> None:
    """Route a one-off prompt to the agent with the most room, and optionally run it."""
    use = "open" if open_ and not run else "ask"
    route = service.route_ask(prompt, tier=tier, agent=agent, use=use)
    if not route.get("ok"):
        console.print("[red]No agent available:[/red] " + "; ".join(route.get("reasons", [])))
        raise typer.Exit(1)
    cost = route.get("cost")
    print(
        f"-> {route['name']} ({route['tier']} tier"
        + (f", {route['model']}" if route.get("model") else "")
        + (f", ~{float(cost) * 100:.0f}% of its window" if cost is not None else "")
        + ")"
    )
    print(f"   why: {route['reason']}")
    if not route.get("confirmed"):
        print("   unconfirmed: this agent's quota could not be verified")
    for line in route["warnings"]:
        print(f"   ! {line}")
    for x in route["affected"]:
        print(f"   {'!' if x['worse'] else '-'} '{x['title']}' {x['effect']}")
    for o in route.get("alternatives", []):
        what = f"displaces {o['displaces']} task(s)" if o["displaces"] else "displaces nothing"
        print(f"   or: --agent {o['agent']} ({what})")
    if (run or open_) and route["needs_confirmation"] and not yes:
        if not typer.confirm("Go ahead anyway?"):
            raise typer.Exit(1)
        same, _ = service.check_ask(prompt, tier, str(route["agent"]), str(route["token"]), use)
        if not same:
            print("The plan changed while you decided. Nothing was run; ask again.")
            raise typer.Exit(1)
    if run:
        r = launcher.run_headless(str(route["agent"]), route.get("model"), prompt)
        print(f"\n{r.output}\n\n[{'ok' if r.ok else 'failed'} in {r.seconds}s: {r.command}]")
        service.record_ask(route, r.ok)
        service.reread(str(route["agent"]))
        raise typer.Exit(0 if r.ok else 1)
    if open_:
        r = launcher.open_session(str(route["agent"]), route.get("model"), prompt, None)
        print(r.output)
        return
    print("   add --run to run it here (read-only) or --open for an interactive session")


@app.command("open")
def open_agent(
    agent: str,
    task_id: str | None = typer.Option(None, "--task", help="Seed with a task, open its repo."),
    tier: str = typer.Option("mid", "--tier", "-t"),
    take_over: bool = typer.Option(False, "--take-over", help=TAKE_OVER),
) -> None:
    """Open an agent in a new terminal window (Windows), optionally on a task."""
    cfg = config_mod.load()
    agent = agents.resolve(cfg, agent) or agent
    can = [n for n, p in cfg.providers.items() if agents.can(n, p, "open")]
    if agent not in can:
        raise typer.BadParameter(f"one of {', '.join(can)}")
    if task_id:
        task = tasks_mod.find(tasks_mod.load(), task_id)
        if task is None:
            raise typer.BadParameter(f"no task {task_id}")
        tier = task.tier
    model = cfg.providers[agent].models.get(tier) if agent in cfg.providers else None
    if task_id:
        try:
            print(service.open_task(task.id, agent, model, take_over=take_over).output)
        except service.TaskTaken as exc:
            print(exc)
            raise typer.Exit(1) from exc
    else:
        print(launcher.open_session(agent, model, None, None).output)


# ------------------------------------------------------------------ tasks


@task_app.command("add")
def task_add(
    title: str,
    project: str = typer.Option("general", "--project", "-P"),
    priority: str = typer.Option("P2", "--priority", "-p", help="P0..P3"),
    due: str | None = typer.Option(None, "--due", "-d", help="2026-12-12, 'fri 18:00', '3d'"),
    size: str = typer.Option("M", "--size", "-s", help="S | M | L | XL"),
    tier: str = typer.Option("mid", "--tier", "-t", help="minimum model tier: low | mid | high"),
    agent: list[str] = typer.Option([], "--agent", "-a", help="Allowed agents (repeatable)."),
    notes: str | None = typer.Option(None, "--notes"),
) -> None:
    """Add a task."""
    paths.ensure_home()
    t = Task(
        title=title,
        project=project,
        priority=priority,
        deadline=parse_deadline(due),
        size=size,
        tier=tier,
        agents=agent,
        notes=notes,
    )
    tasks_mod.add(t)
    _replan()
    console.print(f"Added {t.id}: {t.title}")


@task_app.command("list")
def task_list(all_: bool = typer.Option(False, "--all", help="Include done tasks.")) -> None:
    """List tasks."""
    t = Table()
    for col in ("ID", "Title", "Project", "P", "Due", "Size", "Tier", "Agents", "Status"):
        t.add_column(col)
    for x in tasks_mod.load():
        if x.status == "done" and not all_:
            continue
        dl = x.deadline_dt()
        t.add_row(
            x.id,
            x.title,
            x.project,
            f"P{x.priority}",
            dl.strftime("%d %b %H:%M") if dl else "",
            x.size,
            x.tier,
            ",".join(x.agents),
            x.status,
        )
    console.print(t)


@task_app.command("edit")
def task_edit(
    task_id: str,
    title: str | None = typer.Option(None),
    project: str | None = typer.Option(None, "--project", "-P"),
    priority: str | None = typer.Option(None, "--priority", "-p"),
    due: str | None = typer.Option(None, "--due", "-d"),
    size: str | None = typer.Option(None, "--size", "-s"),
    tier: str | None = typer.Option(None, "--tier", "-t"),
    status: str | None = typer.Option(None, "--status"),
    agent: list[str] | None = typer.Option(None, "--agent", "-a"),
) -> None:
    """Edit a task."""
    t = tasks_mod.update(
        task_id,
        title=title,
        project=project,
        priority=priority,
        deadline=parse_deadline(due),
        size=size,
        tier=tier,
        status=status,
        agents=agent or None,
    )
    _replan()
    console.print(f"Updated {t.id}")


@task_app.command("rm")
def task_rm(task_id: str) -> None:
    """Delete a task."""
    t = tasks_mod.remove(task_id)
    if t is None:
        raise typer.BadParameter(f"no task {task_id}")
    _replan()
    console.print(f"Removed {t.id}")


# ------------------------------------------------------------------ usage


@usage_app.callback()
def usage_show(ctx: typer.Context, as_json: bool = typer.Option(False, "--json")) -> None:
    """Show current usage for every agent (live read)."""
    if ctx.invoked_subcommand:
        return
    paths.ensure_home()
    usages = collector.collect(config_mod.load())
    if as_json:
        print(json.dumps([u.model_dump(mode="json") for u in usages], indent=2))
        return
    t = Table(title="Usage")
    for col in ("Agent", "Window", "Used", "Resets", "Data"):
        t.add_column(col)
    for u in usages:
        label = render.data_label(u.quality.value, u.freshness(now()).value, u.fetched_at)
        if not u.windows:
            t.add_row(u.provider, "—", "—", "—", label)
        for w in u.windows:
            t.add_row(
                u.provider,
                w.label or w.name,
                "?" if w.reset_inferred else f"{w.used * 100:.0f}%",
                w.resets_at.astimezone().strftime("%a %d %b %H:%M") if w.resets_at else "—",
                f"{label} · {u.source}",
            )
    console.print(t)


@usage_app.command("set")
def usage_set(
    provider: str,
    weekly: float | None = typer.Option(None, help="Weekly % used (0-100)."),
    five_hour: float | None = typer.Option(None, "--five-hour", help="5-hour % used."),
    resets: str | None = typer.Option(None, help="Weekly reset: 'sat 18:00', '2d 4h', ISO."),
    five_hour_resets: str | None = typer.Option(None, "--five-hour-resets"),
    spent: float | None = typer.Option(None, help="API spend this month in USD."),
) -> None:
    """Enter a reading by hand (fallback when no automatic source works)."""
    paths.ensure_home()
    data: dict[str, object] = {}
    if weekly is not None:
        data["weekly_pct"] = weekly
    if five_hour is not None:
        data["five_hour_pct"] = five_hour
    if resets:
        data["weekly_resets_at"] = parse_when(resets).isoformat()
    if five_hour_resets:
        data["five_hour_resets_at"] = parse_when(five_hour_resets).isoformat()
    if spent is not None:
        data["spent_usd"] = spent
    if not data:
        raise typer.BadParameter("give at least one of --weekly, --five-hour, --spent")
    store.set_manual(provider, data)
    console.print(f"Saved manual reading for {provider}.")


@usage_app.command("report")
def usage_report(agent: str) -> None:
    """Send usage from a script: reads JSON from standard input (docs/ADD_AN_AGENT.md)."""
    from agent_manager.providers import custom

    paths.ensure_home()
    try:
        report = custom.parse(sys.stdin.read().lstrip("\ufeff"))
        service.report_usage(agent, report.model_dump(mode="json", exclude_none=True), "script")
    except (KeyError, ValueError) as exc:
        print(exc.args[0] if isinstance(exc, KeyError) else exc, file=sys.stderr)
        raise typer.Exit(1) from exc
    print(f"Saved usage for {agent}.")


@usage_app.command("clear")
def usage_clear(provider: str) -> None:
    """Remove a manual reading."""
    store.clear_manual(provider)
    console.print(f"Cleared manual reading for {provider}.")


# ------------------------------------------------------------------ added agents


def _show_definition(d: agents.Definition) -> None:
    models = ", ".join(f"{k}: {v}" for k, v in d.models.items())
    for label, value in (
        ("Name", d.name),
        ("Kind", d.kind),
        ("Models", models),
        ("Opens with", d.open),
        ("Asks with", d.ask),
        ("Reads usage with", d.usage),
    ):
        if value:
            print(f"  {label}: {value}")


@agent_app.command("list")
def agent_list() -> None:
    """Every agent, and the ready-made ones you can add."""
    cfg = config_mod.load()
    for name, p in cfg.providers.items():
        kind = "added" if agents.is_custom(name) else "built in"
        print(f"{name:<16} {p.display_name or name} ({kind}{'' if p.enabled else ', off'})")
    print("\nReady-made: " + ", ".join(agents.PRESETS))
    print("Add one: agm agent add --preset ollama. Any other: agm agent add --help")


@agent_app.command("add")
def agent_add(
    name: str | None = typer.Argument(None, help="What to call it."),
    preset: str | None = typer.Option(None, help="Start from a ready-made one."),
    file: Path | None = typer.Option(None, "--file", help="Start from a shared agent."),
    kind: str | None = typer.Option(None, help="subscription | api | local (no limit)"),
    model: list[str] = typer.Option([], help="low=NAME, mid=NAME or high=NAME (repeatable)."),
    open_: str | None = typer.Option(None, "--open", help='"tool --model {model} {prompt}"'),
    ask_: str | None = typer.Option(None, "--ask", help="One question; must not change files."),
    usage: str | None = typer.Option(None, help="Command that prints usage as JSON."),
    budget: float | None = typer.Option(None, help="Monthly budget in USD (api)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Don't ask before saving."),
) -> None:
    """Add an agent, model or tool that isn't built in."""
    try:
        if preset is not None and preset not in agents.PRESETS:
            raise ValueError(f"ready-made agents: {', '.join(agents.PRESETS)}")
        base: dict = {}
        if preset:
            base = agents.PRESETS[preset].model_dump(exclude_none=True)
        elif file:
            shared = agents.parse_shared(file.read_text(encoding="utf-8-sig"))
            base = shared.model_dump(exclude_none=True)
        given = dict(name=name, kind=kind, open=open_, ask=ask_, usage=usage)
        given["monthly_budget_usd"] = budget
        base.update({k: v for k, v in given.items() if v is not None})
        for entry in model:
            tier, sep, value = entry.partition("=")
            if not sep:
                raise ValueError("write a model as low=NAME, mid=NAME or high=NAME")
            base["models"] = {**base.get("models", {}), tier: value}
        if not base.get("name"):
            raise ValueError("give it a name")
        definition = agents.Definition.model_validate(base)
        _show_definition(definition)
        if not yes and not typer.confirm("Add this agent?"):
            raise typer.Exit(1)
        paths.ensure_home()
        config_mod.write_default()
        added = agents.save(definition)
    except ValidationError as exc:
        print(agents.plain(exc), file=sys.stderr)
        raise typer.Exit(1) from exc
    except (ValueError, OSError) as exc:
        print(exc, file=sys.stderr)
        raise typer.Exit(1) from exc
    service.reread(added)
    print(f"Added {definition.name} as '{added}'.")


@agent_app.command("remove")
def agent_remove(name: str) -> None:
    """Remove an agent you added."""
    try:
        agents.remove(agents.resolve(config_mod.load(), name) or name)
    except (KeyError, ValueError) as exc:
        print(exc.args[0], file=sys.stderr)
        raise typer.Exit(1) from exc
    service.replan()
    print(f"Removed {name}.")


@agent_app.command("share")
def agent_share(name: str) -> None:
    """Print an agent you added, for someone else to add with --file."""
    try:
        print(agents.shared(agents.resolve(config_mod.load(), name) or name), end="")
    except (KeyError, ValueError) as exc:
        print(exc.args[0], file=sys.stderr)
        raise typer.Exit(1) from exc


# ------------------------------------------------------------------ hooks


@hook_app.command("claude-statusline", hidden=True)
def hook_claude_statusline() -> None:
    """Status line command for Claude Code: caches rate limits, prints a short line."""
    from agent_manager.providers.claude import record_statusline

    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}
    try:
        paths.ensure_home()
        record_statusline(payload)
    except OSError:
        pass
    chained = integrations.run_chained_statusline(raw)
    if chained is not None:
        print(chained)
        return
    rl = payload.get("rate_limits") or {}
    bits = []
    for key, label in (("five_hour", "5h"), ("seven_day", "wk")):
        v = (rl.get(key) or {}).get("used_percentage")
        if v is not None:
            bits.append(f"{label} {float(v):.0f}%")
    try:
        nxt = service.preview_plan().next_for(provider="claude")
    except service.PlanUnavailable:
        nxt = None  # never break the status line
    if nxt:
        bits.append(f"{'next' if nxt.confirmed else 'next (unconfirmed)'}: {nxt.title[:40]}")
    model = (payload.get("model") or {}).get("display_name")
    print(" · ".join(([model] if model else []) + bits))


@hook_app.command("claude-event", hidden=True)
def hook_claude_event() -> None:
    """Claude Code runs this when a session starts, asks, stops or ends. Always succeeds."""
    from agent_manager import sessions

    try:
        event = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace"))
        if isinstance(event, dict):
            sessions.record(event)
    except (OSError, ValueError):
        pass


@hook_app.command("install")
def hook_install(agent: str = typer.Argument("claude")) -> None:
    """Install the hook for an agent (currently: claude)."""
    if agent != "claude":
        raise typer.BadParameter(
            "only 'claude' has a hook; Codex and Antigravity are read directly"
        )
    paths.ensure_home()
    console.print(integrations.install_claude_hook())


@hook_app.command("uninstall")
def hook_uninstall(agent: str = typer.Argument("claude")) -> None:
    """Remove the hook and restore your previous status line."""
    console.print(integrations.uninstall_claude_hook())


# ------------------------------------------------------------------ schedule / mcp


@schedule_app.command("install")
def schedule_install(at: str = typer.Option("09:00", "--at", help="HH:MM local time")) -> None:
    """Refresh the plan every day at a fixed time."""
    console.print(integrations.install_schedule(at))


@schedule_app.command("status")
def schedule_status() -> None:
    """Show whether the daily refresh is on, when it last worked and what went wrong."""
    _print_schedule(integrations.schedule_health())


@schedule_app.command("enable")
def schedule_enable() -> None:
    """Turn a disabled daily refresh back on."""
    _print_schedule(integrations.enable_schedule())


def _print_schedule(health: integrations.ScheduleHealth) -> None:
    print(health.message)
    if health.state == "disabled":
        print("  turn it on: agm schedule enable")
    if health.state == "missing":
        print("  install it: agm schedule install --at 09:00")
    for label, at in (("last run", health.last_run), ("next run", health.next_run)):
        if at is not None:
            print(f"  {label}: {at.astimezone():%a %d %b %H:%M}")
    if health.missed_runs:
        print(f"  missed runs: {health.missed_runs}")
    names = {"schedule": "daily refresh", "manual": "refresh by hand"}
    for source, entry in (store.read_json(paths.refresh_log(), {}) or {}).items():
        for key, what in (("last_success", "worked"), ("last_error_at", "had a problem")):
            if entry.get(key):
                at = datetime.fromisoformat(entry[key]).astimezone()
                detail = f": {entry['last_error']}" if key == "last_error_at" else ""
                print(f"  {names.get(source, source)} last {what} {at:%a %d %b %H:%M}{detail}")


@alerts_app.command("on")
def alerts_on() -> None:
    """Check in the background and notify you (Windows). Elsewhere, run `agm alerts watch`."""
    if platform.system() != "Windows":
        print("Background alerts are only on Windows so far. Run `agm alerts watch` in a terminal.")
        raise typer.Exit(1)
    try:
        integrations.install_alerts()
        alerts.deliver("Agent Manager", "Alerts are on.")
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        print(f"Couldn't turn alerts on: {exc}")
        raise typer.Exit(1) from exc
    print(
        f"Alerts are on: checked every {integrations.ALERTS_EVERY_MINUTES} minutes, except in quiet "
        "hours (`alerts:` in config.yaml). `agm alerts off` turns them off."
    )


@alerts_app.command("off")
def alerts_off() -> None:
    """Stop the background checks."""
    try:
        print("Alerts are off." if integrations.uninstall_alerts() else "Alerts were not on.")
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"Couldn't turn alerts off: {exc}")
        raise typer.Exit(1) from exc


@alerts_app.command("status")
def alerts_status() -> None:
    """Whether alerts are on, and when they last checked."""
    if platform.system() == "Windows":
        try:
            print("Alerts are on." if integrations.alerts_installed() else "Alerts are off.")
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Can't tell whether alerts are on: {exc}")
    state = alerts.load_state()
    print(f"Last check: {state.get('checked_at', 'never')}")
    if state.get("error"):
        print(f"Last problem: {state['error']}")


@alerts_app.command("check")
def alerts_check(quiet: bool = typer.Option(False, "--quiet", hidden=True)) -> None:
    """Check once and notify about anything new."""
    sent = alerts.check()
    if not quiet:
        print("\n".join(sent) or "Nothing new.")


@alerts_app.command("watch")
def alerts_watch(
    every: int = typer.Option(integrations.ALERTS_EVERY_MINUTES, "--every", min=5, help="Minutes."),
) -> None:
    """Keep checking until you press Ctrl+C."""
    print(f"Checking every {every} minutes. Ctrl+C to stop.")
    try:
        while True:
            for line in alerts.check():
                print(line)
            time.sleep(every * 60)
    except KeyboardInterrupt:
        pass


@schedule_app.command("uninstall")
def schedule_uninstall() -> None:
    """Remove the daily schedule."""
    console.print(integrations.uninstall_schedule())


@mcp_app.callback()
def mcp_run(ctx: typer.Context) -> None:
    """Run the MCP server on stdio (configure your agent to launch `agm mcp`)."""
    if ctx.invoked_subcommand:
        return
    from agent_manager.mcp_server import run

    paths.ensure_home()
    run()


@mcp_app.command("config")
def mcp_config() -> None:
    """Print an MCP server config snippet for Claude Code, Codex, Antigravity, etc."""
    command, *args = integrations.self_argv("mcp")
    exe = Path(command).as_posix()
    # Plain print: rich would treat [mcp_servers.agent-manager] as a style tag and drop it.
    print(integrations.mcp_config_snippet())
    print(
        "\nClaude Code:\n"
        f"  claude mcp add --scope user agent-manager -- {integrations.self_command('mcp')}\n"
        "\nCodex (~/.codex/config.toml):\n"
        "  [mcp_servers.agent-manager]\n"
        f'  command = "{exe}"\n'
        f"  args = {json.dumps(args)}\n"
        "\nAntigravity: paste the JSON above into its MCP settings (mcp_config.json)."
    )


def main() -> None:
    try:
        app()
    except (service.PlanUnavailable, yaml.YAMLError, ValidationError) as exc:
        # A typo in config.yaml or tasks.yaml: say what is wrong, not where Python noticed.
        print(f"Agent Manager can't read its files: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()
