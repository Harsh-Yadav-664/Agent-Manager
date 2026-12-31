"""The app: its settings, its screens' endpoints, first run, and the desktop shell."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import urllib.error
from datetime import timedelta
from pathlib import Path

import pytest

from agent_manager import (
    alerts,
    appstate,
    backup,
    dashboard,
    desktop,
    integrations,
    paths,
    service,
    settings,
    store,
)
from agent_manager import config as config_mod
from agent_manager import tasks as tasks_mod
from agent_manager.models import ProviderUsage, Quality, Task, Window, now
from agent_manager.providers.help import fix
from agent_manager.review import review
from tests.conftest import request

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def shell(monkeypatch):
    """What the desktop app sets for its own process never leaks into another test."""
    for name in ("desktop", "show", "quit_app", "pick_folder"):
        monkeypatch.setattr(appstate, name, getattr(appstate, name))
    monkeypatch.setattr(alerts, "deliver", alerts.deliver)


@pytest.fixture
def readings():
    def save(**used):
        at = now()
        week = {"name": "weekly", "resets_at": at + timedelta(days=3), "length_seconds": 604800}
        store.save_usage(
            [
                ProviderUsage(
                    provider=k,
                    quality=Quality.EXACT,
                    source="test",
                    fetched_at=at,
                    windows=[Window(used=v, **week)],
                )
                for k, v in used.items()
            ]
        )

    return save


def refused(url, body=None):
    with pytest.raises(urllib.error.HTTPError) as err:
        request(url, body)
    return err.value.code, json.loads(err.value.read())["error"]


# ------------------------------------------------------------------ settings


def test_settings_keep_comments_and_unknown_keys():
    paths.config_file().write_text(
        "# mine\nweek:\n  reserve_pct: 10  # why\nproviders:\n  claude:\n    share_pct: 90\n"
        "    use_oauth_probe: false\n",
        encoding="utf-8",
    )
    cfg = settings.update(
        {"week": {"reserve_pct": 25}, "providers": {"claude": {"enabled": False}}}
    )
    text = paths.config_file().read_text(encoding="utf-8")
    assert "# mine" in text and "# why" in text and "use_oauth_probe: false" in text
    assert cfg.week.reserve_pct == 25 and not cfg.providers["claude"].enabled
    assert cfg.providers["claude"].share_pct == 90


@pytest.mark.parametrize(
    "bad",
    [
        {"week": {"reserve_pct": 500}},
        {"week": {"nonsense": 1}},
        {"providers": {"claude": {"use_oauth_probe": True}}},  # stays a decision made by hand
        {"version": 9},
        {"projects": {"": {"cap_pct": 1}}},
    ],
)
def test_settings_refuse_what_is_wrong_and_write_nothing(bad):
    config_mod.write_default()
    before = paths.config_file().read_bytes()
    with pytest.raises(ValueError):
        settings.update(bad)
    assert paths.config_file().read_bytes() == before


def test_removing_a_project_removes_its_link_and_none_clears_a_setting(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    settings.update({"projects": {"app": {"cap_pct": 40}}})
    service.link_project(repo, "app")
    assert settings.update({"projects": {"app": {"cap_pct": None}}}).projects["app"].cap_pct is None
    assert config_mod.load().projects["app"].repo
    assert "app" not in settings.update({"projects": {"app": None}}).projects
    assert "app" not in config_mod.load().projects


# ------------------------------------------------------------------ endpoints


def test_page_files_and_headers(dashboard_url):
    for path, needle in (("/", b"/app.js"), ("/app.js", b"/api/state"), ("/app.css", b"#nav")):
        status, body = request(dashboard_url + path)
        assert status == 200 and needle in body
    with pytest.raises(urllib.error.HTTPError) as err:
        request(dashboard_url + "/../pyproject.toml")
    assert err.value.code == 404


def test_state_answers_at_once_and_reads_in_the_background(dashboard_url, monkeypatch):
    go = threading.Event()
    monkeypatch.setattr(service, "read_due_agents", lambda: go.wait(10))
    try:
        _, state = request(dashboard_url + "/api/state")
        assert state["refreshing"] and state["ready"] is False
        assert {"plan", "tasks", "projects"} <= set(state)
    finally:
        go.set()


def test_task_add_edit_status_delete(dashboard_url, readings):
    readings(claude=0.2)
    api = dashboard_url + "/api/task/"
    _, t = request(api + "add", {"title": " Report ", "deadline": "2099-01-02", "project": ""})
    assert (t["title"], t["project"], t["deadline"]) == ("Report", "general", "2099-01-02")
    request(api + "edit", {"id": t["id"], "deadline": None, "notes": "n", "agents": ["claude"]})
    saved = tasks_mod.load()[0]
    assert saved.deadline is None and saved.notes == "n" and saved.agents == ["claude"]
    request(api + "status", {"id": t["id"], "status": "blocked", "note": "waiting"})
    assert tasks_mod.load()[0].notes == "waiting"
    request(api + "status", {"id": t["id"], "status": "todo"})
    request(api + "delete", {"id": t["id"]})
    assert tasks_mod.load() == []
    assert refused(api + "delete", {"id": t["id"]})[0] == 404
    assert refused(api + "add", {"title": "  "}) == (400, "Give the task a title")
    code, why = refused(api + "add", {"title": "x", "size": "HUGE"})
    assert code == 400 and "size" in why and "\n" not in why


def test_manual_reading_in_and_out(dashboard_url):
    url = dashboard_url + "/api/manual"
    request(url, {"agent": "claude", "weekly_pct": "30", "weekly_resets_at": "2099-01-01T10:00"})
    saved = store.get_manual("claude")
    assert saved["weekly_pct"] == 30 and saved["weekly_resets_at"].startswith("2099-01-01T10:00")
    assert refused(url, {"agent": "claude", "weekly_pct": "130"})[0] == 400
    assert refused(url, {"agent": "claude"})[0] == 400
    assert refused(url, {"agent": "nobody", "weekly_pct": 3})[0] == 404
    request(url, {"agent": "claude", "clear": True})
    assert store.get_manual("claude") is None


def test_app_info_backup_and_restore(dashboard_url):
    tasks_mod.add(Task(title="Keep me"))
    _, made = request(dashboard_url + "/api/backup", {})
    tasks_mod.save([])
    _, info = request(dashboard_url + "/api/app")
    assert made["name"] in info["backups"] and made["name"] in backup.names()
    request(dashboard_url + "/api/restore", {"name": made["name"]})
    assert [t.title for t in tasks_mod.load()] == ["Keep me"]
    assert refused(dashboard_url + "/api/restore", {"name": "../../etc"})[0] in (400, 404)


def test_first_run_is_asked_once(dashboard_url):
    assert not appstate.onboarded()
    request(dashboard_url + "/api/setup", {"agents": {"codex": False}})
    assert appstate.onboarded() and not config_mod.load().providers["codex"].enabled


def test_someone_who_already_has_tasks_is_not_set_up_again():
    tasks_mod.save([])
    assert appstate.onboarded()


def test_shell_only_actions_are_refused_in_a_browser(dashboard_url):
    for action in ("show", "quit", "pick-folder"):
        assert "desktop app" in refused(f"{dashboard_url}/api/{action}", {})[1]


# ------------------------------------------------------------------ why there is no reading


def test_the_way_out_names_the_real_problem():
    data = json.loads((FIXTURES / "agy_usage_not_eligible.json").read_text(encoding="utf-8"))
    from agent_manager.providers.antigravity import _agy_error

    said = [f"agy /usage: Antigravity says: {_agy_error(data)}"]
    assert "verify your account" in fix("antigravity", said, True)
    unknown = ["claude /usage: claude /usage output had no usage lines"]
    assert "Update Agent Manager" in fix("claude", unknown, True)
    assert fix("codex", [], False).startswith("Install Codex")
    assert "ANTHROPIC_ADMIN_KEY" in fix("anthropic-api", [], False)


# ------------------------------------------------------------------ review


def test_review_counts_finished_stuck_and_shares(readings):
    readings(claude=0.2)
    done = Task(title="A", project="app")
    late = Task(title="Old", deadline=(now() - timedelta(days=2)).date())
    for t in (done, late):
        tasks_mod.add(t)
    service.build_plan(refresh=False)
    service.start_task(done.id)
    service.finish_task(done.id, status="done")
    r = review()
    assert [t["title"] for t in r["finished"]] == ["A"] and not r["finished"][0]["late"]
    assert [t["why"] for t in r["stuck"]] == ["Overdue"]
    assert r["agents"][0]["projects"][0]["project"] == "app" and r["recorded"] == 1
    assert review(at=now() + timedelta(days=30))["finished"] == []


# ------------------------------------------------------------------ connecting agents, and undoing it


@pytest.fixture
def agent_cli(monkeypatch):
    calls = []

    def run(argv):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(integrations, "_run_agent", run)
    return calls


def test_connect_uses_the_agents_own_command(isolated_home, agent_cli):
    integrations.connect("claude")
    assert agent_cli == [
        ["/fake/claude", "mcp", "add", "--scope", "user", "agent-manager", "--"]
        + integrations.self_argv("mcp")
    ]
    hook = json.loads((isolated_home / ".claude" / "settings.json").read_text(encoding="utf-8"))
    assert integrations.HOOK_MARK in hook["statusLine"]["command"]
    with pytest.raises(ValueError):
        integrations.connect("antigravity")


def test_uninstall_only_undoes_its_own_setup(isolated_home, agent_cli):
    settings_file = isolated_home / ".claude" / "settings.json"
    mcp = isolated_home / ".claude.json"
    other = {"mcpServers": {"agent-manager": {"command": "D:/src/.venv/agm.exe"}}}
    mcp.write_text(json.dumps(other), encoding="utf-8")
    theirs = {"statusLine": {"command": '"D:/src/python.exe" -m agent_manager hook x'}}
    settings_file.parent.mkdir()
    settings_file.write_text(json.dumps(theirs), encoding="utf-8")
    assert integrations.forget_this_copy() == [] and agent_cli == []
    assert json.loads(settings_file.read_text(encoding="utf-8")) == theirs

    integrations.install_claude_hook()
    mine = {"mcpServers": {"agent-manager": {"command": integrations.self_argv()[0]}}}
    mcp.write_text(json.dumps(mine), encoding="utf-8")
    assert len(integrations.forget_this_copy()) == 2
    assert agent_cli[0][1:3] == ["mcp", "remove"]
    # The status line that was there before ours is back.
    assert json.loads(settings_file.read_text(encoding="utf-8")) == theirs


def test_codex_connection_is_read_from_its_toml(isolated_home):
    f = isolated_home / ".codex" / "config.toml"
    f.parent.mkdir()
    f.write_text('[mcp_servers.other]\ncommand = "x"\n', encoding="utf-8")
    assert not integrations.connected("codex")
    f.write_text(
        '[mcp_servers.agent-manager]\ncommand = "C:\\\\A\\\\agm.exe"\nargs = ["mcp"]\n',
        encoding="utf-8",
    )
    assert integrations._mcp_command("codex") == "C:\\A\\agm.exe"


def test_the_installed_app_runs_itself_and_not_python(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "AgentManager.exe"))
    assert integrations.self_argv("mcp") == [str(tmp_path / "agm.exe"), "mcp"]
    assert integrations.self_argv("app", window=True)[0] == str(tmp_path / "AgentManager.exe")
    assert "agm.exe" in integrations.mcp_config_snippet()


# ------------------------------------------------------------------ the desktop shell


def test_only_one_app_runs():
    first, second = desktop.OnlyOne(), desktop.OnlyOne()
    assert first.take() and not second.take()
    first.release()
    assert second.take()
    second.release()


def test_app_without_a_window_opens_the_browser_and_can_be_stopped(monkeypatch):
    """No WebView2 or no display: the same screens in a browser, one copy, closed by --stop."""
    opened = []
    monkeypatch.setattr(desktop.webbrowser, "open", opened.append)
    monkeypatch.setattr(desktop, "has_webview2", lambda: False)
    monkeypatch.setattr(desktop.App, "_start_tray", lambda self: None)
    code = []
    t = threading.Thread(target=lambda: code.append(desktop.run()))
    t.start()
    try:
        assert desktop.show_running()
        assert desktop.run() == 0  # a second start only shows the first
        assert t.is_alive() and len(opened) == 3 and len(set(opened)) == 1
    finally:
        assert desktop.stop_running()
        t.join(10)
    assert code == [0] and not desktop._port_file().exists()


def test_closing_hides_only_when_there_is_a_tray(monkeypatch):
    app = desktop.App()
    hidden = threading.Event()
    monkeypatch.setattr(app, "_hide", hidden.set)
    app.tray = object()
    assert app._closing() is False and hidden.wait(5) and not app.stopping.is_set()
    app.stopping.set()
    assert app._closing() is True  # quitting from the tray really closes it
    app = desktop.App()
    assert app._closing() is True and app.stopping.is_set()
    app = desktop.App()
    app.tray = object()
    monkeypatch.setattr(desktop, "_signing_out", lambda: True)
    assert app._closing() is True  # never holds up a shutdown


def test_tray_text_and_alert_text(readings):
    readings(claude=0.46)
    text = desktop.glance(service.build_plan(refresh=False))
    assert "Claude 54% left" in text and len(text) <= 127
    assert desktop.glance(None) == desktop.NAME
    said = "Claude hit its limit. 'X' was in progress: `agm continue ab12` moves it."
    assert desktop.for_app(said).endswith("Open Agent Manager to move it.")


def test_alerts_in_the_app_use_its_own_timer(monkeypatch):
    monkeypatch.setattr(appstate, "desktop", True)
    monkeypatch.setattr(integrations, "uninstall_alerts", lambda: True)
    appstate.set_alerts(True)
    assert appstate.alerts_on() and store.read_json(paths.state_dir() / "app.json")["alerts"]
    appstate.set_alerts(False)
    assert not appstate.alerts_on()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows registry")
def test_start_with_windows_on_and_off(monkeypatch):
    monkeypatch.setattr(appstate, "cli_probes_enabled", lambda: True)
    monkeypatch.setattr(appstate, "RUN_NAME", "AgentManagerTest")
    try:
        appstate.set_autostart(True)
        assert appstate.autostart()
        assert appstate.forget_this_copy() == ["start with Windows"]
        assert not appstate.autostart()
    finally:
        appstate.set_autostart(False)


def test_dashboard_server_is_local_only():
    httpd = dashboard.start_server()
    try:
        assert httpd.server_address[0] == "127.0.0.1"
    finally:
        httpd.server_close()


def test_an_update_ends_only_programs_from_its_own_folder(monkeypatch, tmp_path):
    import psutil

    ended = []

    class Fake:
        def __init__(self, pid, exe):
            self.pid, self._exe = pid, exe

        def exe(self):
            if self._exe is None:
                raise psutil.AccessDenied(self.pid)
            return str(self._exe)

        def terminate(self):
            if self.pid == 4:
                raise psutil.AccessDenied(self.pid)  # just ending
            ended.append(self.pid)

    app = tmp_path / "app"
    app.mkdir()
    running = [
        Fake(4, app / "AgentManager.exe"),
        Fake(1, app / "agm.exe"),
        Fake(2, tmp_path / "claude.exe"),
        Fake(3, None),
    ]
    monkeypatch.setattr(psutil, "process_iter", lambda: running)
    monkeypatch.setattr(desktop, "_still_running", lambda procs, wait: procs)
    monkeypatch.setattr(sys, "executable", str(app / "agm.exe"))
    assert desktop.end_other_copies() == 0  # run from source: touches nothing
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert desktop.end_other_copies() == 2 and ended == [1]
