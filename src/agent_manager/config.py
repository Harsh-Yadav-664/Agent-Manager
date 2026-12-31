"""User configuration (config.yaml) with safe defaults."""

from __future__ import annotations

from datetime import time
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator

from agent_manager import paths
from agent_manager.models import ProviderKind

Percent = Annotated[float, Field(ge=0, le=100)]
Amount = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class ProviderConfig(BaseModel):
    enabled: bool = True
    kind: ProviderKind = "subscription"
    display_name: str | None = None
    # tier -> model name/alias shown in the plan and used in launch hints
    models: dict[str, str] = Field(default_factory=dict)
    # launch hint, {model} is replaced, e.g. "claude --model {model}"
    launch: str | None = None
    # Agents people add themselves (see agents.py). One command line each, run without a shell.
    open: str | None = None  # start a session: {model}, {prompt} and {folder} are filled in
    ask: str | None = None  # one question, answered without changing files: {model}, {prompt}
    usage: str | None = None  # prints how much is used, as in docs/ADD_AN_AGENT.md
    # subscription-only
    allow_oauth_probe: bool = False  # Claude: opt-in, see docs/DATA_SOURCES.md
    use_cli: bool = True  # read usage from the vendor CLI (claude/agy /usage) when apps are closed
    capacity_tokens_weekly: float | None = None  # calibrated automatically
    # api-only
    monthly_budget_usd: Amount | None = None
    admin_key_env: str | None = None
    # planning
    share_pct: Percent = 100.0  # hard limit: the planner never goes above it, even for P0

    @field_validator("models")
    @classmethod
    def _tiers(cls, v: dict[str, str]) -> dict[str, str]:
        return {k.lower(): s for k, s in v.items()}


class WeekConfig(BaseModel):
    reserve_pct: Percent = 10.0  # kept free for unplanned work; urgent tasks may use it
    excluded_pct: Percent = 0.0  # never planned (chat, experiments, ...)
    pacing: bool = True  # spread budget evenly across the days left
    use_it_or_lose_it_hours: Amount = 36.0
    short_window_hot_pct: Percent = 85.0  # 5h window above this -> prefer other agents now


class ProjectConfig(BaseModel):
    cap_pct: Percent | None = None  # max share of any provider's window
    priority_boost: int = 0  # subtract from task priority (P2 -> P1 with boost 1)
    repo: str | None = None
    preferred_agents: list[str] = Field(default_factory=list)
    paused: bool = False


class CostsConfig(BaseModel):
    # Fraction of a subscription's weekly window a task uses at mid tier.
    subscription: dict[str, Amount] = Field(
        default_factory=lambda: {"S": 0.02, "M": 0.06, "L": 0.15, "XL": 0.30}
    )
    # USD per task at mid tier for API providers.
    api_usd: dict[str, Amount] = Field(
        default_factory=lambda: {"S": 0.5, "M": 2.0, "L": 6.0, "XL": 15.0}
    )
    tier_multiplier: dict[str, Amount] = Field(
        default_factory=lambda: {"low": 0.35, "mid": 1.0, "high": 1.8}
    )


class AlertsConfig(BaseModel):
    """`agm alerts`: no notifications between these local times. Equal times mean never quiet."""

    quiet_from: time = time(22, 0)
    quiet_to: time = time(8, 0)

    @field_validator("quiet_from", "quiet_to", mode="before")
    @classmethod
    def _clock(cls, v: Any) -> Any:
        if isinstance(v, int):  # YAML reads an unquoted 22:00 as 22 * 60 + 0
            return time(v // 60, v % 60) if 0 <= v < 24 * 60 else str(v)
        return v

    def quiet_at(self, t: time) -> bool:
        if self.quiet_from <= self.quiet_to:
            return self.quiet_from <= t < self.quiet_to
        return t >= self.quiet_from or t < self.quiet_to


class Config(BaseModel):
    version: int = 1
    planner: Literal["deadline-first"] = "deadline-first"
    week: WeekConfig = Field(default_factory=WeekConfig)
    providers: dict[str, ProviderConfig] = Field(default_factory=dict)
    projects: dict[str, ProjectConfig] = Field(default_factory=dict)
    costs: CostsConfig = Field(default_factory=CostsConfig)
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)

    def enabled_providers(self) -> dict[str, ProviderConfig]:
        return {k: v for k, v in self.providers.items() if v.enabled}

    def project(self, name: str) -> ProjectConfig:
        return self.projects.get(name, ProjectConfig())


