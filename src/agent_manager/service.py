"""High-level operations shared by the CLI, MCP server and dashboard."""

from __future__ import annotations

from pathlib import Path

from agent_manager import collector, paths, render, store
from agent_manager import config as config_mod
from agent_manager import tasks as tasks_mod
from agent_manager.models import ProviderUsage, Quality, Task, now
from agent_manager.planner import Plan, make_plan, task_cost

STARTS_FILE = "task_starts.json"
REPO_PLAN_DIR = ".agent-manager"


def build_plan(refresh: bool = True) -> Plan:
    paths.ensure_home()
    cfg = config_mod.load()
    usages = collector.collect(cfg) if refresh else collector.cached_or_collect(cfg)
    plan = make_plan(cfg, usages, tasks_mod.load())
    write_outputs(plan)
    return plan


def load_plan() -> Plan | None:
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
    paths.plan_md().write_text(render.to_markdown(plan), encoding="utf-8")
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
            target.write_text(render.to_markdown(plan, project=name), encoding="utf-8")
            written.append(target)
        except OSError:
            continue
    return written


# ------------------------------------------------------------------ progress + calibration


def _budget_used(provider: str, usages: list[ProviderUsage]) -> tuple[float, str] | None:
    u = next((x for x in usages if x.provider == provider), None)
    if u is None or u.quality not in (Quality.EXACT, Quality.MANUAL):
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
    """Mark a task done/blocked, record it in the ledger and learn its real cost."""
    task = tasks_mod.update(task_id, status=status, notes=note)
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
