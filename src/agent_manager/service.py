"""High-level operations shared by the CLI, MCP server and dashboard."""

from __future__ import annotations

import contextlib
import hashlib
from datetime import datetime, time, timedelta
from pathlib import Path

import yaml

from agent_manager import __version__, collector, paths, render, store
from agent_manager import config as config_mod
from agent_manager import tasks as tasks_mod
from agent_manager.config import Config
from agent_manager.models import LIVE_FOR, Freshness, ProviderUsage, Quality, Task, now
from agent_manager.planner import DUE_SOON, Plan, make_plan, task_cost

STARTS_FILE = "task_starts.json"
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
    if (
        plan is not None
        and plan.valid_until is not None
        and plan.generated_at <= now() < plan.valid_until
        and plan.revision == input_revision()
    ):
        return plan
    return build_plan(refresh=False)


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


def _budget_used(provider: str, usages: list[ProviderUsage]) -> tuple[float, str] | None:
    u = next((x for x in usages if x.provider == provider), None)
    if u is None or not u.confirmed(now()):
        return None
    w = u.budget_window()
    if w is None:
        return None
    return w.used, w.resets_at.isoformat() if w.resets_at else ""


def _assigned_provider(task_id: str) -> str | None:
    plan = load_plan()
    if not plan:
        return None
    for a in plan.today + plan.this_window:
        if a.task_id == task_id:
            return a.provider
    return None


def start_task(task_id: str, provider: str | None = None) -> Task:
    task = tasks_mod.update(task_id, status="doing")
    provider = provider or _assigned_provider(task.id)
    if provider:
        cfg = config_mod.load()
        snap = _budget_used(provider, collector.collect(cfg, only=[provider]))
        starts = store.read_json(paths.state_dir() / STARTS_FILE, {}) or {}
        starts[task.id] = {
            "provider": provider,
            "used": snap[0] if snap else None,
            "window": snap[1] if snap else None,
            "at": now().isoformat(),
        }
        store.write_json(paths.state_dir() / STARTS_FILE, starts)
    return task


def finish_task(
    task_id: str, status: str = "done", note: str | None = None, provider: str | None = None
) -> Task:
    """Mark a task done/blocked, record it in the ledger and learn its real cost.

    Safe to repeat: the same report for the same attempt changes nothing and is charged once.
    """
    task = tasks_mod.find(tasks_mod.load(), task_id)
    if task is None:
        raise KeyError(f"no task with id {task_id!r}")
    reported = [
        e.status
        for e in store.read_ledger()
        if e.task_id == task.id and e.attempt == task.attempt and e.status in ("done", "blocked")
    ]
    if task.status == status and status in reported:
        return task
    # Reopened by editing tasks.yaml, where nothing counts attempts for us.
    attempt = task.attempt + 1 if task.open and reported else task.attempt
    task = tasks_mod.update(task.id, status=status, notes=note, attempt=attempt)
    starts = store.read_json(paths.state_dir() / STARTS_FILE, {}) or {}
    start = starts.pop(task.id, None)
    store.write_json(paths.state_dir() / STARTS_FILE, starts)
    provider = provider or (start or {}).get("provider") or _assigned_provider(task.id)
    if not provider:
        return task
    cfg = config_mod.load()
    if provider not in cfg.providers:
        return task
    planned = task_cost(task, task.tier, provider, cfg.providers[provider], cfg, calibrated=False)
    actual = None
    if start and start.get("used") is not None:
        snap = _budget_used(provider, collector.collect(cfg, only=[provider]))
        if snap and snap[1] == start.get("window"):
            delta = snap[0] - float(start["used"])
            if delta > 0:
                actual = delta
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
            note=note,
        )
    )
    return task


# ------------------------------------------------------------------ quick asks


def route_ask(
    prompt: str, tier: str = "low", size: str = "S", agent: str | None = None
) -> dict[str, object]:
    """Pick the agent for a one-off prompt with the same planner rules as tasks.

    The ask is planned as an urgent, unsaved task next to the open tasks, so it only takes
    quota the plan can spare. Nothing is written.
    """
    from agent_manager import launcher

    cfg = config_mod.load()
    usages = collector.cached_or_collect(cfg)
    probe = Task(
        title=prompt.strip()[:80] or "quick ask",
        project="quick-ask",
        priority=1,
        size=size,
        tier=tier,
        agents=[agent] if agent else [a for a in launcher.AGENTS if a in cfg.enabled_providers()],
    )
    plan = make_plan(cfg, usages, tasks_mod.load() + [probe])
    a = next((x for x in plan.today + plan.this_window if x.task_id == probe.id), None)
    if a is None:
        d = next((x for x in plan.deferred if x.task_id == probe.id), None)
        return {"ok": False, "reasons": d.reasons if d else ["no agent available"]}
    return {
        "ok": True,
        "agent": a.provider,
        "name": a.provider_name,
        "model": a.model,
        "tier": a.tier,
        "cost": a.cost,
        "reason": a.reason,
        "confirmed": a.confirmed,
        "installed": launcher.find_binary(a.provider) is not None,
    }


def project_folder(project: str) -> str | None:
    return config_mod.load().project(project).repo
