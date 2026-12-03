"""Install/uninstall integrations: Claude Code status line hook, repo links, OS schedule."""

from __future__ import annotations

import json
import platform
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from agent_manager import paths, store
from agent_manager.providers.claude import claude_dir

CHAIN_FILE = "claude_statusline_chain.json"
HOOK_MARK = "agent_manager"
LINK_START = "<!-- agent-manager:start -->"
LINK_END = "<!-- agent-manager:end -->"
TASK_NAME = "AgentManagerDailyPlan"


def self_command() -> str:
    """A command line that runs this package with the current interpreter."""
    exe = sys.executable
    if platform.system() == "Windows":
        return f'"{exe}" -m agent_manager'
    return f"{shlex.quote(exe)} -m agent_manager"


# ------------------------------------------------------------------ Claude Code status line


def _settings_path() -> Path:
    return claude_dir() / "settings.json"


def install_claude_hook() -> str:
    settings_path = _settings_path()
    settings = store.read_json(settings_path, {}) or {}
    current = settings.get("statusLine") or {}
    cmd = f"{self_command()} hook claude-statusline"
    if HOOK_MARK in str(current.get("command", "")):
        return "already installed"
    if current:
        store.write_json(paths.state_dir() / CHAIN_FILE, current)
    settings["statusLine"] = {"type": "command", "command": cmd, "padding": 0}
    if settings_path.exists():
        shutil.copy2(settings_path, settings_path.with_suffix(".json.agm-backup"))
    store.write_json(settings_path, settings)
    chained = f" (your previous status line is kept: {current.get('command')})" if current else ""
    return f"installed in {settings_path}{chained}"


def uninstall_claude_hook() -> str:
    settings_path = _settings_path()
    settings = store.read_json(settings_path, {}) or {}
    if HOOK_MARK not in str((settings.get("statusLine") or {}).get("command", "")):
        return "not installed"
    previous = store.read_json(paths.state_dir() / CHAIN_FILE)
    if previous:
        settings["statusLine"] = previous
    else:
        settings.pop("statusLine", None)
    store.write_json(settings_path, settings)
    (paths.state_dir() / CHAIN_FILE).unlink(missing_ok=True)
    return "removed" + (" and restored your previous status line" if previous else "")


def run_chained_statusline(raw_stdin: str) -> str | None:
    previous = store.read_json(paths.state_dir() / CHAIN_FILE)
    cmd = (previous or {}).get("command")
    if not cmd:
        return None
    try:
        out = subprocess.run(
            cmd, input=raw_stdin, capture_output=True, text=True, shell=True, timeout=5, check=False
        )
        return out.stdout.rstrip("\n")
    except (OSError, subprocess.SubprocessError):
        return None


# ------------------------------------------------------------------ repo linking


def link_block(project: str) -> str:
    return f"""{LINK_START}
## Work plan (Agent Manager)

This repo's work is scheduled by Agent Manager across Claude, Codex and Antigravity.
Before starting, read `.agent-manager/PLAN.md` (project: `{project}`) or call the MCP tool
`get_next_task`. Only work on tasks assigned to you, at the stated model tier.
When you finish or get blocked, call `report_progress` (or run `agm done <task-id>`),
and update `STATUS.md` (done / next / blockers).
{LINK_END}
"""


def _upsert_block(file: Path, block: str) -> None:
    text = file.read_text(encoding="utf-8") if file.exists() else ""
    if LINK_START in text and LINK_END in text:
        head, rest = text.split(LINK_START, 1)
        _, tail = rest.split(LINK_END, 1)
        text = head + block.strip() + tail
    else:
        text = (text.rstrip() + "\n\n" if text.strip() else "") + block
    file.write_text(text, encoding="utf-8")


