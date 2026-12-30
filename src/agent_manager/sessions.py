"""Which Claude Code sessions are waiting for the user, from the events Claude Code sends its hooks.

Off until the user turns it on. Only the kind of event, the folder and Claude Code's own short
notice are kept, never a prompt or an answer. Silence proves nothing: a session that has sent
nothing for a day is dropped, not called finished.
"""

from __future__ import annotations

import contextlib
import re
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from agent_manager import config as config_mod
from agent_manager import integrations, paths, store
from agent_manager import tasks as tasks_mod
from agent_manager.models import now
from agent_manager.providers._util import parse_time

MARK = "claude-event"  # `agm hook claude-event`
EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "Notification",
    "Stop",
    "StopFailure",
    "SessionEnd",
)
ASKING = {
    "permission_prompt": "Needs your permission",
    "agent_needs_input": "Has a question for you",
    "elicitation_dialog": "Has a question for you",
    "elicitation_url_dialog": "Has a question for you",
}
STOPPED = {
    "rate_limit": "Stopped by its limit",
    "billing_error": "Stopped by a billing problem",
    "authentication_failed": "Stopped: sign in again",
}
KEEP_FOR = timedelta(hours=24)
LATE = timedelta(seconds=30)  # events run in the background and may arrive after a session ended
SETTLE = timedelta(seconds=45)  # people who are watching answer sooner, and need no notification
LONG_TURN = timedelta(minutes=5)  # a finished turn is news only when it took a while


def _folder() -> Path:
    return paths.state_dir() / "sessions"


# ------------------------------------------------------------------ events


def record(event: dict[str, Any], at: datetime | None = None) -> None:
    """One hook event from Claude Code. Anything unexpected is ignored."""
    at = at or now()
    sid = str(event.get("session_id") or "")
    name = event.get("hook_event_name")
    if not re.fullmatch(r"[\w-]{1,100}", sid) or name not in EVENTS or event.get("agent_id"):
        return
    path = _folder() / f"{sid}.json"
    old = store.read_json(path, {})
    old = old if isinstance(old, dict) else {}
    since = parse_time(old.get("at"))
    if old.get("state") == "ended" and since and at - since < LATE and name != "SessionStart":
        return
    new: dict[str, Any] = {
        "id": sid,
        "folder": str(event.get("cwd") or old.get("folder") or ""),
        "transcript": str(event.get("transcript_path") or old.get("transcript") or ""),
        "turn_started": old.get("turn_started"),
        "at": at.isoformat(),
        "what": "",
    }
    if name == "SessionStart":
        if event.get("source") == "compact":  # in the middle of a turn
            return
        new["state"] = "open"
    elif name == "UserPromptSubmit":
        new |= {"state": "working", "turn_started": at.isoformat()}
    elif name == "Stop":
        new["state"] = "finished"
    elif name == "StopFailure":
        why = next((v for v in event.values() if isinstance(v, str) and v in STOPPED), "")
        new |= {"state": "stopped", "what": STOPPED.get(why, "Stopped by an error")}
        new["limit"] = why == "rate_limit"
    elif name == "SessionEnd":
        new["state"] = "ended"
    else:
        kind = event.get("notification_type")
        if kind not in ASKING:
            return  # idle_prompt and the like: Stop has already said so
        detail = " ".join(str(event.get("message") or "").split())[:200]
        new |= {"state": "asking", "what": ASKING[kind], "detail": detail}
    store.write_json(path, new)


# ------------------------------------------------------------------ what is waiting


def _moved_on(s: dict[str, Any], since: datetime) -> bool:
    """A question was answered if the conversation has gone on since: no event says so."""
    if not s.get("transcript"):
        return False
    with contextlib.suppress(OSError, ValueError):
        changed = Path(s["transcript"]).stat().st_mtime
        return changed > since.timestamp() + 2
    return False


def _within(folder: str, parent: str | None) -> bool:
    if not folder or not parent:
        return False
    with contextlib.suppress(OSError, ValueError):
        return Path(folder).resolve().is_relative_to(Path(parent).resolve())
    return False


