"""Deterministic planner: live quota + deadlines + priorities + caps -> today's plan.

No LLM is involved, so planning costs zero tokens. All amounts are fractions of a provider's
budget window (weekly quota for subscriptions, monthly USD cap for APIs).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from agent_manager import agents, store
from agent_manager.config import Config, ProviderConfig
from agent_manager.models import TIER_ORDER, Freshness, ProviderUsage, Quality, Task, Window, now

UNKNOWN_DAILY_TASKS = 5  # per agent per day when usage is unknown
UNKNOWN_SCORE = 0.02
EXHAUSTED = 0.995  # vendors round, so 99.5% counts as nothing left
EPSILON = 1e-9  # so 0.1 + 0.2 still fits in 0.3
DUE_SOON = timedelta(days=3)
LONG_RUNNING = timedelta(hours=24)  # in progress this long: more likely forgotten than still going
MAX_MOVE_TRIES = 60  # each try is a full plan; keeps planning fast with long task lists

Moves = dict[str, tuple[str, str]]  # task id -> (agent to use, title of the task it makes room for)


# ------------------------------------------------------------------ output models


class Alert(BaseModel):
    level: Literal["critical", "warning", "info"]
    kind: str
    message: str
    task_id: str | None = None  # set when it is about one task


class Assignment(BaseModel):
    task_id: str
    title: str
    project: str
    priority: int
    deadline: str | None = None
    size: str
    tier: str
    provider: str
    provider_name: str
    model: str | None = None
    launch: str | None = None
    can_open: bool = False  # Agent Manager can start this agent
    cost: float | None = None  # fraction of the provider window; None when usage unknown
    cost_samples: int = 0  # measurements so far; below store.MIN_SAMPLES cost is a default
    when: Literal["today", "this-window"]
    urgent: bool = False
    uses_reserve: bool = False
    confirmed: bool = False  # backed by a current reading; otherwise ask before starting
    ready: bool = True  # False: the agent's short window is used up until `retry_at`
    retry_at: datetime | None = None
    in_progress: bool = False
    started_at: datetime | None = None
    session: str | None = None  # the session working on it, if it told us
    reason: str


class HeldTask(BaseModel):
    task_id: str
    title: str


class NextTask(BaseModel):
    """What to do now, or why there is nothing to do now."""

    status: Literal["confirmed", "unconfirmed", "waiting", "later", "no_task"]
    task: Assignment | None = None  # only set when it can be started now
    message: str | None = None
    retry_at: datetime | None = None
    held: list[HeldTask] = Field(default_factory=list)  # in progress in another session


class Deferred(BaseModel):
    task_id: str
    title: str
    project: str
    priority: int
    deadline: str | None = None
    reasons: list[str]
    at_risk: bool = False


class WindowView(BaseModel):
    name: str
    label: str
    used: float
    resets_at: datetime | None = None


class ProviderSummary(BaseModel):
    provider: str
    name: str
    kind: str
    quality: str
    freshness: str = Freshness.UNKNOWN.value
    source: str
    used: float | None = None
    last_used: float | None = None  # measured before an unverified reset
    remaining: float | None = None
    plannable: float | None = None
    allocated: float = 0.0
    resets_at: datetime | None = None
    days_left: float | None = None
    short_used: float | None = None
    short_name: str = "5-hour"
    short_resets_at: datetime | None = None
    pace: float | None = None  # used / elapsed; >1 = burning faster than even
    label: str | None = None
    notes: list[str] = Field(default_factory=list)
    windows: list[WindowView] = Field(default_factory=list)
    fetched_at: datetime | None = None
    can_ask: bool = False  # Agent Manager can put a question to it


class Plan(BaseModel):
    generated_at: datetime = Field(default_factory=now)
    valid_until: datetime | None = None
    revision: str | None = None  # fingerprint of the inputs, see service.input_revision
    providers: list[ProviderSummary] = Field(default_factory=list)
    today: list[Assignment] = Field(default_factory=list)
    this_window: list[Assignment] = Field(default_factory=list)
    deferred: list[Deferred] = Field(default_factory=list)
    paused: list[str] = Field(default_factory=list)
    blocked: list[str] = Field(default_factory=list)
    alerts: list[Alert] = Field(default_factory=list)

    def next_for(
        self, provider: str | None = None, project: str | None = None
    ) -> Assignment | None:
        """The next task that can start now, if any."""
        return self.next_step(provider, project).task

    def next_step(
        self,
        provider: str | None = None,
        project: str | None = None,
        pull_forward: bool = False,
        session: str | None = None,
    ) -> NextTask:
        """What can start now. Work planned for later needs an explicit `pull_forward`.

        Later tasks were checked against the same caps and budgets as today's; only the daily pace
        holds them back. With `session`, tasks that another session is working on are not offered
        but listed in `held`: that session may have ended without reporting.
        """
        step = self._next_step(provider, project, pull_forward, session)
        step.held = [
            HeldTask(task_id=a.task_id, title=a.title)
            for a in self.today + self.this_window
            if (not provider or a.provider == provider)
            and (not project or a.project == project)
            and session
            and a.session
            and a.session != session
        ]
        return step

    def _next_step(
        self, provider: str | None, project: str | None, pull_forward: bool, session: str | None
    ) -> NextTask:
        def mine(items: list[Assignment]) -> list[Assignment]:
            return [
                a
                for a in items
                if (not provider or a.provider == provider)
                and (not project or a.project == project)
                and not (session and a.session and a.session != session)
            ]

        today, later = mine(self.today), mine(self.this_window)
        queue = today + later if pull_forward else today
        ready = [a for a in queue if a.ready]
        task = next((a for a in ready if a.confirmed), None) or next(iter(ready), None)
        if task is not None:
            return NextTask(status="confirmed" if task.confirmed else "unconfirmed", task=task)
        if queue:
            times = [a.retry_at for a in queue if a.retry_at is not None]
            retry = min(times, default=None)
            when = f"until {_clock(retry)}" if retry else "until its limit resets"
            return NextTask(
                status="waiting",
                message=f"'{queue[0].title}' is next, but {queue[0].provider_name} has no quota left "
                f"{when}.",
                retry_at=retry,
            )
        who = provider or "any agent"
        if later:
            return NextTask(
                status="later",
                message=f"Nothing more is planned for {who} today. '{later[0].title}' is next; "
                "starting it now would run ahead of the daily pace.",
            )
        return NextTask(status="no_task", message=f"No task is assigned to {who} right now.")


# ------------------------------------------------------------------ budget pools

TIER_WORDS = {"low": "light", "mid": "standard", "high": "the hardest"}


@dataclass
class Pool:
    provider: str
    cfg: ProviderConfig
    usage: ProviderUsage
    window: Window | None
    plannable: float | None  # None = unknown usage
    emergency: float  # the reserve, which urgent work may use on top of `plannable`
    days_left: float
    daily: float | None
    allocated: float = 0.0
    today: float = 0.0
    today_count: int = 0

    @property
    def known(self) -> bool:
        return self.plannable is not None

    def free(self) -> float:
        return (self.plannable or 0.0) - self.allocated

    def window_start(self) -> datetime | None:
        return self.window.started_at() if self.window else None


def _hard_ceiling(cfg: ProviderConfig, config: Config) -> float:
    """The most of a provider's window we may ever plan, for any priority. Includes the reserve."""
    return max(0.0, (cfg.share_pct - config.week.excluded_pct) / 100)


