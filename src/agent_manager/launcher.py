"""Start agents from Agent Manager: one-off headless asks and interactive sessions.

Prompts are never passed through a shell. Headless runs are read-only by default
(Claude plan mode, Codex read-only sandbox, agy plan mode) and run in a scratch folder.
"""

from __future__ import annotations

import os
import platform
import shlex
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from agent_manager import agents, paths
from agent_manager import config as config_mod
from agent_manager.config import Config, ProviderConfig
from agent_manager.providers import antigravity, claude, codex
from agent_manager.providers._util import NO_WINDOW

ASK_TIMEOUT = 600
MAX_PROMPT = 20_000
AGENTS = agents.STARTED_HERE  # built in; `startable` adds the user's own
PROMPT_MARK = "\0prompt\0"  # stands for the question until the command is run


@dataclass
class RunResult:
    agent: str
    ok: bool
    output: str
    seconds: float
    command: str


def find_binary(agent: str) -> str | None:
    if agent == "claude":
        return claude.find_claude()
    if agent == "codex":
        return codex._find_codex()
    if agent == "antigravity":
        return antigravity.find_agy()
    cfg = _custom(agent)
    return agents.find_program(cfg) if cfg else None


def _custom(agent: str) -> ProviderConfig | None:
    return config_mod.load().providers.get(agent) if agents.is_custom(agent) else None


def startable(cfg: Config, use: str = "open") -> list[str]:
    """Enabled agents that Agent Manager can start itself: for a session, or for one question."""
    return [n for n, p in cfg.enabled_providers().items() if agents.can(n, p, use)]


def _shell_shim(binary: str) -> bool:
    # cmd.exe re-parses the arguments of .cmd/.bat files, so user text must not go there.
    return binary.lower().endswith((".cmd", ".bat"))


def headless_command(agent: str, binary: str, model: str | None) -> tuple[list[str], bool]:
    """argv for a one-off, read-only run, and whether the prompt goes on stdin."""
    if agent == "claude":
        argv = [binary, "-p", "--permission-mode", "plan"]
        if model:
            argv += ["--model", model]
        return argv, True
    if agent == "codex":
        argv = [binary, "exec", "--sandbox", "read-only", "--skip-git-repo-check"]
        if model:
            argv += ["-c", f'model_reasoning_effort="{model}"']
        return argv + ["-"], True
    if agent == "antigravity":
        argv = [binary, "--mode", "plan", "--output-format", "text"]
        if model:
            argv += ["--model", model]
        return argv + ["-p"], False  # agy takes the prompt as the -p value
    cfg = _custom(agent)
    if cfg is None or not cfg.ask:
        raise ValueError(f"{agent} can't be asked from here")
    argv = agents.fill("ask", cfg.ask, model or agents.any_model(cfg), PROMPT_MARK)
    argv[0] = agents.resolve_program(argv[0]) or binary
    return argv, not any(PROMPT_MARK in a for a in argv)


def interactive_command(
    agent: str, binary: str, model: str | None, prompt: str | None, folder: str | None = None
) -> list[str]:
    """argv for an interactive session, optionally seeded with a first prompt."""
    seed = prompt if prompt and not _shell_shim(binary) else None
    if agent == "claude":
        argv = [binary] + (["--model", model] if model else [])
        return argv + ([seed] if seed else [])
    if agent == "codex":
        argv = [binary] + (["-c", f'model_reasoning_effort="{model}"'] if model else [])
        return argv + ([seed] if seed else [])
    if agent == "antigravity":
        argv = [binary] + (["--model", model] if model else [])
        return argv + (["-i", seed] if seed else [])
    cfg = _custom(agent)
    if cfg is None or not cfg.open:
        raise ValueError(f"{agent} has no start command")
    argv = agents.fill("open", cfg.open, model or agents.any_model(cfg), seed, folder)
    return [binary, *argv[1:]]


def takes_prompt(agent: str, binary: str) -> bool:
    """Whether a new session can be given its first message."""
    cfg = _custom(agent)
    return not _shell_shim(binary) and (cfg is None or "{prompt}" in (cfg.open or ""))


def _display(argv: list[str]) -> str:
    return " ".join(shlex.quote(a) for a in argv)


def _scratch_dir() -> Path:
    d = paths.state_dir() / "asks"
    d.mkdir(parents=True, exist_ok=True)
    return d


def run_headless(
    agent: str, model: str | None, prompt: str, timeout: int = ASK_TIMEOUT
) -> RunResult:
    prompt = prompt.strip()
    if not prompt or len(prompt) > MAX_PROMPT:
        raise ValueError(f"prompt must be 1-{MAX_PROMPT} characters")
    binary = find_binary(agent)
    if not binary:
        raise FileNotFoundError(f"{agent} CLI not found")
    argv, via_stdin = headless_command(agent, binary, model)
    if not via_stdin:
        if _shell_shim(binary):
            raise RuntimeError(f"{binary} is a shell script; refusing to pass the prompt to it")
        if agent in AGENTS:
            argv = [*argv, PROMPT_MARK]
        elif prompt.startswith("-"):
            prompt = " " + prompt  # or it would be read as an option
    shown = [a.replace(PROMPT_MARK, "<prompt>") for a in argv]
    argv = [a.replace(PROMPT_MARK, prompt) for a in argv]
    env = {**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    start = time.monotonic()
    try:
        out = subprocess.run(
            argv,
            input=prompt if via_stdin else None,
            stdin=None if via_stdin else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=_scratch_dir(),
            env=env,
            creationflags=NO_WINDOW,
            check=False,
        )
        ok = out.returncode == 0
        text = out.stdout.strip() or out.stderr.strip()
    except subprocess.TimeoutExpired:
        ok, text = False, f"timed out after {timeout}s"
    return RunResult(agent, ok, text, round(time.monotonic() - start, 1), _display(shown))


def open_session(agent: str, model: str | None, prompt: str | None, cwd: str | None) -> RunResult:
    """Open the agent in a new terminal window (Windows); elsewhere return the command to run."""
    binary = find_binary(agent)
    if not binary:
        raise FileNotFoundError(f"{agent} CLI not found")
    if prompt and len(prompt) > MAX_PROMPT:
        raise ValueError("prompt too long")
    folder = Path(cwd).expanduser() if cwd else paths.user_home()
    if not folder.is_dir():
        folder = paths.user_home()
    argv = interactive_command(agent, binary, model, prompt, str(folder))
    if platform.system() != "Windows":
        return RunResult(agent, False, f"cd {shlex.quote(str(folder))} && {_display(argv)}", 0, "")
    subprocess.Popen(  # noqa: S603 - argv list, no shell
        argv,
        cwd=folder,
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
        close_fds=True,
    )
    said = f"opened {agent} in {folder}"
    if prompt and not takes_prompt(agent, binary):
        said += ". It can't take a first message this way, so paste it in"
    return RunResult(agent, True, said, 0, _display(argv))


def as_dict(r: RunResult) -> dict:
    return asdict(r)
