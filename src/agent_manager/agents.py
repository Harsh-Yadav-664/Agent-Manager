"""Agents people add themselves: any coding tool, model or paid API that isn't built in.

An added agent is a `providers:` entry in config.yaml. Its commands are run without a shell. They
come from the user, or from a definition the user was shown first; nothing an agent sends us over
MCP can set one.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path, PureWindowsPath
from typing import Annotated

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from agent_manager import config as config_mod
from agent_manager import settings, store
from agent_manager import tasks as tasks_mod
from agent_manager.config import DEFAULT_PROVIDERS, Amount, Config, ProviderConfig
from agent_manager.models import ProviderKind

BUILT_IN = frozenset(DEFAULT_PROVIDERS)
STARTED_HERE = ("claude", "codex", "antigravity")  # built in, with a program of their own
TIERS = ("mid", "low", "high")  # which model to fall back to, in this order
MAX_SHARED = 10_000

PIECE = re.compile(r"""(?:[^\s"']|"[^"]*"|'[^']*')+""")
QUOTED = re.compile(r'"([^"]*)"|\'([^\']*)\'')
PLACEHOLDER = re.compile(r"\{(\w+)\}")
PROMPT_ARG = re.compile(r"(--?[\w-]+=)?\{prompt\}")
# These read their arguments as code, so a question put there could run something.
SHELLS = {"cmd", "powershell", "pwsh", "sh", "bash", "zsh", "fish", "wsl", "ssh"}
USES = {"open": {"model", "prompt", "folder"}, "ask": {"model", "prompt"}, "usage": set()}


def is_custom(name: str) -> bool:
    return name not in BUILT_IN


def can(name: str, cfg: ProviderConfig, use: str) -> bool:
    """Whether Agent Manager can start this agent: to `open` a session, or to `ask` something."""
    return bool(getattr(cfg, use)) if is_custom(name) else name in STARTED_HERE


# ------------------------------------------------------------------ commands


def split(command: str) -> list[str]:
    r"""The parts of a command line. Backslashes are kept, so `C:\Tools\x.exe` works as typed."""
    if PIECE.sub("", command).strip():
        raise ValueError(f"a quote is never closed in: {command}")
    return [QUOTED.sub(lambda m: m[1] or m[2] or "", p) for p in PIECE.findall(command)]


def _program_name(argv: list[str]) -> str:
    return PureWindowsPath(argv[0]).name.lower().removesuffix(".exe")


def check(use: str, command: str) -> list[str]:
    """The parts of a command, once it is clear that it can be run safely."""
    argv = split(command)
    if not argv:
        raise ValueError("the command is empty")
    if PLACEHOLDER.search(argv[0]):
        raise ValueError("a command has to start with a program")
    for arg in argv[1:]:
        for name in PLACEHOLDER.findall(arg):
            if name not in USES[use]:
                can = ", ".join(f"{{{n}}}" for n in sorted(USES[use])) or "nothing"
                raise ValueError(f"{{{name}}} can't be used here (only {can})")
        if "{prompt}" in arg and not PROMPT_ARG.fullmatch(arg):
            raise ValueError("{prompt} has to be an argument of its own")
        if "{prompt}" in arg and _program_name(argv) in SHELLS:
            then = "is then typed in for you" if use == "ask" else "can be pasted in after it opens"
            raise ValueError(
                f"{argv[0]} would run the question as a command. Leave {{prompt}} out: "
                f"the question {then}"
            )
    return argv


def fill(
    use: str,
    command: str,
    model: str | None = None,
    prompt: str | None = None,
    folder: str | None = None,
) -> list[str]:
    """The command to run. An argument without a value is left out, with the option before it."""
    values = {"model": model, "prompt": prompt, "folder": folder}
    out: list[str] = []
    for arg in check(use, command):
        names = PLACEHOLDER.findall(arg)
        missing = [n for n in names if not values[n]]
        if not missing:
            for n in names:
                text = str(values[n])
                if n == "prompt" and arg == "{prompt}" and text.startswith("-"):
                    text = " " + text  # or it would be read as an option
                arg = arg.replace(f"{{{n}}}", text)
            out.append(arg)
            continue
        if arg.startswith("-"):
            continue
        if len(out) > 1 and out[-1].startswith("-"):
            out.pop()
        elif "model" in missing:
            raise ValueError("this agent needs a model name. Add one under Limits and models")
    return out


def find_program(cfg: ProviderConfig) -> str | None:
    """The full path of the program this agent is started with."""
    for use in ("open", "ask"):
        command = getattr(cfg, use)
        if command and (argv := split(command)):
            return resolve_program(argv[0])
    return None


def resolve_program(program: str) -> str | None:
    if "/" in program or "\\" in program:
        path = Path(program).expanduser()
        return str(path) if path.is_file() else None
    return shutil.which(program)


def any_model(cfg: ProviderConfig) -> str | None:
    return next((cfg.models[t] for t in TIERS if cfg.models.get(t)), None)


def launch_hint(cfg: ProviderConfig, model: str | None) -> str | None:
    """What to type to start it, for the plan."""
    if cfg.launch:
        return cfg.launch.format(model=model) if model else None
    if not cfg.open:
        return None
    try:
        return " ".join(fill("open", cfg.open, model or any_model(cfg)))
    except ValueError:
        return None


# ------------------------------------------------------------------ definitions


class Definition(BaseModel):
    """What someone enters to add an agent, and what they can share with others."""

    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=40)]
    kind: ProviderKind = "subscription"
    models: dict[str, Annotated[str, Field(max_length=100)]] = Field(default_factory=dict)
    open: str | None = None
    ask: str | None = None
    usage: str | None = None
    monthly_budget_usd: Amount | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _one_line(cls, v: object) -> object:
        return " ".join(v.split()) if isinstance(v, str) else v

    @field_validator("models")
    @classmethod
    def _tiers(cls, v: dict[str, str]) -> dict[str, str]:
        if extra := set(v) - set(TIERS):
            raise ValueError(f"unknown model tier {', '.join(sorted(extra))}: use low, mid or high")
        return {k: m.strip() for k, m in v.items() if m.strip()}

    @field_validator("open", "ask", "usage", mode="before")
    @classmethod
    def _command(cls, v: object, info) -> object:
        if not isinstance(v, str):
            return v
        v = v.strip()
        if not v:
            return None
        if "\n" in v or len(v) > 500:
            raise ValueError("a command is one line of at most 500 characters")
        check(info.field_name, v)
        return v

    @model_validator(mode="after")
    def _model_for_positional(self) -> Definition:
        for use in ("open", "ask"):
            command = getattr(self, use)
            if command:
                fill(use, command, next(iter(self.models.values()), None), "x", "x")
        return self

    def fields(self) -> dict[str, object]:
        """As a `providers:` entry."""
        out = self.model_dump(exclude={"name"}, exclude_none=True)
        return {"display_name": self.name, "enabled": True, **{k: v for k, v in out.items() if v}}