def _make_pool(
    name: str,
    cfg: ProviderConfig,
    usage: ProviderUsage,
    window: Window | None,
    config: Config,
    at: datetime,
) -> Pool:
    week = config.week
    if window is None or usage.quality == Quality.UNKNOWN:
        return Pool(name, cfg, usage, None, None, 0.0, 7.0, None)
    left = window.time_left(at)
    days_left = max(left.total_seconds() / 86400 if left is not None else 7.0, 1 / 24)
    room = max(0.0, _hard_ceiling(cfg, config) - window.used)
    plannable = max(0.0, room - week.reserve_pct / 100)
    emergency = room - plannable
    daily = plannable / max(1, math.ceil(days_left)) if week.pacing else None
    return Pool(name, cfg, usage, window, plannable, emergency, days_left, daily)


@dataclass
class Route:
    """One provider at one tier: every limit the model draws from. Work has to fit them all."""

    pools: list[Pool]  # the provider-wide limit first; pools are shared between routes
    short: Window | None
    certain: bool
    hot_pct: float

    @property
    def tightest(self) -> Pool:
        return min(self.pools, key=lambda p: p.free() + p.emergency)

    @property
    def hot(self) -> bool:
        return self.short is not None and self.short.used * 100 >= self.hot_pct

    @property
    def exhausted(self) -> bool:
        return self.short is not None and self.short.used >= EXHAUSTED

    @property
    def retry_at(self) -> datetime | None:
        return self.short.resets_at if self.short and self.exhausted else None

    def fits(self, cost: float, with_reserve: bool = False) -> bool:
        return all(
            p.allocated + cost
            <= (p.plannable or 0.0) + (p.emergency if with_reserve else 0.0) + EPSILON
            for p in self.pools
        )

    def in_pace(self, cost: float) -> bool:
        return all(p.daily is None or p.today + cost <= p.daily for p in self.pools)


