"""High-level operations shared by the CLI, MCP server and dashboard."""

from __future__ import annotations

import contextlib
import hashlib
import json
import subprocess
from dataclasses import asdict
from datetime import datetime, time, timedelta
from pathlib import Path
from uuid import uuid4

import yaml

from agent_manager import __version__, collector, integrations, measure, paths, render, store
from agent_manager import config as config_mod
from agent_manager import tasks as tasks_mod
from agent_manager.config import Config
from agent_manager.models import LIVE_FOR, Freshness, ProviderUsage, Quality, Task, now
from agent_manager.planner import DUE_SOON, LONG_RUNNING, Plan, changes, make_plan, task_cost
from agent_manager.providers._util import NO_WINDOW

REPO_PLAN_DIR = ".agent-manager"


class PlanUnavailable(RuntimeError):
    """The plan's inputs can't be read, so there is no plan to act on (never fall back to an old one)."""


# ------------------------------------------------------------------ the current plan


def input_revision() -> str:
    """Fingerprint of everything a plan is computed from, so any edit makes the saved plan obsolete."""
    h = hashlib.sha256(__version__.encode())
    for path in (
        paths.tasks_file(),
        paths.config_file(),
        paths.links_file(),
        paths.usage_cache(),
        paths.manual_usage_file(),
        paths.ledger_file(),
    ):
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            data = b"\0missing"
        except OSError as exc:
            raise PlanUnavailable(f"can't read {path}: {exc}") from exc
        h.update(f"{path.name}:{len(data)}:".encode())
        h.update(data)
    return h.hexdigest()


def _valid_until(
    config: Config, usages: list[ProviderUsage], tasks: list[Task], at: datetime
) -> datetime:
    """The next moment the same inputs would give a different plan or a reading is due again."""
    by_name = {u.provider: u for u in usages}
    midnight = datetime.combine(at.astimezone().date() + timedelta(days=1), time.min).astimezone()
    bounds = [midnight]
    for name in config.enabled_providers():
        u = by_name.get(name)
        if u is None or collector.needs_refresh(u, at):
            return at
        confirmed = u.confirmed(at)
        recheck = LIVE_FOR if confirmed else collector.MAX_AGE
        bounds.append((u.checked_at or u.fetched_at) + recheck)
        if confirmed and u.quality != Quality.MANUAL:
            bounds.append(u.fetched_at + LIVE_FOR)
        bounds += [w.resets_at for w in u.windows if w.resets_at is not None]
    for t in tasks:
        deadline = t.deadline_dt()
        if t.status != "done" and deadline is not None:
            bounds += [deadline - DUE_SOON, deadline]
        if t.status == "doing" and t.started_at is not None:
            bounds.append(t.started_at + LONG_RUNNING)
    return min(b for b in bounds if b > at)


def _compute(usages: list[ProviderUsage] | None = None) -> Plan:
    """Plan from the files as they are now; `usages` defaults to the cached readings. No probes."""
    try:
        # Fingerprint first: an edit that lands while we compute must invalidate this plan.
        revision = input_revision()
        cfg = config_mod.load()
        tasks = tasks_mod.load()
        if usages is None:
            usages = collector.cached(cfg)
        at = now()
        plan = make_plan(cfg, usages, tasks, at)
    except (yaml.YAMLError, ValueError, TypeError, AttributeError, OSError) as exc:
        raise PlanUnavailable(f"can't build a plan: {exc}") from exc
    plan.revision = revision
    plan.valid_until = _valid_until(cfg, usages, tasks, at)
    return plan


def _load_config() -> Config:
    try:
        return config_mod.load()
    except (yaml.YAMLError, ValueError, TypeError, AttributeError, OSError) as exc:
        raise PlanUnavailable(f"can't read {paths.config_file()}: {exc}") from exc


def record_refresh(source: str, published: bool, problem: str | None = None) -> None:
    """Remember the last full refresh per source ("schedule" or "manual"), for `agm schedule status`."""
    log = store.read_json(paths.refresh_log(), {}) or {}
    at = now().isoformat()
    entry = {"last_success": at} if published else dict(log.get(source) or {})
    if problem is not None:
        entry |= {"last_error": problem, "last_error_at": at}
    store.write_json(paths.refresh_log(), {**log, source: entry})


def refresh_plan(source: str = "manual") -> Plan:
    """Read every provider and publish the plan, recording whether that worked."""
    try:
        plan = build_plan(refresh=True)
    except (PlanUnavailable, OSError) as exc:
        with contextlib.suppress(OSError):
            record_refresh(source, False, str(exc))
        raise
    unread = [s.name for s in plan.providers if s.freshness != Freshness.CURRENT.value]
    record_refresh(source, True, f"no live reading for {', '.join(unread)}" if unread else None)
    return plan


