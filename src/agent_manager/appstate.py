"""What the app remembers about itself, and what the desktop shell can do for the page."""

from __future__ import annotations

import contextlib
import platform
import sys
from collections.abc import Callable
from typing import Any

from agent_manager import (
    __version__,
    agents,
    backup,
    integrations,
    launcher,
    paths,
    sessions,
    settings,
    store,
)
from agent_manager import config as config_mod
from agent_manager import tasks as tasks_mod
from agent_manager.models import now
from agent_manager.providers._util import cli_probes_enabled
from agent_manager.providers.help import fix, fix_added

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "AgentManager"

# Set by the desktop app: it is running, and what it can do for the page.
desktop = False
show: Callable[[], None] | None = None
quit_app: Callable[[], None] | None = None
pick_folder: Callable[[str], str | None] | None = None


def flags() -> dict[str, Any]:
    data = store.read_json(paths.state_dir() / "app.json", {})
    return data if isinstance(data, dict) else {}


def set_flags(**changes: bool) -> None:
    with store.locked():
        store.write_json(paths.state_dir() / "app.json", {**flags(), **changes})


def onboarded() -> bool:
    saved = flags().get("onboarded")
    return bool(saved) if saved is not None else paths.tasks_file().exists()


# ------------------------------------------------------------------ start with Windows


def _registry():
    if platform.system() != "Windows" or not cli_probes_enabled():
        raise OSError("starting with the computer is only available on Windows")
    import winreg

    return winreg


def autostart() -> bool:
    try:
        reg = _registry()
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return bool(reg.QueryValueEx(key, RUN_NAME)[0])
    except OSError:
        return False


def set_autostart(on: bool) -> None:
    reg = _registry()
    with reg.CreateKey(reg.HKEY_CURRENT_USER, RUN_KEY) as key:
        if on:
            command = integrations.self_command("app", "--hidden", window=True)
            reg.SetValueEx(key, RUN_NAME, 0, reg.REG_SZ, command)
        else:
            with contextlib.suppress(FileNotFoundError):
                reg.DeleteValue(key, RUN_NAME)


def forget_this_copy() -> list[str]:
    """See `integrations.forget_this_copy`."""
    with contextlib.suppress(OSError):
        reg = _registry()
        with reg.OpenKey(reg.HKEY_CURRENT_USER, RUN_KEY) as key:
            command = str(reg.QueryValueEx(key, RUN_NAME)[0])
        if integrations.self_argv(window=True)[0] in command:
            set_autostart(False)
            return ["start with Windows"]
    return []


# ------------------------------------------------------------------ for the page


def alerts_on() -> bool:
    """In the desktop app its own timer checks; without it, a scheduled task does."""
    if desktop:
        return bool(flags().get("alerts"))
    try:
        return platform.system() == "Windows" and integrations.alerts_installed()
    except OSError:
        return False


def set_alerts(on: bool) -> None:
    if desktop:
        set_flags(alerts=on)
        if platform.system() == "Windows":
            integrations.uninstall_alerts()  # one checker is enough
    elif platform.system() != "Windows":
        raise OSError("background alerts need the desktop app or Windows")
    elif on:
        integrations.install_alerts()
    else:
        integrations.uninstall_alerts()


def info() -> dict[str, Any]:
    cfg = config_mod.load()
    readings = {u.provider: u for u in store.load_usage()}
    rows = []
    for name, p in cfg.providers.items():
        u = readings.get(name)
        custom = agents.is_custom(name)
        can_open, can_ask = agents.can(name, p, "open"), agents.can(name, p, "ask")
        has_command = can_open or can_ask
        installed = has_command and launcher.find_binary(name) is not None
        errors = u.errors if u else []
        lost = custom and has_command and not installed
        if not lost and (u is None or u.confirmed(now())):
            step = None
        else:
            step = fix_added(p, errors, installed) if custom else fix(name, errors, installed)
        rows.append(
            {
                "agent": name,
                "name": p.display_name or name,
                "kind": p.kind,
                "enabled": p.enabled,
                "installed": installed,
                "custom": custom,
                "has_command": has_command,
                "can_open": can_open,
                "can_ask": can_ask,
                "can_connect": name in ("claude", "codex"),
                "connected": integrations.connected(name),
                "problems": errors,
                "fix": step,
                "manual": store.get_manual(name) is not None,
            }
        )
    return {
        "version": __version__,
        "onboarded": onboarded(),
        "desktop": desktop,
        "windows": platform.system() == "Windows",
        "installed_app": bool(getattr(sys, "frozen", False)),
        "alerts": alerts_on(),
        "autostart": autostart(),
        "watching": sessions.watching(),
        "data_folder": str(paths.home()),
        "backups": list(reversed(backup.names())),
        "agents": rows,
        "presets": {k: d.model_dump(exclude_none=True) for k, d in agents.PRESETS.items()},
        "report_command": integrations.self_command("usage", "report"),
        "config": cfg.model_dump(mode="json"),
        "mcp_config": integrations.mcp_config_snippet(),
        "mcp_command": integrations.self_command("mcp"),
    }


def finish_setup(agents: dict[str, bool]) -> None:
    """The end of the first-run screens."""
    paths.ensure_home()
    config_mod.write_default()
    if agents:
        settings.update({"providers": {k: {"enabled": bool(v)} for k, v in agents.items()}})
    if not paths.tasks_file().exists():
        tasks_mod.save([])
    set_flags(onboarded=True)