class _Pools:
    def __init__(self, config: Config, usages: dict[str, ProviderUsage], at: datetime) -> None:
        self.config = config
        self.usages = usages
        self.at = at
        self._pools: dict[tuple[str, str], Pool] = {}

    def route(self, provider: str, tier: str) -> Route:
        cfg = self.config.providers[provider]
        usage = self.usages.get(provider) or ProviderUsage(provider=provider, kind=cfg.kind)
        limits = usage.limits_for(cfg.models.get(tier))
        pools = []
        for window in limits.long or [None]:
            key = (provider, window.name if window else "unknown")
            if key not in self._pools:
                self._pools[key] = _make_pool(provider, cfg, usage, window, self.config, self.at)
            pools.append(self._pools[key])
        return Route(pools, limits.short, limits.certain, self.config.week.short_window_hot_pct)


# ------------------------------------------------------------------ helpers


def task_cost(
    task: Task,
    tier: str,
    provider: str,
    cfg: ProviderConfig,
    config: Config,
    calibrated: bool = True,
) -> float:
    mult = config.costs.tier_multiplier.get(tier, 1.0)
    calib = store.calibration(provider, task.size)[0] if calibrated else 1.0
    if cfg.kind == "local":
        return 0.0  # runs here: nothing to use up
    if cfg.kind == "api":
        usd = config.costs.api_usd.get(task.size, 2.0) * mult
        budget = cfg.monthly_budget_usd or 0
        return (usd / budget) * calib if budget > 0 else 1.0
    return config.costs.subscription.get(task.size, 0.06) * mult * calib


def effective_priority(task: Task, config: Config) -> int:
    return max(0, task.priority - config.project(task.project).priority_boost)


def urgency_class(task: Task, at: datetime) -> int:
    """0 = overdue, 1 = due within 3 days, 2 = later or no deadline."""
    dl = task.deadline_dt()
    if dl is None:
        return 2
    if dl < at:
        return 0
    if dl - at <= DUE_SOON:
        return 1
    return 2


def _fmt_deadline(task: Task) -> str | None:
    dl = task.deadline_dt()
    if dl is None:
        return None
    if not isinstance(task.deadline, datetime):
        return dl.strftime("%a %d %b") + " (end of day)"
    return dl.astimezone().strftime("%a %d %b %H:%M")


def _clock(at: datetime) -> str:
    return at.astimezone().strftime("%a %H:%M")