def build_plan(refresh: bool = True) -> Plan:
    """Build and publish the plan. refresh=False re-reads only the providers that are due."""
    paths.ensure_home()
    cfg = _load_config()
    plan = _compute(collector.collect(cfg) if refresh else collector.cached_or_collect(cfg))
    write_outputs(plan)
    return plan


def replan() -> Plan:
    """Rebuild and publish straight after an edit, from cached readings, without probing."""
    paths.ensure_home()
    plan = _compute()
    write_outputs(plan)
    return plan


def current_plan() -> Plan:
    """The plan every interface must answer from.

    Reuses the saved plan only while its inputs are unchanged and it hasn't expired; otherwise
    rebuilds. Raises PlanUnavailable rather than returning an outdated plan.
    """
    plan = load_plan()
    return plan if _still_holds(plan) else build_plan(refresh=False)


def _still_holds(plan: Plan | None) -> bool:
    return (
        plan is not None
        and plan.valid_until is not None
        and plan.generated_at <= now() < plan.valid_until
        and plan.revision == input_revision()
    )


def plan_without_waiting() -> tuple[Plan, bool]:
    """The best plan available at once, and whether some agent is due for another reading.

    Old readings in it are marked as such, as everywhere else.
    """
    plan = load_plan()
    if _still_holds(plan):
        return plan, False
    cfg = _load_config()
    known = {u.provider: u for u in store.load_usage()}
    at = now()
    due = any(
        n not in known or collector.needs_refresh(known[n], at) for n in cfg.enabled_providers()
    )
    return replan(), due


def read_due_agents() -> None:
    """Re-read the agents that are due. Slow: it may run their command-line tools."""
    collector.cached_or_collect(_load_config())


def preview_plan() -> Plan:
    """The current plan from cached readings only: writes nothing, probes nothing (status line)."""
    return _compute()


def load_plan() -> Plan | None:
    """The last saved plan, however old. For history only; use `current_plan` to act on."""
    data = store.read_json(paths.plan_json())
    if not data:
        return None
    try:
        return Plan.model_validate(data)
    except ValueError:
        return None


def write_outputs(plan: Plan) -> list[Path]:
    written = []
    store.write_json(paths.plan_json(), plan.model_dump(mode="json"))
    store.write_text(paths.plan_md(), render.to_markdown(plan))
    written.append(paths.plan_md())
    cfg = config_mod.load()
    for name, proj in cfg.projects.items():
        if not proj.repo:
            continue
        repo = Path(proj.repo).expanduser()
        if not repo.is_dir():
            continue
        target = repo / REPO_PLAN_DIR / "PLAN.md"
        try:
            target.parent.mkdir(exist_ok=True)
            store.write_text(target, render.to_markdown(plan, project=name))
            written.append(target)
        except OSError:
            continue
    return written


# ------------------------------------------------------------------ progress + calibration


def _assigned_provider(task_id: str) -> str | None:
    plan = load_plan()
    if not plan:
        return None
    for a in plan.today + plan.this_window:
        if a.task_id == task_id:
            return a.provider
    return None


class TaskTaken(ValueError):
    """Someone else is working on this task. Only the user can say that they stopped."""


def _check_owner(task: Task, agent: str | None, session: str | None) -> None:
    if task.status != "doing":
        return
    other_agent = bool(agent and task.agent and agent != task.agent)
    other_session = bool(session and task.session and session != task.session)
    if other_agent or other_session:
        who = task.agent if other_agent else f"another {task.agent or 'agent'} session"
        raise TaskTaken(
            f"'{task.title}' is already being worked on by {who}. If that has stopped, the user "
            "can hand it over (take_over in MCP, --take-over on the command line)."
        )


def _find(task_id: str) -> Task:
    task = tasks_mod.find(tasks_mod.load(), task_id)
    if task is None:
        raise KeyError(f"no task with id {task_id!r}")
    return task


def _claim(
    task_id: str,
    agent: str | None,
    session: str | None,
    take_over: bool,
    new_session: bool = False,
) -> tuple[Task, Task]:
    """Make `agent` the one owner of a task, or raise TaskTaken. Returns it before and after.

    `new_session`: a session is about to be opened, so any session already on the task is another.
    """
    with store.locked():
        before = _find(task_id)
        agent = agent or before.agent or _assigned_provider(before.id)
        if not take_over:
            _check_owner(before, agent, uuid4().hex if new_session else session)
        same = before.status == "doing" and before.agent == agent
        session = session or (before.session if same and not take_over else None)
        # Clear first: `update` skips empty values.
        if before.session and not session:
            tasks_mod.restore(before.model_copy(update={"session": None}))
        return before, tasks_mod.update(before.id, status="doing", agent=agent, session=session)