DEFAULT_PROVIDERS: dict[str, ProviderConfig] = {
    "claude": ProviderConfig(
        display_name="Claude (Code + chat)",
        models={"high": "opus", "mid": "sonnet", "low": "haiku"},
        launch="claude --model {model}",
    ),
    "codex": ProviderConfig(
        display_name="Codex",
        models={"high": "high", "mid": "medium", "low": "low"},
        launch='codex -c model_reasoning_effort="{model}"',
    ),
    "antigravity": ProviderConfig(
        display_name="Antigravity",
        # `agy models` ids (Dec 2026); used for `agy --model` and quick asks
        models={
            "high": "gemini-4-hydrogen-high",
            "mid": "gemini-4-hydrogen-medium",
            "low": "gemini-4-hydrogen-low",
        },
        launch="agy --model {model}",
    ),
    "anthropic-api": ProviderConfig(
        enabled=False,
        kind="api",
        display_name="Anthropic API",
        models={"high": "claude-opus-5-5", "mid": "claude-sonnet-5-5", "low": "claude-haiku-5-5"},
        monthly_budget_usd=50.0,
        admin_key_env="ANTHROPIC_ADMIN_KEY",
    ),
    "openai-api": ProviderConfig(
        enabled=False,
        kind="api",
        display_name="OpenAI API",
        models={"high": "your-large-model", "mid": "your-mid-model", "low": "your-small-model"},
        monthly_budget_usd=50.0,
        admin_key_env="OPENAI_ADMIN_KEY",
    ),
}


def default_config() -> Config:
    return Config(providers={k: v.model_copy(deep=True) for k, v in DEFAULT_PROVIDERS.items()})


DEFAULT_CONFIG_YAML = """\
# Agent Manager configuration. Docs: https://github.com/Harsh-Yadav-664/Agent-Manager
version: 1

week:
  reserve_pct: 10          # % of every budget kept free for unplanned work
  excluded_pct: 0          # % the planner never touches (e.g. everyday chat)
  pacing: true             # spread the remaining budget across the days left
  use_it_or_lose_it_hours: 36
  short_window_hot_pct: 85 # 5-hour window above this -> route new work elsewhere

providers:
  claude:
    enabled: true
    models: {high: opus, mid: sonnet, low: haiku}
    launch: "claude --model {model}"
    allow_oauth_probe: false   # opt-in, read docs/DATA_SOURCES.md first
  codex:
    enabled: true
    models: {high: high, mid: medium, low: low}   # reasoning effort
    launch: 'codex -c model_reasoning_effort="{model}"'
  antigravity:
    enabled: true
    models: {high: gemini-4-hydrogen-high, mid: gemini-4-hydrogen-medium, low: gemini-4-hydrogen-low}  # `agy models`
    launch: "agy --model {model}"
  anthropic-api:
    enabled: false
    kind: api
    monthly_budget_usd: 50
    admin_key_env: ANTHROPIC_ADMIN_KEY
    models: {high: claude-opus-5-5, mid: claude-sonnet-5-5, low: claude-haiku-5-5}
  openai-api:
    enabled: false
    kind: api
    monthly_budget_usd: 50
    admin_key_env: OPENAI_ADMIN_KEY
    models: {high: your-large-model, mid: your-mid-model, low: your-small-model}

# Per-project rules. cap_pct = max share of any agent's window this project may use.
projects: {}
#  kaggle:
#    cap_pct: 40
#    repo: "D:/CODE/kaggle-comp"
#    preferred_agents: [codex, antigravity]
#  assignments:
#    priority_boost: 1

costs:
  subscription: {S: 0.02, M: 0.06, L: 0.15, XL: 0.30}  # share of a weekly window at mid tier
  api_usd: {S: 0.5, M: 2, L: 6, XL: 15}                # USD per task at mid tier
  tier_multiplier: {low: 0.35, mid: 1.0, high: 1.8}

alerts:                    # turn on with `agm alerts on`
  quiet_from: "22:00"
  quiet_to: "08:00"
"""


def load(path: Path | None = None) -> Config:
    path = path or paths.config_file()
    cfg = default_config()
    if not path.exists():
        _merge_links(cfg)
        return cfg
    return parse(path.read_text(encoding="utf-8"))


def parse(text: str) -> Config:
    """The settings in `text`, on top of the defaults."""
    cfg = default_config()
    raw = yaml.safe_load(text) or {}
    user = Config.model_validate({k: v for k, v in raw.items() if k != "providers"})
    providers = dict(cfg.providers)
    for name, pdata in (raw.get("providers") or {}).items():
        base = providers.get(name, ProviderConfig()).model_dump()
        base.update(pdata or {})
        providers[name] = ProviderConfig.model_validate(base)
    user.providers = providers
    _merge_links(user)
    return user


def _merge_links(cfg: Config) -> None:
    """Repos linked with `agm link` live in state/links.json so config.yaml is never rewritten."""
    import json

    try:
        links = json.loads(paths.links_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    for project, repo in (links or {}).items():
        proj = cfg.projects.get(project) or ProjectConfig()
        if not proj.repo:
            proj.repo = repo
        cfg.projects[project] = proj


def write_default(path: Path | None = None, overwrite: bool = False) -> Path:
    path = path or paths.config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and not overwrite:
        return path
    path.write_text(DEFAULT_CONFIG_YAML, encoding="utf-8")
    return path
