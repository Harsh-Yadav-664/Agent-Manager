"""Core data models shared by providers, planner and outputs."""

from __future__ import annotations

import secrets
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


class Window(BaseModel):
    """One quota window, normalised to 'fraction used' (0.0 - 1.0)."""

    name: str  # "5h", "weekly", "monthly", or "model:<label>"
    used: float = Field(ge=0.0)
    resets_at: datetime | None = None
    length_seconds: int | None = None
    label: str | None = None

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


ProviderKind = Literal["subscription", "api"]


class ProviderUsage(BaseModel):
    provider: str
    kind: ProviderKind = "subscription"
    quality: Quality = Quality.UNKNOWN
    source: str = "none"
    fetched_at: datetime = Field(default_factory=now)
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
        return self.window("5h") or self._most_used("5h:")

    def short_window(self) -> Window | None:
        return self.window("5h") or self._most_used("5h:")

    @property
    def known(self) -> bool:
        return self.quality != Quality.UNKNOWN and self.budget_window() is not None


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
    created_at: datetime = Field(default_factory=now)
    done_at: datetime | None = None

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