def start_task(
    task_id: str,
    provider: str | None = None,
    session: str | None = None,
    take_over: bool = False,
) -> Task:
    """Claim a task for an agent. Of two sessions racing for it, exactly one succeeds."""
    old, task = _claim(task_id, provider, session, take_over)
    if task.agent:
        before = measure.snapshot(task.agent, task.tier, config_mod.load())
        measure.record_start(task, task.agent, before, resumed=old.status == "doing")
    return task


def open_task(
    task_id: str,
    agent: str,
    model: str | None,
    prompt: str | None = None,
    take_over: bool = False,
):
    """Open an agent on a task in its repo. The task counts as started only if the agent opened."""
    from agent_manager import launcher

    old, task = _claim(task_id, agent, None, take_over, new_session=True)
    try:
        # Read first: the session starts spending straight away.
        before = measure.snapshot(agent, task.tier, config_mod.load())
        prompt = prompt or task.title + (f"\n\n{task.notes}" if task.notes else "")
        result = launcher.open_session(agent, model, prompt, project_folder(task.project))
    except Exception:
        tasks_mod.restore(old)
        raise
    if result.ok:
        measure.record_start(task, agent, before, resumed=old.status == "doing")
    else:
        tasks_mod.restore(old)
    replan()
    return result


def _git(repo: str, *args: str) -> str:
    """Read-only git output, or "" when there is none."""
    try:
        out = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", repo, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            stdin=subprocess.DEVNULL,
            creationflags=NO_WINDOW,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.rstrip() if out.returncode == 0 else ""


BRIEF_FILES = 30


def brief(task: Task) -> str:
    """What another agent needs to carry on. Only facts we have; file names, never contents."""
    lines = [f"Continue this unfinished task: {task.title}"]
    if task.deadline_dt():
        lines.append(f"Due: {task.deadline}")
    if task.notes:
        lines += ["", "Notes:", task.notes]
    repo = project_folder(task.project)
    status = _git(repo, "status", "--short", "--branch") if repo else ""
    if status:
        branch, *changed = status.splitlines()
        lines += ["", f"Git branch: {branch.removeprefix('## ')}"]
        if last := _git(repo, "log", "-1", "--format=%h %s"):
            lines.append(f"Last commit: {last}")
        lines.append("Uncommitted changes:" if changed else "No uncommitted changes.")
        lines += changed[:BRIEF_FILES]
        if len(changed) > BRIEF_FILES:
            lines.append(f"... and {len(changed) - BRIEF_FILES} more")
    who = f"Another agent ({task.agent})" if task.agent else "Another agent"
    lines += [
        "",
        f"{who} worked on this before you. Nothing here says what works: look at the changes and run "
        "the tests before you edit. Keep its changes unless they are wrong. First tell me in a few "
        "lines what is done and what is left.",
    ]
    return "\n".join(lines)


def route_continue(task_id: str, agent: str | None = None) -> dict[str, object]:
    """Where a task could carry on instead of its current agent, and the brief for it.

    Planned like an ask: it says which planned tasks would lose their place. Changes nothing;
    `open_task(..., prompt=brief, take_over=True)` does the move.
    """
    from agent_manager import launcher

    task = _find(task_id)
    if not task.open:
        return {"ok": False, "reasons": [f"'{task.title}' is {task.status}"]}
    cfg = _load_config()
    allowed = [
        a
        for a in launcher.startable(cfg)
        if a != task.agent
        and (not task.agents or a in task.agents)
        and agent in (None, a)
        and launcher.find_binary(a)
    ]
    if not allowed:
        return {"ok": False, "reasons": ["no other installed agent may do this task"]}
    usages = collector.cached_or_collect(cfg)
    others = [t for t in tasks_mod.load() if t.id != task.id]
    before = make_plan(cfg, usages, others)
    moved = task.model_copy(update={"status": "todo", "agent": None, "session": None})
    route = _ask_option(cfg, usages, others, moved, before, allowed)
    if route["ok"]:
        route["brief"] = brief(task)
        if task.status == "doing":
            who = cfg.providers[task.agent].display_name if task.agent in cfg.providers else None
            route["warnings"] = [
                f"Stop {who or 'the other session'} on this task first, or both will edit the "
                "same files",
                *route["warnings"],
            ]
    return route