def link_repo(repo: Path, project: str) -> list[str]:
    """Point the repo's agent instruction files at the generated plan."""
    repo = repo.expanduser().resolve()
    if not repo.is_dir():
        raise FileNotFoundError(f"{repo} is not a folder")
    done: list[str] = []
    agents = repo / "AGENTS.md"
    _upsert_block(agents, link_block(project))
    done.append(str(agents))
    claude_md = repo / "CLAUDE.md"
    if claude_md.exists():
        text = claude_md.read_text(encoding="utf-8")
        if "@AGENTS.md" not in text and LINK_START not in text:
            claude_md.write_text(text.rstrip() + "\n\n@AGENTS.md\n", encoding="utf-8")
            done.append(f"{claude_md} (imports AGENTS.md)")
    else:
        claude_md.write_text("@AGENTS.md\n", encoding="utf-8")
        done.append(f"{claude_md} (imports AGENTS.md)")
    gemini = repo / "GEMINI.md"
    if gemini.exists():
        _upsert_block(gemini, link_block(project))
        done.append(str(gemini))
    status = repo / "STATUS.md"
    if not status.exists():
        status.write_text(
            "# Status\n\n## Done\n\n-\n\n## Next\n\n-\n\n## Blockers\n\n-\n", encoding="utf-8"
        )
        done.append(str(status))
    gitignore = repo / ".gitignore"
    if gitignore.exists() and ".agent-manager/" not in gitignore.read_text(encoding="utf-8"):
        with gitignore.open("a", encoding="utf-8") as fh:
            fh.write("\n.agent-manager/\n")
        done.append(f"{gitignore} (+ .agent-manager/)")
    (repo / ".agent-manager").mkdir(exist_ok=True)
    return done


# ------------------------------------------------------------------ OS schedule


def install_schedule(time_hhmm: str = "09:00") -> str:
    hh, mm = time_hhmm.split(":")
    system = platform.system()
    if system == "Windows":
        xml_path = paths.state_dir() / "schedule_task.xml"
        xml_path.write_text(windows_task_xml(int(hh), int(mm)), encoding="utf-16")
        out = subprocess.run(
            ["schtasks", "/Create", "/F", "/TN", TASK_NAME, "/XML", str(xml_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if out.returncode != 0:
            raise RuntimeError(out.stderr.strip() or out.stdout.strip())
        return (
            f"Windows Task Scheduler: '{TASK_NAME}' daily at {time_hhmm} "
            "(runs on battery, catches up after a missed start)"
        )
    line = f"{int(mm)} {int(hh)} * * * {self_command()} plan --quiet  # {TASK_NAME}"
    current = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
    lines = [ln for ln in current.stdout.splitlines() if TASK_NAME not in ln]
    lines.append(line)
    proc = subprocess.run(
        ["crontab", "-"], input="\n".join(lines) + "\n", text=True, capture_output=True, check=False
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip())
    return f"crontab: daily at {time_hhmm}"


def windows_task_xml(hour: int, minute: int) -> str:
    """Task definition: daily, runs on battery, and runs as soon as possible if a start was missed."""
    from datetime import date
    from xml.sax.saxutils import escape

    start = f"{date.today().isoformat()}T{hour:02d}:{minute:02d}:00"
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Agent Manager daily plan refresh</Description></RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(sys.executable)}</Command>
      <Arguments>-m agent_manager plan --quiet</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def uninstall_schedule() -> str:
    if platform.system() == "Windows":
        out = subprocess.run(
            ["schtasks", "/Delete", "/F", "/TN", TASK_NAME],
            capture_output=True,
            text=True,
            check=False,
        )
        return "removed" if out.returncode == 0 else "not installed"
    current = subprocess.run(["crontab", "-l"], capture_output=True, text=True, check=False)
    lines = [ln for ln in current.stdout.splitlines() if TASK_NAME not in ln]
    subprocess.run(["crontab", "-"], input="\n".join(lines) + "\n", text=True, check=False)
    return "removed"


def mcp_config_snippet() -> str:
    exe = sys.executable
    return json.dumps(
        {"mcpServers": {"agent-manager": {"command": exe, "args": ["-m", "agent_manager", "mcp"]}}},
        indent=2,
    )