# Only what each tool's own documentation or --help says (checked 31 December 2026). `ask` is left
# out where the tool can't promise to change nothing.
PRESETS: dict[str, Definition] = {
    "copilot": Definition(
        name="GitHub Copilot",
        open="copilot --model {model} -i {prompt}",
        ask="copilot --silent --plan --model {model}",
    ),
    "opencode": Definition(
        name="OpenCode", kind="api", open="opencode --model {model} --prompt {prompt}"
    ),
    "aider": Definition(name="Aider", kind="api", open="aider --model {model}"),
    "grok": Definition(name="Grok Build", open="grok"),
    "ollama": Definition(
        name="Ollama",
        kind="local",
        models={"low": "gemma4"},
        open="ollama run {model}",
        ask="ollama run {model}",
    ),
}


def parse_shared(text: str) -> Definition:
    """Read a shared agent. Nothing is saved: the user sees its commands first."""
    if len(text) > MAX_SHARED:
        raise ValueError("this is too long to be an agent")
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError("this isn't a shared agent: it can't be read") from exc
    if not isinstance(data, dict) or "name" not in data:
        raise ValueError("this isn't a shared agent: it has no name")
    return Definition.model_validate(data)


def shared(name: str) -> str:
    """An agent as text for someone else. Leaves out budgets, limits and readings."""
    cfg = _custom(config_mod.load(), name)
    fields = {
        "name": cfg.display_name or name,
        "kind": cfg.kind,
        "models": cfg.models,
        "open": cfg.open,
        "ask": cfg.ask,
        "usage": cfg.usage,
    }
    return yaml.safe_dump(
        {k: v for k, v in fields.items() if v}, sort_keys=False, allow_unicode=True, width=1000
    )


# ------------------------------------------------------------------ add and remove


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def resolve(cfg: Config, name: str) -> str | None:
    """The agent meant by `name`: its id, or its name as shown."""
    wanted = name.strip()
    if wanted in cfg.providers:
        return wanted
    for key, p in cfg.providers.items():
        if wanted.casefold() in (key.casefold(), (p.display_name or key).casefold()):
            return key
    slug = _slug(wanted)
    return slug if slug in cfg.providers else None


def _custom(cfg: Config, name: str) -> ProviderConfig:
    if name not in cfg.providers:
        raise KeyError(f"no agent named {name}")
    if not is_custom(name):
        raise ValueError(f"{cfg.providers[name].display_name or name} is built in")
    return cfg.providers[name]


def save(definition: Definition, name: str | None = None) -> str:
    """Add an agent, or change the added agent `name`. Returns its id."""
    with store.locked():
        cfg = config_mod.load()
        if name is not None:
            _custom(cfg, name)
        taken = resolve(cfg, definition.name)
        if taken is not None and taken != name:
            raise ValueError(f"there is already an agent called {definition.name}")
        if name is None:
            base = name = _slug(definition.name) or "agent"
            n = 1
            while name in cfg.providers:
                n += 1
                name = f"{base}-{n}"
        old = dict.fromkeys(("kind", "models", "open", "ask", "usage", "monthly_budget_usd"))
        fields = {**old, **definition.fields()}
        if name in cfg.providers:
            fields["enabled"] = cfg.providers[name].enabled
        settings.set_agent(name, fields)
    return name


def remove(name: str) -> None:
    """Forget an added agent. Tasks that only it could do are open to every agent again."""
    with store.locked():
        cfg = config_mod.load()
        _custom(cfg, name)
        tasks = tasks_mod.load()
        if busy := next((t for t in tasks if t.status == "doing" and t.agent == name), None):
            raise ValueError(f"it is working on '{busy.title}'. Finish or release that first")
        settings.set_agent(name, None)
        if any(name in t.agents for t in tasks):
            tasks_mod.save(
                [t.model_copy(update={"agents": [a for a in t.agents if a != name]}) for t in tasks]
            )
        store.clear_manual(name)
        store.clear_report(name)


def plain(exc: ValidationError) -> str:
    first = exc.errors()[0]
    where = " ".join(str(x) for x in first["loc"][-1:])
    if first["type"] == "extra_forbidden":
        return f"'{where}' isn't something an agent can have"
    return f"{where}: {first['msg'].removeprefix('Value error, ')}".removeprefix(": ")