def finish_task(
    task_id: str,
    status: str = "done",
    note: str | None = None,
    provider: str | None = None,
    session: str | None = None,
    attempt: int | None = None,
) -> Task:
    """Mark a task done/blocked, record it in the ledger and learn its real cost.

    Safe to repeat: the same report for the same attempt changes nothing and is charged once.
    `attempt` is the one the caller worked on; a report about an earlier one changes nothing.
    """
    with store.locked():
        task = _find(task_id)
        if attempt is not None and attempt != task.attempt:
            return task
        reported = [
            e.status
            for e in store.read_ledger()
            if e.task_id == task.id
            and e.attempt == task.attempt
            and e.status in ("done", "blocked")
        ]
        if task.status == status and status in reported:
            return task
        if session:  # the user may always close a task; another session may not
            _check_owner(task, None, session)
        owner = task.agent
        # Reopened by editing tasks.yaml, where nothing counts attempts for us.
        number = task.attempt + 1 if task.open and reported else task.attempt
        task = tasks_mod.update(task.id, status=status, notes=note, attempt=number)
        start = measure.pop_start(task.id)
    provider = provider or (start or {}).get("provider") or owner or _assigned_provider(task.id)
    if not provider:
        return task
    cfg = config_mod.load()
    if provider not in cfg.providers:
        return task
    planned = task_cost(task, task.tier, provider, cfg.providers[provider], cfg, calibrated=False)
    actual, sample = measure.measure(task, provider, start, cfg)
    store.append_ledger(
        store.LedgerEntry(
            task_id=task.id,
            attempt=task.attempt,
            project=task.project,
            provider=provider,
            tier=task.tier,
            size=task.size,
            status="done" if status == "done" else status,
            planned_cost=planned,
            actual_cost=actual,
            sample=sample,
            note=note,
        )
    )
    return task


# ------------------------------------------------------------------ quick asks


ASK_PROJECT = "quick-ask"


def _fmt_share(fraction: float) -> str:
    pct = max(0.0, fraction) * 100
    return f"{pct:.0f}%" if pct >= 10 else f"{pct:.1f}%"


def _ask_option(
    cfg: Config,
    usages: list[ProviderUsage],
    tasks: list[Task],
    probe: Task,
    before: Plan,
    agents: list[str],
) -> dict[str, object]:
    """Where the planner puts the ask among `agents`, and what that does to the planned tasks."""
    probe = probe.model_copy(update={"agents": agents})
    after = make_plan(cfg, usages, [*tasks, probe], before.generated_at)
    a = next((x for x in after.today + after.this_window if x.task_id == probe.id), None)
    if a is None:
        d = next((x for x in after.deferred if x.task_id == probe.id), None)
        return {"ok": False, "reasons": d.reasons if d else ["no agent available"]}
    affected = [asdict(c) for c in changes(before, after)]
    summary = next(p for p in before.providers if p.provider == a.provider)
    spare = None if summary.plannable is None else max(0.0, summary.plannable - summary.allocated)
    warnings = []
    if not a.ready:
        warnings.append(f"{a.provider_name} has no quota left in its {summary.short_name} window")
    if any(x["worse"] for x in affected):
        tight = spare is not None and spare < (a.cost or 0.0)
        room = "" if not tight else f", but only {_fmt_share(spare)} isn't already planned"
        warnings.append(f"This takes about {_fmt_share(a.cost or 0.0)} of {a.provider_name}{room}")
    return {
        "ok": True,
        "agent": a.provider,
        "name": a.provider_name,
        "model": a.model,
        "tier": a.tier,
        "cost": a.cost,
        "spare": spare,
        "reason": a.reason,
        "confirmed": a.confirmed,
        "ready": a.ready,
        "installed": True,  # only installed agents get here; kept for older clients
        "affected": affected,
        "warnings": warnings,
        "needs_confirmation": bool(warnings),
    }


