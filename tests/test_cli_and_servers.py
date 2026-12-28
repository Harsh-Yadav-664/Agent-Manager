from __future__ import annotations

import asyncio
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
from typer.testing import CliRunner

from agent_manager import paths, store, tasks
from agent_manager.cli import app, parse_when

runner = CliRunner()


def _invoke(*args: str):
    res = runner.invoke(app, list(args))
    assert res.exit_code == 0, res.output
    return res


def test_full_cli_flow():
    _invoke("init")
    _invoke("task", "add", "Write report", "-P", "college", "-p", "P0", "--due", "2099-01-01")
    _invoke("usage", "set", "claude", "--weekly", "40", "--resets", "3d")
    _invoke("usage", "set", "codex", "--weekly", "10", "--resets", "5d")
    _invoke("plan", "--quiet")
    plan = json.loads(paths.plan_json().read_text())
    assert plan["today"][0]["title"] == "Write report"
    task_id = plan["today"][0]["task_id"]
    _invoke("start", task_id)
    _invoke("done", task_id, "--note", "shipped")
    assert tasks.load()[0].status == "done"
    assert store.read_ledger()[0].task_id == task_id
    assert "Write report" not in paths.plan_md().read_text()


def test_parse_when_relative_and_weekday():
    assert parse_when("2d 3h") is not None
    assert parse_when("sat 18:00").weekday() == 5
    assert parse_when("2026-12-12T10:00").hour == 10


def test_link_repo_writes_agent_files(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".gitignore").write_text("node_modules/\n")
    _invoke("init")
    _invoke("link", str(repo), "-P", "demo")
    agents = (repo / "AGENTS.md").read_text()
    assert "agent-manager:start" in agents and "`demo`" in agents
    assert (repo / "CLAUDE.md").read_text().strip() == "@AGENTS.md"
    assert (repo / ".agent-manager" / "PLAN.md").exists()
    assert ".agent-manager/" in (repo / ".gitignore").read_text()
    _invoke("link", str(repo), "-P", "demo")  # idempotent
    assert (repo / "AGENTS.md").read_text().count("agent-manager:start") == 1


def test_hook_install_chains_existing_statusline(isolated_home):
    settings = isolated_home / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"statusLine": {"type": "command", "command": "echo mine"}}))
    _invoke("hook", "install", "claude")
    data = json.loads(settings.read_text())
    assert "agent_manager" in data["statusLine"]["command"]
    res = runner.invoke(app, ["hook", "claude-statusline"], input="{}")
    assert res.output.strip() == "mine"
    _invoke("hook", "uninstall", "claude")
    assert json.loads(settings.read_text())["statusLine"]["command"] == "echo mine"


@pytest.fixture
def dashboard_url():
    from agent_manager.dashboard import Handler

    paths.ensure_home()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def _req(url, body=None, header=True):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    req.add_header("Content-Type", "application/json")
    if header:
        req.add_header("X-AGM", "1")
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.status, json.loads(r.read() or b"null") if "json" in r.headers[
            "Content-Type"
        ] else r.read()


def test_dashboard_endpoints(dashboard_url):
    status, html = _req(dashboard_url + "/")
    assert status == 200 and b"Agent Manager" in html
    status, plan = _req(dashboard_url + "/api/tasks", {"title": "From UI", "priority": "P1"})
    assert status == 200 and any(
        a["title"] == "From UI" for a in plan["today"] + plan["this_window"]
    )
    with pytest.raises(urllib.error.HTTPError) as err:
        _req(dashboard_url + "/api/refresh", {}, header=False)
    assert err.value.code == 403


def test_mcp_server_tools():
    from agent_manager import mcp_server

    tools = asyncio.run(mcp_server.server.list_tools())
    names = {t.name for t in tools}
    assert {"get_plan", "get_budget", "get_next_task", "report_progress", "add_task"} <= names
    added = mcp_server.add_task(title="via mcp", priority="P0", deadline="2099-01-01")
    nxt = mcp_server.get_next_task(agent=mcp_server._plan().today[0].provider)
    assert nxt["task"]["task_id"] == added["id"]
    out = mcp_server.report_progress(task_id=added["id"], status="done")
    assert out["task"]["status"] == "done"


