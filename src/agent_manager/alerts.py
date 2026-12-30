"""Desktop notifications for the few things worth an interruption.

An agent hit its limit, that agent is available again, or a deadline is in trouble. Each is sent
once. Nothing is sent from a reading that can't be trusted, and nothing leaves this computer.
"""

from __future__ import annotations

import contextlib
import os
import platform
import subprocess
from datetime import datetime, timedelta
from typing import Any

from agent_manager import config as config_mod
from agent_manager import paths, service, store
from agent_manager.models import Freshness, now
from agent_manager.planner import EXHAUSTED, Plan, ProviderSummary
from agent_manager.providers._util import NO_WINDOW, cli_probes_enabled, parse_time

STATE_FILE = "alerts.json"
REPEAT_AFTER = timedelta(
    hours=12
)  # a deadline that goes in and out of trouble is not news each time
MAX_LINES = 4  # what a notification can show

# Text arrives in environment variables and is added as text nodes, so it is never run or parsed.
TOAST = r"""
$ErrorActionPreference = 'Stop'
[void][Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]
$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$t = $x.GetElementsByTagName('text')
[void]$t.Item(0).AppendChild($x.CreateTextNode($env:AGM_TITLE))
[void]$t.Item(1).AppendChild($x.CreateTextNode($env:AGM_BODY))
if ($env:AGM_PREVIEW) { $x.GetXml(); exit }
$n = New-Object Windows.UI.Notifications.ToastNotification $x
$id = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show($n)
"""


def load_state() -> dict[str, Any]:
    state = store.read_json(paths.state_dir() / STATE_FILE, {})
    return state if isinstance(state, dict) else {}


def _full(s: ProviderSummary) -> bool | None:
    """Whether the agent is out of quota, or None when the reading can't say."""
    if s.freshness != Freshness.CURRENT.value:
        return None
    return max(s.used or 0.0, s.short_used or 0.0) >= EXHAUSTED


def _limit_hit(plan: Plan, s: ProviderSummary) -> str:
    resets = s.resets_at if (s.used or 0.0) >= EXHAUSTED else s.short_resets_at
    text = f"{s.name} hit its limit."
    if resets is not None:
        text += f" It's back {resets.astimezone().strftime('%a %H:%M')}."
    stuck = next((a for a in plan.today if a.in_progress and a.provider == s.provider), None)
    if stuck is not None:
        return text + f" '{stuck.title}' was in progress: `agm continue {stuck.task_id}` moves it."
    task = plan.next_for()
    if task is not None and task.provider != s.provider:
        text += f" {task.provider_name} can start '{task.title}' now."
    return text


def _back(plan: Plan, s: ProviderSummary) -> str:
    task = plan.next_for(s.provider)
    return f"{s.name} is available again." + (f" Next: '{task.title}'." if task else "")


def news(plan: Plan, state: dict[str, Any], at: datetime) -> tuple[list[str], dict[str, Any]]:
    """What to tell the user, and the state to keep once they have been told."""
    out: list[str] = []
    full = dict(state.get("full") or {})
    for s in plan.providers:
        is_full = _full(s)
        if is_full is None or is_full == bool(full.get(s.provider)):
            continue
        out.append(_limit_hit(plan, s) if is_full else _back(plan, s))
        full[s.provider] = is_full

    seen = {
        key: when
        for key, when in (state.get("deadlines") or {}).items()
        if (t := parse_time(when)) is not None and at - t < REPEAT_AFTER
    }
    for a in plan.alerts:
        if a.level != "critical" or a.task_id is None:
            continue
        key = f"{a.task_id}:{a.kind}"
        if key not in seen:
            out.append(a.message)
        seen[key] = at.isoformat()  # still in trouble, so the 12 hours start again
    return out, {"full": full, "deadlines": seen}


def system_deliver(title: str, body: str) -> None:
    """Show one notification with the operating system's own tool, or raise."""
    if not cli_probes_enabled():
        raise OSError("notifications are switched off (AGM_DISABLE_CLI_PROBES)")
    out = _notify(title, body)
    if out.returncode != 0:
        raise OSError(out.stderr.strip() or f"notification failed (exit {out.returncode})")


deliver = system_deliver  # the desktop app sends through its tray icon instead


def _notify(title: str, body: str, preview: bool = False) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "AGM_TITLE": title, "AGM_BODY": body}
    system = platform.system()
    if system == "Windows":
        argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command", TOAST]
        env |= {"AGM_PREVIEW": "1"} if preview else {}
    elif system == "Darwin":
        script = "display notification (item 2 of argv) with title (item 1 of argv)"
        argv = ["osascript", "-e", "on run argv", "-e", script, "-e", "end run", title, body]
    else:
        argv = ["notify-send", "--app-name=Agent Manager", "--", title, body]
    return subprocess.run(
        argv,
        env=env,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=30,
        stdin=subprocess.DEVNULL,
        creationflags=NO_WINDOW,
        check=False,
    )


def check() -> list[str]:
    """Look once and notify about anything new. Returns what was sent. Never raises.

    During quiet hours nothing is read, so what is still true in the morning is sent then.
    """
    at = now()
    state = load_state()
    sent: list[str] = []
    try:
        if config_mod.load().alerts.quiet_at(at.astimezone().time()):
            return []
        sent, state = news(service.current_plan(), state, at)
        if sent:
            more = [f"and {len(sent) - MAX_LINES} more"] if len(sent) > MAX_LINES else []
            deliver("Agent Manager", "\n".join(sent[:MAX_LINES] + more))
        problem = None
    except Exception as exc:  # runs unattended: `agm alerts status` shows what went wrong
        state, sent, problem = load_state(), [], str(exc)
    with contextlib.suppress(OSError):
        store.write_json(
            paths.state_dir() / STATE_FILE,
            {**state, "checked_at": at.isoformat(), "error": problem},
        )
    return sent