def current(at: datetime | None = None) -> list[dict[str, Any]]:
    """Sessions heard from in the last day, those that need the user first."""
    at = at or now()
    projects = config_mod.load().projects
    doing = [t for t in tasks_mod.load() if t.status == "doing" and t.agent == "claude"]
    out = []
    for path in sorted(_folder().glob("*.json")):
        s = store.read_json(path)
        since = parse_time(s.get("at")) if isinstance(s, dict) else None
        if since is None or at - since > KEEP_FOR:
            path.unlink(missing_ok=True)
            continue
        state = s.get("state")
        if state == "ended" or s.get("dismissed"):
            continue
        if state == "asking" and _moved_on(s, since):
            state, s["what"], s["detail"] = "working", "", ""
        folder = s.get("folder") or ""
        project = next((n for n, p in projects.items() if _within(folder, p.repo)), None)
        mine = [t for t in doing if project and t.project == project]
        started = parse_time(s.get("turn_started"))
        out.append(
            {
                "id": s["id"],
                "agent": "claude",
                "state": state,
                "what": s.get("what") or "",
                "detail": s.get("detail") or "",
                "limit": bool(s.get("limit")),
                "folder": folder,
                "place": project or Path(folder.replace("\\", "/")).name or "a session",
                # Two tasks in one folder: which one it is can't be told, so none is named.
                "task_id": mine[0].id if len(mine) == 1 else None,
                "at": since,
                "took": (since - started).total_seconds() if started else None,
                "told": bool(s.get("told")),
            }
        )
    order = {"asking": 0, "stopped": 1, "finished": 2, "working": 3, "open": 4}
    return sorted(out, key=lambda s: (order.get(s["state"], 9), s["at"]))


def _mark(sid: str, at: datetime, **flags: bool) -> None:
    """Set a flag unless the session has said something new since `at`."""
    path = _folder() / f"{sid}.json"
    s = store.read_json(path)
    if isinstance(s, dict) and parse_time(s.get("at")) == at:
        store.write_json(path, {**s, **flags})


def dismiss(sid: str) -> None:
    """Hide it until it says something new."""
    for s in current():
        if s["id"] == sid:
            _mark(sid, s["at"], dismissed=True)
            return
    raise KeyError("That session is already gone")


def news(at: datetime | None = None) -> list[str]:
    """Lines for one notification. Each event is told once, and only if it is still waiting."""
    at = at or now()
    lines = []
    for s in current(at):
        waiting = s["state"] in ("asking", "stopped") or (
            s["state"] == "finished" and (s["took"] or 0) >= LONG_TURN.total_seconds()
        )
        if not waiting or s["told"] or at - s["at"] < SETTLE:
            continue
        _mark(s["id"], s["at"], told=True)
        if at - s["at"] > timedelta(hours=1):
            continue  # from before the app was started: shown there, but no longer news
        what = s["what"] or f"Finished after {s['took'] / 60:.0f} min"
        lines.append(f"Claude in {s['place']}: {what[0].lower()}{what[1:]}.")
    return lines


# ------------------------------------------------------------------ turning it on and off


def _is_ours(handler: Any) -> bool:
    return isinstance(handler, dict) and MARK in str([handler.get("command"), handler.get("args")])


def _without_ours(hooks: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            out[event] = groups
            continue
        kept = []
        for g in groups:
            handlers = g.get("hooks") if isinstance(g, dict) else None
            if not isinstance(handlers, list) or not any(map(_is_ours, handlers)):
                kept.append(g)
            elif rest := [h for h in handlers if not _is_ours(h)]:
                kept.append({**g, "hooks": rest})
        if kept or not groups:
            out[event] = kept
    return out


def watching() -> bool:
    hooks = (store.read_json(integrations._settings_path(), {}) or {}).get("hooks")
    return isinstance(hooks, dict) and hooks != _without_ours(hooks)


def watch(on: bool) -> None:
    """Add or remove our hooks in Claude Code's settings. Everyone else's stay as they are."""
    path = integrations._settings_path()
    settings = integrations.read_claude_settings()
    before = settings.get("hooks") or {}
    if not isinstance(before, dict):
        raise ValueError(f"the hooks in {path} are not in a form Agent Manager knows")
    hooks = _without_ours(before)
    if on:
        command, *args = integrations.self_argv("hook", MARK)
        # Started directly, without a shell, and in the background: it can't slow or block Claude.
        ours = {"type": "command", "command": command, "args": args, "async": True, "timeout": 30}
        for event in EVENTS:
            hooks[event] = [*(hooks.get(event) or []), {"hooks": [ours]}]
    if hooks == before:
        return
    if path.exists():
        shutil.copy2(path, path.with_suffix(".json.agm-backup"))
    settings["hooks"] = hooks
    if not hooks:
        del settings["hooks"]
    store.write_json(path, settings)
    if not on:
        shutil.rmtree(_folder(), ignore_errors=True)


def forget_this_copy() -> list[str]:
    """See `integrations.forget_this_copy`."""
    with contextlib.suppress(OSError, ValueError, AttributeError, TypeError):
        hooks = (store.read_json(integrations._settings_path(), {}) or {}).get("hooks") or {}
        commands = {
            h.get("command")
            for groups in hooks.values()
            for g in groups
            for h in g.get("hooks", [])
            if _is_ours(h)
        }
        if commands == {integrations.self_argv()[0]}:
            watch(False)
            return ["Claude Code session alerts"]
    return []
