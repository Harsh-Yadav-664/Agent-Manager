"""Sessions that wait for the user: only what is still true is shown, and told once."""

from __future__ import annotations

import io
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from agent_manager import cli, integrations, paths, sessions, settings
from agent_manager import tasks as tasks_mod
from agent_manager.models import Task, now
from tests.conftest import request

T0 = now()


def send(name, after=0, sid="s1", **fields):
    at = T0 + timedelta(seconds=after)
    event = {"session_id": sid, "hook_event_name": name, "cwd": "/work/shop", **fields}
    sessions.record(event, at)


def ask(after=0, **fields):
    send(
        "Notification",
        after,
        notification_type="permission_prompt",
        message="Claude needs your permission to use Bash",
        **fields,
    )


def states(after=0):
    return [(s["id"], s["state"]) for s in sessions.current(T0 + timedelta(seconds=after))]


def news(after):
    return sessions.news(T0 + timedelta(seconds=after))


def test_a_long_silent_task_is_working_and_never_news():
    send("UserPromptSubmit")
    assert states(7200) == [("s1", "working")] and news(7200) == []


def test_a_repeated_question_is_told_once():
    send("UserPromptSubmit")
    ask(10)
    assert news(20) == []  # whoever is watching answers sooner
    assert news(60) == ["Claude in shop: needs your permission."]
    assert news(70) == []
    ask(80)
    assert len(news(200)) == 1  # asked again: a new question


def test_a_question_answered_elsewhere_disappears(tmp_path):
    log = tmp_path / "t.jsonl"
    log.write_text("{}", encoding="utf-8")
    os.utime(log, (T0.timestamp(), T0.timestamp()))
    ask(10, transcript_path=str(log))
    assert states(11) == [("s1", "asking")]
    os.utime(log, (T0.timestamp() + 30, T0.timestamp() + 30))  # the conversation went on
    assert states(60) == [("s1", "working")] and news(90) == []


def test_limit_finish_and_end():
    send("UserPromptSubmit")
    send("StopFailure", 5, error="rate_limit")
    (s,) = sessions.current(T0)
    assert s["state"] == "stopped" and s["limit"] and s["what"] == "Stopped by its limit"
    send("UserPromptSubmit", 10)
    send("Stop", 20)
    assert news(100) == []  # a short turn is not news
    send("UserPromptSubmit", 200)
    send("Stop", 200 + 600)
    assert news(900) == ["Claude in shop: finished after 10 min."]
    send("SessionEnd", 1000)
    send("Stop", 1001)  # arrived late
    assert states(1002) == []


def test_restart_does_not_replay_and_old_sessions_are_dropped():
    ask()
    assert news(2 * 3600) == []  # shown, but no longer news
    assert states(2 * 3600) == [("s1", "asking")]
    assert states(25 * 3600) == [] and not list((paths.state_dir() / "sessions").glob("*"))


def test_dismissed_until_it_says_something_new():
    ask()
    sessions.dismiss("s1")
    assert states() == []
    ask(50)
    assert states(51) == [("s1", "asking")]
    with pytest.raises(KeyError):
        sessions.dismiss("nope")


def test_nothing_private_is_kept_and_odd_events_are_ignored():
    send("UserPromptSubmit", prompt="my secret")
    send("Stop", 5, last_assistant_message="my secret")
    text = (paths.state_dir() / "sessions" / "s1.json").read_text(encoding="utf-8")
    assert "secret" not in text
    send("Stop", sid="../../evil")
    send("PreToolUse", sid="s2")
    send("Stop", sid="s3", agent_id="sub")  # a subagent, not the session
    send("Notification", sid="s4", notification_type="auth_success")
    sessions.record({})
    assert states(6) == [("s1", "finished")]


