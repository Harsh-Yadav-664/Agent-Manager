"""Core data models shared by providers, planner and outputs."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

UTC = timezone.utc


def now() -> datetime:
    return datetime.now(UTC)


class Quality(str, Enum):
    EXACT = "exact"
    ESTIMATED = "estimated"
    MANUAL = "manual"
    UNKNOWN = "unknown"


class Freshness(str, Enum):
    """How far a stored reading can be trusted now. Separate from `Quality`, which says how it
    was measured and never changes afterwards."""

    CURRENT = "current"
    STALE = "stale"  # too old, or the last attempt to re-read it failed
    RESET_UNVERIFIED = "reset-unverified"  # the window rolled over and nobody has looked since
    UNKNOWN = "unknown"


LIVE_FOR = timedelta(minutes=30)  # an automatic reading counts as live this long
MANUAL_FOR = timedelta(hours=24)  # a reading typed in by the user
CLOCK_SKEW = timedelta(minutes=5)  # tolerated "measured in the future"


class Window(BaseModel):
    """One quota window, normalised to 'fraction used' (0.0 - 1.0)."""

    name: str  # "5h", "daily", "weekly", "monthly", or "model:<label>"
    used: float = Field(ge=0.0)
    resets_at: datetime | None = None
    length_seconds: int | None = None
    label: str | None = None
    # The reset time passed after the measurement: `used` is an assumed 0, not a reading.
    reset_inferred: bool = False
    last_used: float | None = None  # what was measured before that reset, for display

    @field_validator("used")
    @classmethod
    def _clamp(cls, v: float) -> float:
        return min(max(v, 0.0), 1.5)

    @property
    def remaining(self) -> float:
        return max(0.0, 1.0 - self.used)

    def time_left(self, at: datetime | None = None) -> timedelta | None:
        if self.resets_at is None:
            return None
        return max(timedelta(0), self.resets_at - (at or now()))

    def elapsed_fraction(self, at: datetime | None = None) -> float | None:
        left = self.time_left(at)
        if left is None or not self.length_seconds:
            return None
        return min(1.0, max(0.0, 1 - left.total_seconds() / self.length_seconds))

    def started_at(self) -> datetime | None:
        if self.resets_at is None or not self.length_seconds:
            return None
        return self.resets_at - timedelta(seconds=self.length_seconds)

    def rolled(self, at: datetime) -> Window:
        """This window as of `at`: unchanged, or restarted (and flagged) once its reset passed."""
        if self.resets_at is None or self.resets_at > at:
            return self
        resets = None
        if self.length_seconds:
            steps = int((at - self.resets_at).total_seconds() // self.length_seconds) + 1
            resets = self.resets_at + timedelta(seconds=steps * self.length_seconds)
        return self.model_copy(
            update={
                "used": 0.0,
                "resets_at": resets,
                "reset_inferred": True,
                "last_used": self.last_used if self.reset_inferred else self.used,
            }
        )


ProviderKind = Literal["subscription", "api", "local"]  # local: no limit


_NOT_A_FAMILY = {"weekly", "hour", "five", "limit", "model", "models", "and", "the"}


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z]{3,}", text.lower())) - _NOT_A_FAMILY


@dataclass(frozen=True)
class Limits:
    """The windows one model draws from."""

    long: list[Window]  # what plans are made against; the provider-wide one first
    short: Window | None  # the fullest 5-hour or daily window that applies
    certain: bool = True  # False: couldn't tell which one applies, so the fullest was assumed


class ProviderUsage(BaseModel):
    provider: str
    kind: ProviderKind = "subscription"
    quality: Quality = Quality.UNKNOWN
    source: str = "none"
    fetched_at: datetime = Field(default_factory=now)  # when the numbers were measured
    checked_at: datetime | None = None  # when we last tried to read them, successfully or not
    windows: list[Window] = Field(default_factory=list)
    plan_name: str | None = None
    spent_usd: float | None = None
    budget_usd: float | None = None
    errors: list[str] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)

    def window(self, name: str) -> Window | None:
        return next((w for w in self.windows if w.name == name), None)

    def _most_used(self, prefix: str) -> Window | None:
        ws = [w for w in self.windows if w.name.startswith(prefix)]
        return max(ws, key=lambda w: w.used) if ws else None

    def budget_window(self) -> Window | None:
        """The window the weekly plan is made against."""
        for name in ("weekly", "monthly"):
            w = self.window(name)
            if w:
                return w
        # Conservative: the most-used group/model bounds what we can plan.
        for prefix in ("weekly:", "model:"):
            w = self._most_used(prefix)
            if w:
                return w
        return self.window("daily") or self.window("5h") or self._most_used("5h:")

    def short_window(self) -> Window | None:
        return self.window("5h") or self.window("daily") or self._most_used("5h:")

    def _exact_model(self, model: str | None) -> Window | None:
        def norm(text: str) -> str:  # "gemini-4-hydrogen-high" ~ "Gemini 4 Hydrogen (High)"
            return re.sub(r"[^a-z0-9]", "", text.lower())

        m = norm(model or "")
        for w in self.windows:
            if m and w.name.startswith("model:") and w.label:
                label = norm(w.label)
                if m in label or label in m:
                    return w
        return None

    def limits_for(self, model: str | None) -> Limits:
        """Every limit that applies to `model`: shared ones, and those of its own model group."""
        family = _words(model or "")

        def pick(shared: list[str], prefix: str) -> tuple[list[Window], bool]:
            out = [w for n in shared if (w := self.window(n)) is not None]
            scoped = [w for w in self.windows if w.name.startswith(prefix)]
            out += [w for w in scoped if family & _words(w.name.removeprefix(prefix))]
            if out or not scoped:
                return out, True
            return [max(scoped, key=lambda w: w.used)], False

        long, long_ok = pick(["weekly", "monthly"], "weekly:")
        short, short_ok = pick(["5h", "daily"], "5h:")
        if not long:
            # Per-model entries are short windows; they only bound the plan when nothing longer does.
            exact = self._exact_model(model)
            fallback = exact or self.budget_window()
            long = [fallback] if fallback else []
            long_ok = exact is not None or not any(
                w.name.startswith("model:") for w in self.windows
            )
        return Limits(
            long, max(short, key=lambda w: w.used) if short else None, long_ok and short_ok
        )

    @property
    def known(self) -> bool:
        return self.quality != Quality.UNKNOWN and self.budget_window() is not None

    def as_of(self, at: datetime) -> ProviderUsage:
        """This reading with every window whose reset has passed rolled over and flagged."""
        windows = [w.rolled(at) for w in self.windows]
        return self if windows == self.windows else self.model_copy(update={"windows": windows})

    def freshness(self, at: datetime) -> Freshness:
        if not self.known:
            return Freshness.UNKNOWN
        if any(w.reset_inferred for w in self.as_of(at).windows):
            return Freshness.RESET_UNVERIFIED
        age = at - self.fetched_at
        limit = MANUAL_FOR if self.quality == Quality.MANUAL else LIVE_FOR
        if self.details.get("live_read_failed") or age > limit or age < -CLOCK_SKEW:
            return Freshness.STALE
        return Freshness.CURRENT

    def confirmed(self, at: datetime) -> bool:
        """A real measurement that still holds, so work may be started on the strength of it."""
        return (
            self.quality in (Quality.EXACT, Quality.MANUAL)
            and self.freshness(at) == Freshness.CURRENT
        )


Priority = Literal[0, 1, 2, 3]
Size = Literal["S", "M", "L", "XL"]
Tier = Literal["low", "mid", "high"]
TaskStatus = Literal["todo", "doing", "blocked", "done"]

TIER_ORDER: dict[str, int] = {"low": 0, "mid": 1, "high": 2}


def new_task_id() -> str:
    return "t-" + secrets.token_hex(3)


class Task(BaseModel):
    id: str = Field(default_factory=new_task_id)
    title: str
    project: str = "general"
    priority: Priority = 2
    deadline: date | datetime | None = None
    size: Size = "M"
    tier: Tier = "mid"
    agents: list[str] = Field(default_factory=list)  # allowed providers; empty = any
    status: TaskStatus = "todo"
    notes: str | None = None
    agent: str | None = None  # who is working on it; only while `doing`
    session: str | None = None  # which session of that agent, when it told us (MCP does)
    started_at: datetime | None = None  # when this run of work began; only while `doing`
    created_at: datetime = Field(default_factory=now)
    done_at: datetime | None = None
    attempt: int = Field(default=1, ge=1)  # goes up each time finished or blocked work is reopened

    @field_validator("priority", mode="before")
    @classmethod
    def _parse_priority(cls, v: Any) -> int:
        if isinstance(v, str):
            v = v.strip().upper().lstrip("P")
        return int(v)

    @field_validator("size", mode="before")
    @classmethod
    def _parse_size(cls, v: Any) -> str:
        return str(v).strip().upper()

    @field_validator("tier", mode="before")
    @classmethod
    def _parse_tier(cls, v: Any) -> str:
        return str(v).strip().lower()

    def deadline_dt(self) -> datetime | None:
        if self.deadline is None:
            return None
        if isinstance(self.deadline, datetime):
            d = self.deadline
            return d if d.tzinfo else d.astimezone()
        # A date deadline means end of that local day.
        local_end = datetime.combine(self.deadline, datetime.max.time()).astimezone()
        return local_end

    @property
    def open(self) -> bool:
        return self.status in ("todo", "doing")
