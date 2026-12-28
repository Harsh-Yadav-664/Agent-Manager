"""Install/uninstall integrations: Claude Code status line hook, repo links, OS schedule."""

from __future__ import annotations

import json
import platform
import shlex
import shutil
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from agent_manager import paths, store
from agent_manager.providers._util import NO_WINDOW, cli_probes_enabled, parse_time
from agent_manager.providers.claude import claude_dir

CHAIN_FILE = "claude_statusline_chain.json"
HOOK_MARK = "agent_manager"
LINK_START = "<!-- agent-manager:start -->"
LINK_END = "<!-- agent-manager:end -->"
TASK_NAME = "AgentManagerDailyPlan"
ALERTS_TASK = "AgentManagerAlerts"
ALERTS_EVERY_MINUTES = 15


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
`get_next_task`. Claim it with `report_progress` (`doing`) before you start, and leave tasks
that are already taken alone. Only work on tasks assigned to you, at the stated model tier.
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


PS_STATUS = f"""
$ErrorActionPreference = 'Stop'
try {{
  $t = Get-ScheduledTask -TaskName '{TASK_NAME}'
  $i = $t | Get-ScheduledTaskInfo
  $f = {{ param($d) if ($d) {{ $d.ToUniversalTime().ToString('o') }} }}
  @{{ state = [string]$t.State; result = $i.LastTaskResult; missed = $i.NumberOfMissedRuns
     last = (& $f $i.LastRunTime); next = (& $f $i.NextRunTime) }} | ConvertTo-Json -Compress
}} catch {{
  @{{ error = [string]$_.CategoryInfo.Category; message = $_.Exception.Message }} | ConvertTo-Json -Compress
}}
"""
NEVER_RAN = 267011  # SCHED_S_TASK_HAS_NOT_RUN
RUNNING = 267009  # SCHED_S_TASK_RUNNING


class ScheduleHealth(BaseModel):
    """What the operating system says about the daily job. `None` means it doesn't say."""

    state: Literal["ok", "failing", "disabled", "missing", "unknown"]
    message: str
    last_run: datetime | None = None
    next_run: datetime | None = None
    missed_runs: int | None = None


def _run_scheduler(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """The only door to the OS scheduler for status and enable, so tests can close it."""
    if not cli_probes_enabled():
        raise OSError("scheduler access is switched off (AGM_DISABLE_CLI_PROBES)")
    return subprocess.run(
        argv,
        capture_output=True,
        text=True,
        timeout=20,
        stdin=subprocess.DEVNULL,
        creationflags=NO_WINDOW,
        check=False,
    )


def schedule_health() -> ScheduleHealth:
    """Read-only. Never installs, enables or changes anything."""
    windows = platform.system() == "Windows"
    argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command", PS_STATUS]
    try:
        out = _run_scheduler(argv if windows else ["crontab", "-l"])
        return parse_windows_status(json.loads(out.stdout)) if windows else parse_crontab(out)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return ScheduleHealth(state="unknown", message=f"The scheduler can't be read: {exc}")


def parse_windows_status(data: dict) -> ScheduleHealth:
    if data.get("error") == "ObjectNotFound":
        return ScheduleHealth(state="missing", message="No daily refresh is installed.")
    if data.get("error"):
        return ScheduleHealth(
            state="unknown", message=f"The scheduler can't be read: {data.get('message')}"
        )
    result, missed = data.get("result"), data.get("missed")
    last = None if result == NEVER_RAN else parse_time(data.get("last"))
    facts = {"last_run": last, "next_run": parse_time(data.get("next")), "missed_runs": missed}
    if data.get("state") == "Disabled":
        facts["next_run"] = None  # Windows still lists one, but it won't happen
        return ScheduleHealth(state="disabled", message="The daily refresh is turned off.", **facts)
    if result not in (0, NEVER_RAN, RUNNING):
        return ScheduleHealth(
            state="failing", message=f"The last daily refresh failed (code {result}).", **facts
        )
    if missed:
        return ScheduleHealth(
            state="failing", message=f"The daily refresh missed {missed} run(s).", **facts
        )
    return ScheduleHealth(state="ok", message="The daily refresh is on.", **facts)


def parse_crontab(out: subprocess.CompletedProcess[str]) -> ScheduleHealth:
    if out.returncode != 0 and "no crontab" not in out.stderr.lower():
        return ScheduleHealth(
            state="unknown", message=f"The scheduler can't be read: {out.stderr.strip()}"
        )
    lines = [ln.strip() for ln in out.stdout.splitlines() if TASK_NAME in ln]
    if not lines:
        return ScheduleHealth(state="missing", message="No daily refresh is installed.")
    if all(ln.startswith("#") for ln in lines):
        return ScheduleHealth(state="disabled", message="The daily refresh is turned off.")
    return ScheduleHealth(state="ok", message="The daily refresh is on.")


def enable_schedule() -> ScheduleHealth:
    """Turn an installed but disabled job back on. Only ever called on the user's request."""
    health = schedule_health()
    if health.state != "disabled":
        return health
    if platform.system() != "Windows":
        raise RuntimeError("Uncomment the Agent Manager line with `crontab -e`.")
    out = _run_scheduler(["schtasks", "/Change", "/TN", TASK_NAME, "/ENABLE"])
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or out.stdout.strip())
    return schedule_health()


def windows_task_xml(hour: int, minute: int) -> str:
    """Task definition: daily, runs on battery, and runs as soon as possible if a start was missed."""
    start = f"{date.today().isoformat()}T{hour:02d}:{minute:02d}:00"
    trigger = f"""    <CalendarTrigger>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>"""
    return _task_xml("Agent Manager daily plan refresh", trigger, sys.executable, "plan --quiet")


def _task_xml(description: str, trigger: str, command: str, arguments: str) -> str:
    from xml.sax.saxutils import escape

    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{description}</Description></RegistrationInfo>
  <Triggers>
{trigger}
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
      <Command>{escape(command)}</Command>
      <Arguments>-m agent_manager {arguments}</Arguments>
    </Exec>
  </Actions>
</Task>
"""


# ------------------------------------------------------------------ desktop alerts


def alerts_task_xml() -> str:
    start = f"{date.today().isoformat()}T00:00:00"
    trigger = f"""    <TimeTrigger>
      <Repetition>
        <Interval>PT{ALERTS_EVERY_MINUTES}M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>{start}</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>"""
    windowless = Path(sys.executable).with_name("pythonw.exe")
    command = str(windowless) if windowless.exists() else sys.executable
    return _task_xml("Agent Manager desktop alerts", trigger, command, "alerts check --quiet")


def install_alerts(name: str = ALERTS_TASK) -> None:
    """Check for alerts in the background (Windows). Only ever called on the user's request."""
    xml_path = paths.ensure_home() / "state" / "alerts_task.xml"
    xml_path.write_text(alerts_task_xml(), encoding="utf-16")
    out = _run_scheduler(["schtasks", "/Create", "/F", "/TN", name, "/XML", str(xml_path)])
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or out.stdout.strip())


def uninstall_alerts(name: str = ALERTS_TASK) -> bool:
    return _run_scheduler(["schtasks", "/Delete", "/F", "/TN", name]).returncode == 0


def alerts_installed(name: str = ALERTS_TASK) -> bool:
    return _run_scheduler(["schtasks", "/Query", "/TN", name]).returncode == 0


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