def route_ask(
    prompt: str,
    tier: str = "low",
    size: str = "S",
    agent: str | None = None,
    use: str = "ask",
) -> dict[str, object]:
    """Pick the agent for a one-off prompt with the same planner rules as tasks.

    The ask is planned as an unsaved task next to the open tasks, and compared with the plan
    without it. An agent that costs no planned task its place wins; when there is none,
    `needs_confirmation` is set and `affected` says which tasks would lose out. `token` identifies
    this decision, see `check_ask`. Nothing is written.
    """
    from agent_manager import launcher

    cfg = _load_config()
    usages = collector.cached_or_collect(cfg)
    try:
        tasks = tasks_mod.load()
    except (yaml.YAMLError, ValueError, TypeError, AttributeError, OSError) as exc:
        raise PlanUnavailable(f"can't read {paths.tasks_file()}: {exc}") from exc
    probe = Task(
        title=prompt.strip()[:80] or "quick ask",
        project=ASK_PROJECT,
        priority=1,
        size=size,
        tier=tier,
    )
    before = make_plan(cfg, usages, tasks)
    can = launcher.startable(cfg, use)
    wanted = [a for a in can if agent in (None, a)]
    if not wanted:
        who = "no enabled agent" if agent is None else agent
        return {"ok": False, "reasons": [f"{who} can be used for this"]}
    # An ask needs the agent's CLI on this machine, however much quota it has.
    left = [a for a in wanted if launcher.find_binary(a)]
    if not left:
        return {"ok": False, "reasons": [f"{a} CLI is not installed here" for a in wanted]}

    # The planner's favourite first, then its next choice without that one, and so on.
    options: list[dict[str, object]] = []
    refused: dict[str, object] = {}
    while left:
        option = _ask_option(cfg, usages, tasks, probe, before, left)
        if not option["ok"]:
            refused = option
            break
        options.append(option)
        if not option["needs_confirmation"]:
            break
        left.remove(str(option["agent"]))
    if not options:
        return refused

    def harm(option: dict[str, object]) -> tuple[bool, int]:
        return not option["ready"], sum(x["worse"] for x in option["affected"])

    best = min(options, key=harm)  # ties keep the planner's order
    if best["needs_confirmation"]:
        others = [
            _ask_option(cfg, usages, tasks, probe, before, [name])
            for name in can
            if name != best["agent"] and launcher.find_binary(name)
        ]
        best["alternatives"] = [
            {
                "agent": o["agent"],
                "name": o["name"],
                "cost": o["cost"],
                "displaces": sum(x["worse"] for x in o["affected"]),
                "needs_confirmation": o["needs_confirmation"],
            }
            for o in others
            if o["ok"]
        ]
    decision = [prompt.strip(), best["agent"], best["model"], best["tier"], best["confirmed"]]
    decision += [best["warnings"] and best["affected"]]
    best["token"] = hashlib.sha256(json.dumps(decision, default=str).encode()).hexdigest()[:16]
    return best


def check_ask(
    prompt: str, tier: str, agent: str, token: str | None, use: str = "ask"
) -> tuple[bool, dict]:
    """Route again right before running. False: the user has to decide on the returned route.

    `token` is the decision the user approved. Without one, only an ask that costs no planned
    task its place may run.
    """
    route = route_ask(prompt, tier=tier, agent=agent, use=use)
    if not route["ok"]:
        return False, route
    approved = route["token"] == token if token else not route["needs_confirmation"]
    return approved, route


def record_ask(route: dict, ok: bool) -> None:
    """Put an ask that ran in the ledger, so spend adds up. The prompt itself is not stored."""
    store.append_ledger(
        store.LedgerEntry(
            task_id=f"ask-{uuid4().hex[:8]}",
            project=ASK_PROJECT,
            provider=str(route["agent"]),
            tier=str(route["tier"]),
            size="S",
            status="done" if ok else "failed",
            planned_cost=route["cost"] if ok else None,
        )
    )


def reread(provider: str) -> Plan:
    """Read one provider again, after using it, and publish the plan."""
    collector.collect(_load_config(), only=[provider])
    return replan()


def report_usage(name: str, report: dict, by: str) -> Plan:
    """Take usage numbers sent to us. Only for added agents: we read the built-in ones ourselves."""
    from agent_manager import agents
    from agent_manager.providers import custom

    cfg = _load_config()
    agent = agents.resolve(cfg, name)
    if agent is None:
        raise KeyError(f"no agent named {name}")
    if not agents.is_custom(agent):
        raise ValueError(f"Agent Manager reads {agent} itself")
    if cfg.providers[agent].kind == "local":
        raise ValueError(f"{agent} has no limit to report")
    good = custom.check(report)
    store.set_report(agent, good.model_dump(mode="json", exclude_none=True), by)
    return reread(agent)


def link_project(repo: Path, project: str) -> list[str]:
    """Point a repo's agents at the plan and remember the folder. Returns the files changed."""
    changed = integrations.link_repo(repo, project)
    with store.locked():
        links = store.read_json(paths.links_file(), {}) or {}
        links[project] = str(repo.expanduser().resolve())
        store.write_json(paths.links_file(), links)
    return changed


def project_folder(project: str) -> str | None:
    return config_mod.load().project(project).repo