def test_a_session_in_a_linked_folder_names_its_task(tmp_path):
    (tmp_path / "shop" / "src").mkdir(parents=True)
    settings.update({"projects": {"Shop": {"cap_pct": 50}}})
    from agent_manager import service

    service.link_project(tmp_path / "shop", "Shop")
    t = Task(title="Fix cart", project="Shop", status="doing", agent="claude")
    tasks_mod.add(t)
    ask(cwd=str(tmp_path / "shop" / "src"))
    (s,) = sessions.current(T0)
    assert s["place"] == "Shop" and s["task_id"] == t.id
    tasks_mod.add(Task(title="Other", project="Shop", status="doing", agent="claude"))
    assert sessions.current(T0)[0]["task_id"] is None


def test_hooks_are_added_beside_others_and_removed_cleanly(isolated_home):
    f = isolated_home / ".claude" / "settings.json"
    f.parent.mkdir()
    theirs = {
        "model": "opus",
        "hooks": {
            "Stop": [{"hooks": [{"type": "command", "command": "beep"}]}],
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "x"}]}],
        },
    }
    f.write_text(json.dumps(theirs), encoding="utf-8")
    sessions.watch(True)
    sessions.watch(True)  # twice changes nothing
    saved = json.loads(f.read_text(encoding="utf-8"))
    assert sessions.watching() and len(saved["hooks"]["Stop"]) == 2
    ours = saved["hooks"]["Notification"][0]["hooks"][0]
    assert ours["async"] is True and ours["args"][-1] == "claude-event"
    assert [ours["command"], *ours["args"]] == integrations.self_argv("hook", "claude-event")
    assert sessions.forget_this_copy() and not sessions.watching()
    assert json.loads(f.read_text(encoding="utf-8")) == theirs


@pytest.mark.parametrize("change", [lambda: sessions.watch(True), integrations.install_claude_hook])
def test_unreadable_claude_settings_are_left_alone(isolated_home, change):
    f = isolated_home / ".claude" / "settings.json"
    f.parent.mkdir()
    f.write_text('{"model": "opus", // mine\n}', encoding="utf-8")
    with pytest.raises(ValueError, match="left alone"):
        change()
    assert "// mine" in f.read_text(encoding="utf-8")


def test_the_hook_command_reads_stdin_and_never_fails(monkeypatch):
    for raw in (b"", b"[1]", b"{bad", json.dumps({"session_id": "s9"}).encode()):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
        cli.hook_claude_event()
    event = {"session_id": "s9", "hook_event_name": "Stop", "cwd": "C:\\code\\बाज़ार"}
    raw = json.dumps(event, ensure_ascii=False).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    cli.hook_claude_event()
    assert sessions.current()[0]["place"] == "बाज़ार"


def test_sessions_on_the_page(dashboard_url):
    ask()
    _, state = request(dashboard_url + "/api/state")
    assert state["sessions"][0]["state"] == "asking"
    request(dashboard_url + "/api/session/dismiss", {"id": "s1"})
    _, state = request(dashboard_url + "/api/state")
    assert state["sessions"] == []
    request(dashboard_url + "/api/app", {"watching": True})
    _, app = request(dashboard_url + "/api/app")
    assert app["watching"]


def test_real_events_of_claude_code_2_1_358():
    """Captured from `claude -p hi` with a key that doesn't work."""
    f = Path(__file__).parent / "fixtures" / "claude_hook_events_2_1_358.json"
    seen = []
    for i, event in enumerate(json.loads(f.read_text(encoding="utf-8"))):
        at = T0 + timedelta(seconds=i)
        sessions.record(event, at)
        seen.append([(s["state"], s["what"], s["place"]) for s in sessions.current(at)])
    assert seen == [
        [("open", "", "shop")],
        [("working", "", "shop")],
        [("stopped", "Stopped: sign in again", "shop")],
        [],
    ]


def test_a_question_without_a_transcript_stays_a_question(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # a folder changed after the question
    os.utime(tmp_path, (T0.timestamp() + 90, T0.timestamp() + 90))
    ask()
    assert states(100) == [("s1", "asking")]