def _sort_key(task: Task, config: Config, at: datetime) -> tuple:
    dl = task.deadline_dt()
    cls = urgency_class(task, at)
    if effective_priority(task, config) == 0:
        cls = min(cls, 1)  # P0 is treated like "due soon" even without a deadline
    return (
        cls,
        effective_priority(task, config),
        dl.timestamp() if dl else math.inf,
        0 if task.status == "doing" else 1,
        {"S": 0, "M": 1, "L": 2, "XL": 3}[task.size],
        task.created_at.timestamp(),
    )


def _candidates(task: Task, config: Config, moves: Moves | None = None) -> list[str]:
    enabled = list(config.enabled_providers())
    if moves and task.id in moves:
        return [moves[task.id][0]]
    if task.status == "doing" and task.agent in enabled:
        return [task.agent]  # work in progress stays where it is
    if task.agents:
        return [a for a in task.agents if a in enabled]
    preferred = [a for a in config.project(task.project).preferred_agents if a in enabled]
    return preferred + [a for a in enabled if a not in preferred]


# ------------------------------------------------------------------ main


def make_plan(
    config: Config, usages: list[ProviderUsage], tasks: list[Task], at: datetime | None = None
) -> Plan:
    """Plan in priority order, then see if moving one flexible task lets a deferred one in.

    A move is only made when no task that already had a place ends up worse off.
    """
    at = at or now()
    plan = _plan_in_order(config, usages, tasks, at, {})
    by_id = {t.id: t for t in tasks}
    moves: Moves = {}
    tries = 0
    stuck: set[str] = set()
    while waiting := next((d for d in plan.deferred if d.task_id not in stuck), None):
        stuck.add(waiting.task_id)  # look at each deferred task once
        wanted = _candidates(by_id[waiting.task_id], config)
        options = [
            (a.task_id, agent)
            for a in reversed(plan.today + plan.this_window)  # least important first
            if a.provider in wanted and a.task_id not in moves and not a.in_progress
            for agent in _candidates(by_id[a.task_id], config)
            if agent != a.provider
        ]
        for task_id, agent in options:
            if tries >= MAX_MOVE_TRIES:
                return plan
            tries += 1
            trial_moves = {**moves, task_id: (agent, waiting.title)}
            trial = _plan_in_order(config, usages, tasks, at, trial_moves)
            placed = {a.task_id for a in trial.today + trial.this_window}
            if waiting.task_id in placed and not any(c.worse for c in changes(plan, trial)):
                plan, moves = trial, trial_moves
                break
    return plan


@dataclass(frozen=True)
class Change:
    task_id: str
    title: str
    effect: str
    worse: bool  # the task loses its place, not just its agent


def changes(before: Plan, after: Plan) -> list[Change]:
    """What happens to the tasks placed in `before` when `after` replaces it."""
    then = {a.task_id: a for a in after.today + after.this_window}
    out = []
    for old in before.today + before.this_window:
        new = then.get(old.task_id)
        if new is None:
            worse, effect = True, "no longer fits before the reset"
        elif old.when == "today" and new.when != "today":
            worse, effect = True, "moves from today to later"
        elif new.uses_reserve and not old.uses_reserve:
            worse, effect = True, f"has to use the {new.provider_name} reserve"
        elif old.ready and not new.ready:
            worse, effect = True, f"has to wait until {new.provider_name}'s limit resets"
        elif old.confirmed and not new.confirmed:
            worse, effect = True, f"moves to {new.provider_name}, whose quota isn't confirmed"
        elif new.provider != old.provider:
            worse, effect = False, f"moves from {old.provider_name} to {new.provider_name}"
        else:
            continue
        out.append(Change(old.task_id, old.title, effect, worse))
    return out


