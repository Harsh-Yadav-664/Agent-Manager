"""Usage of agents people added themselves.

In this order: the agent's own usage command, then the newer of what was reported to us and what
the user entered. The command and `agm usage report` read the same small JSON format, described in
docs/ADD_AN_AGENT.md.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from typing import Annotated, Any

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from agent_manager import paths, store
from agent_manager.config import ProviderConfig
from agent_manager.models import ProviderUsage, Quality, Window, now
from agent_manager.providers import manual
from agent_manager.providers._util import (
    NO_WINDOW,
    cli_probes_enabled,
    month_window,
    parse_time,
    window_name_for_minutes,
)

TIMEOUT = 30
MAX_OUTPUT = 200_000
HOURS = {"5h": 5, "daily": 24, "weekly": 7 * 24, "monthly": 30 * 24}
LABELS = {"5h": "5 hours", "daily": "Today", "weekly": "This week", "monthly": "This month"}
FURTHEST = timedelta(days=400)
Number = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class ReportedWindow(BaseModel):
    """One limit: how much of it is used, and when it starts again."""

    name: str | None = Field(None, description="5h, daily, weekly or monthly")
    hours: Annotated[float, Field(gt=0, le=24 * 366)] | None = Field(
        None, description="Length of the limit, if none of the names fits"
    )
    used_pct: Number | None = Field(None, description="Used so far, 0 to 100")
    used: Number | None = Field(None, description="Used so far, in the tool's own unit")
    limit: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    resets_at: datetime | None = Field(None, description="ISO 8601 time or Unix seconds")

    @field_validator("resets_at", mode="before")
    @classmethod
    def _time(cls, v: Any) -> Any:
        if v is None:
            return None
        at = parse_time(v)
        if at is None:
            raise ValueError("use an ISO 8601 time or Unix seconds")
        at = at if at.tzinfo else at.astimezone()
        if abs(at - now()) > FURTHEST:
            raise ValueError("that reset is more than a year away")
        return at

    @model_validator(mode="after")
    def _complete(self) -> ReportedWindow:
        if self.used_pct is None and (self.used is None or self.limit is None):
            raise ValueError("give used_pct, or both used and limit")
        if self.name is None:
            if self.hours is None:
                raise ValueError("give a name (5h, daily, weekly or monthly) or hours")
            found = window_name_for_minutes(self.hours * 60)
            self.name = found if found in HOURS else "daily" if self.hours <= 48 else "weekly"
        elif self.name not in HOURS:
            raise ValueError("name has to be 5h, daily, weekly or monthly")
        return self

    def window(self) -> Window:
        used = self.used_pct / 100 if self.used_pct is not None else self.used / self.limit
        return Window(
            name=self.name,
            used=used,
            resets_at=self.resets_at,
            length_seconds=int((self.hours or HOURS[self.name]) * 3600),
            label=LABELS[self.name],
        )


class Report(BaseModel):
    windows: Annotated[list[ReportedWindow], Field(max_length=4)] = Field(default_factory=list)
    spent_usd: Number | None = None
    budget_usd: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None

    @model_validator(mode="after")
    def _something(self) -> Report:
        if not self.windows and self.spent_usd is None:
            raise ValueError("give windows or spent_usd")
        names = [w.name for w in self.windows]
        if len(names) != len(set(names)):
            raise ValueError("each limit can only be given once")
        return self


def parse(text: str) -> Report:
    """Read a report, or raise ValueError with one line that says what is wrong."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        said = text.strip().splitlines()[0][:120] if text.strip() else "nothing"
        raise ValueError(f"expected JSON, got: {said}") from exc
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return check(data)


def check(data: dict[str, Any]) -> Report:
    try:
        return Report.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(x) for x in first["loc"])
        said = first["msg"].removeprefix("Value error, ")
        raise ValueError(f"{where}: {said}" if where else said) from exc


def to_usage(
    name: str, cfg: ProviderConfig, report: Report, at: datetime, quality: Quality, source: str
) -> ProviderUsage:
    usage = ProviderUsage(
        provider=name, kind=cfg.kind, quality=quality, source=source, fetched_at=at
    )
    budget = cfg.monthly_budget_usd or report.budget_usd
    usage.windows = [w.window() for w in report.windows]
    if report.spent_usd is not None:
        usage.spent_usd = report.spent_usd
        usage.budget_usd = budget
        if budget and not usage.window("monthly"):
            usage.windows.append(month_window(report.spent_usd, budget, at))
    if not usage.windows:
        usage.quality = Quality.UNKNOWN
        usage.errors.append("spending is known, but there is no monthly budget to compare it with")
    return usage.as_of(now())


def run_command(name: str, cfg: ProviderConfig) -> ProviderUsage:
    """Ask the agent's usage command. Raises ValueError or OSError when that doesn't work."""
    from agent_manager import agents

    if not cli_probes_enabled():
        raise OSError("usage commands are switched off (AGM_DISABLE_CLI_PROBES)")
    argv = agents.check("usage", cfg.usage or "")
    program = agents.resolve_program(argv[0])
    if program is None:
        raise ValueError(f"usage command: {argv[0]} wasn't found")
    try:
        out = subprocess.run(  # noqa: S603 - the user's own command, no shell
            [program, *argv[1:]],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
            stdin=subprocess.DEVNULL,
            cwd=paths.state_dir(),
            creationflags=NO_WINDOW,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"usage command: no answer in {TIMEOUT} seconds") from exc
    if out.returncode != 0:
        said = (out.stderr.strip() or out.stdout.strip()).splitlines()
        raise ValueError(
            f"usage command failed ({out.returncode}): {said[-1][:200] if said else ''}"
        )
    if len(out.stdout) > MAX_OUTPUT:
        raise ValueError("usage command: the answer is too long")
    try:
        report = parse(out.stdout.lstrip("\ufeff"))
    except ValueError as exc:
        raise ValueError(f"usage command: {exc}") from exc
    return to_usage(name, cfg, report, now(), Quality.EXACT, "usage command")


def from_report(name: str, cfg: ProviderConfig) -> ProviderUsage | None:
    entry = store.get_report(name)
    if not isinstance(entry, dict):
        return None
    at = parse_time(entry.get("at"))
    try:
        report = check(entry["report"])
    except (KeyError, TypeError, ValueError):
        return None
    if at is None:
        return None
    # An agent repeating a number may have made it up, so its word alone never confirms work.
    if entry.get("by") == "agent":
        return to_usage(name, cfg, report, at, Quality.ESTIMATED, "agent report")
    return to_usage(name, cfg, report, at, Quality.EXACT, "usage report")


def collect(name: str, cfg: ProviderConfig) -> ProviderUsage:
    if cfg.kind == "local":
        window = Window(name="weekly", used=0.0, label="No limit")
        return ProviderUsage(
            provider=name,
            kind="local",
            quality=Quality.EXACT,
            source="runs on this computer",
            windows=[window],
        )
    errors: list[str] = []
    if cfg.usage:
        try:
            return run_command(name, cfg)
        except (ValueError, OSError) as exc:
            errors.append(str(exc))
    known = [u for u in (from_report(name, cfg), manual.from_manual(name, cfg)) if u is not None]
    if not known:
        return manual.unknown(name, cfg, errors)
    usage = max(known, key=lambda u: (u.known, u.fetched_at))
    usage.errors = [*errors, *usage.errors]
    return usage
