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


def test_mcp_config_keeps_toml_header():
    res = _invoke("mcp", "config")
    assert "[mcp_servers.agent-manager]" in res.output
    assert '"mcpServers"' in res.output