def _plan_in_order(
    config: Config, usages: list[ProviderUsage], tasks: list[Task], at: datetime, moves: Moves
) -> Plan:
    plan = Plan(generated_at=at)
    by_name = {u.provider: u.as_of(at) for u in usages}
    pools = _Pools(config, by_name, at)
    planned_project_spend: dict[tuple[str, str], float] = {}

    open_tasks: list[Task] = []
    for t in tasks:
        if t.status == "blocked":
            plan.blocked.append(f"{t.id} {t.title}")
        elif t.open:
            if config.project(t.project).paused:
                plan.paused.append(f"{t.id} {t.title} ({t.project})")
            else:
                open_tasks.append(t)
    open_tasks.sort(key=lambda t: _sort_key(t, config, at))

    for task in open_tasks:
        eff = effective_priority(task, config)
        urgent = (urgency_class(task, at) <= 1 and eff <= 1) or eff == 0
        reasons: list[str] = []
        best: tuple[float, Route, float, bool] | None = None
        candidates = _candidates(task, config, moves)
        if not candidates:
            reasons.append("none of the task's agents are enabled")
        preferred = config.project(task.project).preferred_agents
        for prov in candidates:
            cfg = config.providers[prov]
            route = pools.route(prov, task.tier)
            pool = route.tightest
            if _hard_ceiling(cfg, config) <= 0:
                reasons.append(f"{prov}: its share of planned work is 0%")
                continue
            if pool.usage.details.get("not_here"):
                reasons.append(f"{prov}: not found on this computer")
                continue
            if (
                agents.is_custom(prov)
                and cfg.models
                and not cfg.models.get(task.tier)
                and task.status != "doing"
            ):
                reasons.append(f"{prov}: has no model for {TIER_WORDS[task.tier]} work")
                continue
            cost = task_cost(task, task.tier, prov, cfg, config)
            cap = config.project(task.project).cap_pct
            if cap is not None:
                # Needs no usage reading: our own ledger and this plan are enough.
                key = (task.project, prov)
                since = pool.window_start() or at - timedelta(days=7)
                spent = store.project_spend(task.project, prov, since)
                spent += planned_project_spend.get(key, 0.0)
                if cap <= 0 or spent + cost > cap / 100 + EPSILON:
                    reasons.append(
                        f"{prov}: project cap {cap:.0f}% reached ({spent * 100:.0f}% used/planned)"
                    )
                    continue
            if not pool.known:
                score = UNKNOWN_SCORE * (1.5 if prov in preferred else 1.0)
                score *= 0.001 if route.exhausted else 1.0
                if best is None or score > best[0]:
                    best = (score, route, cost, False)
                continue
            uses_reserve = False
            if not route.fits(cost):
                if urgent and route.fits(cost, with_reserve=True):
                    uses_reserve = True
                else:
                    reasons.append(
                        f"{prov}: needs {cost * 100:.0f}%, only {max(0.0, pool.free()) * 100:.0f}%"
                        f" plannable before {_which(pool, route)}reset"
                    )
                    continue
            free_after = pool.plannable - pool.allocated - cost
            score = max(free_after, 0.001) / max(pool.days_left, 0.25)
            if prov in preferred:
                score *= 1.5
            if route.exhausted:
                score *= 0.001  # any agent that can start now is better
            elif route.hot:
                score *= 0.5
            if uses_reserve:
                score *= 0.1
            if best is None or score > best[0]:
                best = (score, route, cost, uses_reserve)

        if best is None:
            deadline = task.deadline_dt()
            resets = [
                w.resets_at
                for p in candidates
                if (w := pools.route(p, task.tier).tightest.window) is not None
                and w.resets_at is not None
            ]
            too_late = bool(deadline and resets and min(resets) >= deadline)
            at_risk = urgency_class(task, at) <= 1 or too_late
            plan.deferred.append(
                Deferred(
                    task_id=task.id,
                    title=task.title,
                    project=task.project,
                    priority=effective_priority(task, config),
                    deadline=_fmt_deadline(task),
                    reasons=reasons,
                    at_risk=at_risk,
                )
            )
            if at_risk:
                hint = ""
                if resets:
                    late = ", after the deadline" if too_late else ""
                    hint = f". The next reset is {_clock(min(resets))}{late}"
                plan.alerts.append(
                    Alert(
                        level="critical",
                        kind="deadline-at-risk",
                        task_id=task.id,
                        message=f"'{task.title}' {_due(task, at)} but no agent can take it: "
                        f"{'; '.join(reasons) or 'no agent available'}{hint}",
                    )
                )
            continue

        _, route, cost, uses_reserve = best
        pool = route.tightest
        cfg = config.providers[pool.provider]
        model = cfg.models.get(task.tier)
        key = (task.project, pool.provider)
        planned_project_spend[key] = planned_project_spend.get(key, 0.0) + cost
        paced = route.in_pace(cost)
        if pool.known:
            for p in route.pools:
                p.allocated += cost

        # Daily pacing: urgent / in-progress work is always today.
        if urgent or task.status == "doing":
            when = "today"
        elif pool.known:
            when = "today" if paced else "this-window"
        else:
            when = "today" if pool.today_count < UNKNOWN_DAILY_TASKS else "this-window"
        if when == "today":
            for p in route.pools:
                p.today += cost
                p.today_count += 1

        reason_bits = []
        if urgency_class(task, at) == 0:
            reason_bits.append("overdue")
        elif urgency_class(task, at) == 1:
            reason_bits.append("due soon")
        reason_bits.append(f"P{effective_priority(task, config)}")
        if pool.known:
            reason_bits.append(
                f"{pool.provider} has {max(0.0, pool.free()) * 100:.0f}% plannable left"
            )
        else:
            reason_bits.append(f"{pool.provider} usage unknown: ordered by priority only")
        if route.exhausted:
            until = f"until {_clock(route.retry_at)}" if route.retry_at else "for now"
            reason_bits.append(f"{_short(route.short)} window is used up {until}")
        elif route.hot:
            reason_bits.append(f"{_short(route.short)} window is hot: start after it cools")
        confirmed = pool.usage.confirmed(at)
        if not confirmed and pool.known:
            reason_bits.append(f"quota not confirmed: {_doubt(pool.usage, at)}")

        if not route.certain and pool.known:
            reason_bits.append(f"can't tell which limit covers '{model}', so using the fullest one")

        if task.id in moves:
            reason_bits.append(f"placed here to make room for '{moves[task.id][1]}'")

        a = Assignment(
            task_id=task.id,
            title=task.title,
            project=task.project,
            priority=effective_priority(task, config),
            deadline=_fmt_deadline(task),
            size=task.size,
            tier=task.tier,
            provider=pool.provider,
            provider_name=cfg.display_name or pool.provider,
            model=model,
            launch=agents.launch_hint(cfg, model),
            can_open=agents.can(pool.provider, cfg, "open"),
            cost=cost if pool.known else None,
            cost_samples=store.calibration(pool.provider, task.size)[1],
            when=when,
            urgent=urgent,
            uses_reserve=uses_reserve,
            confirmed=confirmed,
            ready=not route.exhausted,
            retry_at=route.retry_at,
            in_progress=task.status == "doing",
            started_at=task.started_at,
            session=task.session,
            reason=", ".join(reason_bits),
        )
        (plan.today if when == "today" else plan.this_window).append(a)
        if uses_reserve:
            plan.alerts.append(
                Alert(
                    level="warning",
                    kind="reserve-used",
                    message=f"'{task.title}' uses the {pool.provider} reserve to meet its deadline",
                )
            )

    _deadline_alerts(plan, config, tasks, at)
    _long_running_alerts(plan, at)
    _summaries(plan, pools, config, at)
    _window_alerts(plan, pools, config, at)
    _sort_alerts(plan)
    return plan