def test_windows_task_xml_catches_up_and_runs_on_battery():
    import xml.etree.ElementTree as ET

    from agent_manager.integrations import windows_task_xml

    xml = windows_task_xml(9, 5)
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    root = ET.fromstring(xml.replace('encoding="UTF-16"', ""))
    s = root.find("t:Settings", ns)
    assert s.find("t:StartWhenAvailable", ns).text == "true"
    assert s.find("t:DisallowStartIfOnBatteries", ns).text == "false"
    assert root.find(".//t:StartBoundary", ns).text.endswith("T09:05:00")


# ------------------------------------------------------------------ schedule health (R07)

STATUS = {
    "state": "Ready",
    "result": 0,
    "missed": 0,
    "last": "2026-12-08T08:24:00.0000000Z",
    "next": "2026-12-09T03:30:00.0000000Z",
}


@pytest.mark.parametrize(
    ("change", "state", "says"),
    [
        ({}, "ok", "is on"),
        ({"state": "Running", "result": 267009}, "ok", "is on"),
        ({"state": "Disabled", "missed": 20}, "disabled", "turned off"),
        ({"result": 1}, "failing", "code 1"),
        ({"missed": 3}, "failing", "missed 3"),
        ({"error": "ObjectNotFound", "message": "no such task"}, "missing", "No daily refresh"),
        ({"error": "PermissionDenied", "message": "Access denied"}, "unknown", "Access denied"),
    ],
)
def test_windows_schedule_states(change, state, says):
    from agent_manager.integrations import parse_windows_status

    health = parse_windows_status({**STATUS, **change})
    assert health.state == state and says in health.message


def test_schedule_that_never_ran_has_no_last_run():
    from agent_manager.integrations import parse_windows_status

    old = {**STATUS, "result": 267011, "last": "1999-11-30T00:00:00Z"}
    assert parse_windows_status(old).last_run is None


@pytest.mark.parametrize(
    ("code", "stdout", "stderr", "state"),
    [
        (0, "0 9 * * * agm plan --quiet  # AgentManagerDailyPlan\n", "", "ok"),
        (0, "# 0 9 * * * agm plan --quiet  # AgentManagerDailyPlan\n", "", "disabled"),
        (1, "", "no crontab for me", "missing"),
        (1, "", "you are not allowed to use this program", "unknown"),
    ],
)
def test_crontab_schedule_states(code, stdout, stderr, state):
    import subprocess

    from agent_manager.integrations import parse_crontab

    assert parse_crontab(subprocess.CompletedProcess([], code, stdout, stderr)).state == state


def test_only_an_explicit_request_enables_the_schedule(monkeypatch, dashboard_url):
    import subprocess

    from agent_manager import integrations

    calls, task = [], {**STATUS, "state": "Disabled"}

    def scheduler(argv):
        calls.append(argv[0])
        if argv[0] == "schtasks":
            assert argv[1:] == ["/Change", "/TN", "AgentManagerDailyPlan", "/ENABLE"]
            task["state"] = "Ready"
        return subprocess.CompletedProcess(argv, 0, json.dumps(task), "")

    monkeypatch.setattr(integrations.platform, "system", lambda: "Windows")
    monkeypatch.setattr(integrations, "_run_scheduler", scheduler)
    assert "agm schedule enable" in _invoke("schedule", "status").output
    assert _req(dashboard_url + "/api/health")[1]["schedule"]["state"] == "disabled"
    _invoke("plan", "--quiet")
    assert "schtasks" not in calls
    assert _req(dashboard_url + "/api/schedule/enable", {})[1]["state"] == "ok"
    assert calls.count("schtasks") == 1


def test_unreadable_scheduler_is_reported_not_raised():
    res = _invoke("schedule", "status")  # conftest closes the door to the real scheduler
    assert "can't be read" in res.output


def test_scheduled_and_manual_refreshes_are_recorded_apart(monkeypatch):
    from agent_manager import service

    _invoke("plan", "--quiet")  # no provider is readable in tests
    log = store.read_json(paths.refresh_log())
    assert "no live reading" in log["schedule"]["last_error"] and "manual" not in log
    assert log["schedule"]["last_success"]  # the plan itself was published

    paths.tasks_file().write_text("tasks: [oops: {", encoding="utf-8")
    with pytest.raises(service.PlanUnavailable):
        service.refresh_plan()
    assert "can't build a plan" in store.read_json(paths.refresh_log())["manual"]["last_error"]