def _short(window: Window | None) -> str:
    return "daily" if window and window.name == "daily" else "5-hour"


def _which(pool: Pool, route: Route) -> str:
    """Name the limit in the way when it isn't the provider-wide one."""
    if pool is route.pools[0] or not pool.window:
        return ""
    return f"the {pool.window.label or pool.window.name} "


def _due(task: Task, at: datetime) -> str:
    verb = "was due" if urgency_class(task, at) == 0 else "is due"
    return f"{verb} {_fmt_deadline(task)}"


def _deadline_alerts(plan: Plan, config: Config, tasks: list[Task], at: datetime) -> None:
    """Deadlines in trouble although the task has budget, or because nobody is working on it.

    Tasks no agent can take get their alert while planning.
    """
    placed = {a.task_id: a for a in plan.today + plan.this_window}
    for task in tasks:
        deadline = task.deadline_dt()
        if deadline is None or task.status == "done":
            continue
        urgency = urgency_class(task, at)
        level, problem = None, ""
        a = placed.get(task.id)
        if a is not None:
            if a.retry_at is not None and a.retry_at >= deadline and urgency > 0:
                level = "critical"
                problem = f"but {a.provider_name} has no quota left until {_clock(a.retry_at)}"
            elif a.when == "this-window" and urgency <= 1:
                level = "critical" if urgency == 0 else "warning"
                problem = "but is planned for later. Raise its priority or start it now"
            elif urgency == 0:
                level, problem = "warning", "and is planned for today"
        elif urgency <= 1 and task.status == "blocked":
            level, problem = "critical" if urgency == 0 else "warning", "and is blocked"
        elif urgency <= 1 and config.project(task.project).paused:
            level = "critical" if urgency == 0 else "warning"
            problem = f"but project '{task.project}' is paused"
        if level is not None:
            plan.alerts.append(
                Alert(
                    level=level,
                    kind="overdue" if urgency == 0 else "deadline-at-risk",
                    task_id=task.id,
                    message=f"'{task.title}' {_due(task, at)} {problem}.",
                )
            )