def test_mcp_config_keeps_toml_header():
    res = _invoke("mcp", "config")
    assert "[mcp_servers.agent-manager]" in res.output
    assert '"mcpServers"' in res.output


# ------------------------------------------------------------------ quick ask / launcher


def _usage_cache(**used):
    from datetime import timedelta

    from agent_manager.models import ProviderUsage, Quality, Window, now

    store.save_usage(
        [
            ProviderUsage(
                provider=name,
                quality=Quality.EXACT,
                source="test",
                windows=[
                    Window(
                        name="weekly",
                        used=u,
                        resets_at=now() + timedelta(days=3),
                        length_seconds=7 * 86400,
                    )
                ],
            )
            for name, u in used.items()
        ]
    )


def test_route_ask_picks_agent_with_most_room(monkeypatch):
    from agent_manager import launcher, service

    _usage_cache(claude=0.8, codex=0.1, antigravity=0.5)
    monkeypatch.setattr(launcher, "find_binary", lambda agent: f"C:/bin/{agent}.exe")
    r = service.route_ask("summarise this error", tier="low")
    assert r["ok"] and r["agent"] == "codex" and r["installed"]
    forced = service.route_ask("x", tier="low", agent="claude")
    assert forced["agent"] == "claude"


def test_headless_commands_keep_prompt_off_the_command_line():
    from agent_manager import launcher

    argv, stdin = launcher.headless_command("claude", "claude.exe", "haiku")
    assert stdin and "plan" in argv and "haiku" in argv
    argv, stdin = launcher.headless_command("codex", "codex.exe", "low")
    assert stdin and argv[-1] == "-" and "read-only" in argv
    argv, stdin = launcher.headless_command("antigravity", "agy.exe", None)
    assert not stdin and argv[-1] == "-p" and "plan" in argv


def test_headless_refuses_prompt_args_for_shell_shims(monkeypatch):
    from agent_manager import launcher

    monkeypatch.setattr(launcher, "find_binary", lambda agent: "C:/x/agy.cmd")
    with pytest.raises(RuntimeError, match="shell script"):
        launcher.run_headless("antigravity", None, "hello & del *")
    assert launcher.interactive_command("claude", "claude.cmd", None, "hi & x") == ["claude.cmd"]


def test_run_headless_feeds_prompt_on_stdin(monkeypatch):
    from agent_manager import launcher

    seen = {}

    def fake_run(argv, **kw):
        seen.update(argv=argv, input=kw.get("input"), cwd=kw.get("cwd"))
        return launcher.subprocess.CompletedProcess(argv, 0, stdout="OK\n", stderr="")

    monkeypatch.setattr(launcher, "find_binary", lambda agent: "claude.exe")
    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    r = launcher.run_headless("claude", "haiku", "  say OK  ")
    assert r.ok and r.output == "OK"
    assert seen["input"] == "say OK" and "say OK" not in seen["argv"]
    assert seen["cwd"].name == "asks"


def test_dashboard_agent_endpoints(dashboard_url, monkeypatch):
    from agent_manager import launcher

    _usage_cache(claude=0.2, codex=0.9, antigravity=0.9)
    monkeypatch.setattr(launcher, "find_binary", lambda agent: f"{agent}.exe")
    monkeypatch.setattr(
        launcher,
        "run_headless",
        lambda agent, model, prompt: launcher.RunResult(agent, True, "done: " + prompt, 0.1, "x"),
    )
    status, route = _req(dashboard_url + "/api/route", {"prompt": "hi", "tier": "low"})
    assert status == 200 and route["agent"] == "claude"
    status, out = _req(dashboard_url + "/api/ask", {"prompt": "hi", "agent": "claude"})
    assert out["output"] == "done: hi"
    with pytest.raises(urllib.error.HTTPError) as err:
        _req(dashboard_url + "/api/ask", {"prompt": "hi", "agent": "claude"}, header=False)
    assert err.value.code == 403
    with pytest.raises(urllib.error.HTTPError) as err:
        _req(dashboard_url + "/api/ask", {"prompt": "hi", "agent": "bash"})
    assert err.value.code == 400