def _long_running_alerts(plan: Plan, at: datetime) -> None:
    for a in plan.today + plan.this_window:
        if a.in_progress and a.started_at is not None and at - a.started_at >= LONG_RUNNING:
            plan.alerts.append(
                Alert(
                    level="info",
                    kind="long-running",
                    task_id=a.task_id,
                    message=f"'{a.title}' has been in progress for {fmt_age(at - a.started_at)}. If the "
                    f"session has ended, open it again or run `agm release {a.task_id}`.",
                )
            )


def fmt_age(age: timedelta) -> str:
    minutes = max(0, int(age.total_seconds() // 60))
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60}h" if minutes < 48 * 60 else f"{minutes // 1440} days"


def _doubt(usage: ProviderUsage, at: datetime) -> str:
    """Why a known reading can't be relied on, in the user's words."""
    age = fmt_age(at - usage.fetched_at)
    fresh = usage.freshness(at)
    if fresh == Freshness.RESET_UNVERIFIED:
        return f"window reset since the last reading {age} ago"
    if fresh == Freshness.STALE:
        return f"last reading was {age} ago"
    return "estimated from local logs"


def _summaries(plan: Plan, pools: _Pools, config: Config, at: datetime) -> None:
    seen: set[str] = set()
    for name in config.enabled_providers():
        cfg = config.providers[name]
        usage = pools.usages.get(name) or ProviderUsage(provider=name, kind=cfg.kind)
        route = pools.route(name, "mid")
        main = route.pools[0]
        w = main.window
        short = route.short
        pace = None
        if w is not None:
            el = w.elapsed_fraction(at)
            if el and el > 0.05:
                pace = w.used / el
        if usage.quality == Quality.MANUAL:
            notes = ["entered manually: `agm doctor` shows how to get live data"]
        elif usage.quality in (Quality.UNKNOWN, Quality.ESTIMATED):
            notes = list(usage.errors[:2])
        else:
            notes = []
        fresh = usage.freshness(at)
        if fresh in (Freshness.STALE, Freshness.RESET_UNVERIFIED):
            notes.append(_doubt(usage, at))
            notes += [e for e in usage.errors[:1] if e not in notes]
        if usage.details.get("note"):
            notes.append(str(usage.details["note"]))
        plan.providers.append(
            ProviderSummary(
                provider=name,
                name=cfg.display_name or name,
                kind=cfg.kind,
                can_ask=agents.can(name, cfg, "ask"),
                quality=usage.quality.value,
                freshness=fresh.value,
                source=usage.source,
                used=w.used if w else None,
                last_used=w.last_used if w else None,
                remaining=w.remaining if w else None,
                plannable=main.plannable,
                allocated=main.allocated,
                resets_at=w.resets_at if w else None,
                days_left=main.days_left if w else None,
                short_used=short.used if short else None,
                short_name=_short(short),
                short_resets_at=short.resets_at if short else None,
                pace=pace,
                label=w.label if w else None,
                notes=notes,
                windows=[
                    WindowView(
                        name=x.name,
                        label=x.label or x.name.split(":", 1)[-1],
                        used=x.used,
                        resets_at=x.resets_at,
                    )
                    for x in usage.windows
                ],
                fetched_at=usage.fetched_at if usage.quality != Quality.UNKNOWN else None,
            )
        )
        seen.add(name)


def _window_alerts(plan: Plan, pools: _Pools, config: Config, at: datetime) -> None:
    week = config.week
    for s in plan.providers:
        if pools.usages.get(s.provider) and pools.usages[s.provider].details.get("not_here"):
            plan.alerts.append(
                Alert(
                    level="info",
                    kind="agent-missing",
                    message=f"{s.name} wasn't found on this computer, so it gets no tasks. Install it, "
                    f"or set `enabled: false` for {s.provider} in config.yaml.",
                )
            )
            continue
        if s.quality == Quality.UNKNOWN.value:
            plan.alerts.append(
                Alert(
                    level="info",
                    kind="usage-unknown",
                    message=f"{s.name}: usage unknown, planning by priority only. "
                    f"Run `agm doctor` or `agm usage set {s.provider} ...`",
                )
            )
            continue
        if s.freshness in (Freshness.STALE.value, Freshness.RESET_UNVERIFIED.value):
            plan.alerts.append(
                Alert(
                    level="warning",
                    kind="usage-unconfirmed",
                    message=f"{s.name}: {_doubt(pools.usages[s.provider], at)}. "
                    "Its tasks are suggestions until a new reading succeeds.",
                )
            )
        if s.short_used is not None and s.short_used * 100 >= week.short_window_hot_pct:
            when = s.short_resets_at.astimezone().strftime("%H:%M") if s.short_resets_at else "soon"
            plan.alerts.append(
                Alert(
                    level="warning",
                    kind="short-window-hot",
                    message=f"{s.name}: {s.short_name} window at {s.short_used * 100:.0f}% (resets {when}). "
                    "Use another agent for new work until then.",
                )
            )
        if s.pace is not None and s.pace > 1.25 and (s.used or 0) > 0.3:
            plan.alerts.append(
                Alert(
                    level="warning",
                    kind="burning-fast",
                    message=f"{s.name}: {s.used * 100:.0f}% used, {s.pace:.1f}x faster than an even pace.",
                )
            )
        current = s.freshness == Freshness.CURRENT.value
        if current and s.plannable is not None and s.resets_at is not None:
            hours_left = (s.resets_at - at).total_seconds() / 3600
            leftover = s.plannable - s.allocated
            if hours_left <= week.use_it_or_lose_it_hours and leftover >= 0.15:
                plan.alerts.append(
                    Alert(
                        level="info",
                        kind="use-it-or-lose-it",
                        message=f"{s.name}: {leftover * 100:.0f}% will reset unused in "
                        f"{hours_left:.0f}h. Pull backlog work forward or raise task tiers.",
                    )
                )
    overflow = [d for d in plan.deferred if not d.at_risk]
    if overflow:
        plan.alerts.append(
            Alert(
                level="info",
                kind="overbooked",
                message=f"{len(overflow)} task(s) don't fit before the next resets; they stay queued.",
            )
        )


def _sort_alerts(plan: Plan) -> None:
    order = {"critical": 0, "warning": 1, "info": 2}
    plan.alerts.sort(key=lambda a: order[a.level])


def tier_rank(tier: str) -> int:
    return TIER_ORDER.get(tier, 1)
