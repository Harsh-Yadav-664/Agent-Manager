"""Agents people add themselves: commands, usage, sharing and planning."""

from __future__ import annotations

import json
import sys
import urllib.error
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from agent_manager import agents, collector, launcher, mcp_server, paths, service, store
from agent_manager import config as config_mod
from agent_manager import tasks as tasks_mod
from agent_manager.agents import Definition
from agent_manager.cli import app
from agent_manager.config import ProviderConfig
from agent_manager.models import Quality, Task, now
from agent_manager.planner import make_plan
from agent_manager.providers import custom
from tests.conftest import NOW, make_config, request, sub_usage

REAL_FIND = launcher.find_binary
SAMPLE = (Path(__file__).parent / "fixtures" / "usage_report.json").read_text(encoding="utf-8")
PY = f'"{sys.executable}"'


@pytest.fixture
def home(monkeypatch):
    paths.ensure_home()
    config_mod.write_default()
    monkeypatch.setattr(launcher, "find_binary", REAL_FIND)
    service_cfg = {n: {"enabled": False} for n in ("claude", "codex", "antigravity")}
    from agent_manager import settings

    settings.update({"providers": service_cfg})
    return paths.home()


def script(tmp_path, body: str) -> str:
    f = tmp_path / "a tool.py"
    f.write_text(body, encoding="utf-8")
    return f'{PY} "{f}"'


# ------------------------------------------------------------------ commands


def test_windows_paths_and_quotes_survive_splitting():
    assert agents.split(r'"C:\Program Files\x\t.exe" --a=b "c d"') == [
        r"C:\Program Files\x\t.exe",
        "--a=b",
        "c d",
    ]
    assert agents.split(r"C:\O\x.exe 'a b'") == [r"C:\O\x.exe", "a b"]
    with pytest.raises(ValueError, match="quote"):
        agents.split('tool "oops')


@pytest.mark.parametrize(
    ("model", "prompt", "expected"),
    [
        ("big", "hi; rm -rf /", ["t", "--model", "big", "-i", "hi; rm -rf /"]),
        (None, "hi", ["t", "-i", "hi"]),
        ("big", None, ["t", "--model", "big"]),
    ],
)
def test_missing_values_drop_their_option(model, prompt, expected):
    assert agents.fill("open", "t --model {model} -i {prompt}", model, prompt) == expected


def test_a_prompt_can_not_become_an_option_or_code():
    assert agents.fill("open", "t {prompt}", prompt="--yolo") == ["t", " --yolo"]
    assert agents.fill("open", "t --p={prompt}", prompt="--yolo") == ["t", "--p=--yolo"]
    # Text inside a value is never filled in a second time.
    assert agents.fill("open", "t {prompt}", "m", "say {model}") == ["t", "say {model}"]
    for bad in (
        "cmd /c {prompt}",
        r"C:\Windows\System32\cmd.exe /c {prompt}",
        "bash -c {prompt}",
        'python -c "print({prompt})"',
        "{prompt}",
        "t {secret}",
    ):
        with pytest.raises(ValueError):
            agents.check("open", bad)
    with pytest.raises(ValueError):
        agents.check("usage", "t {prompt}")


def test_a_model_the_command_can_not_do_without():
    with pytest.raises(ValueError, match="model"):
        agents.fill("open", "ollama run {model}")
    with pytest.raises(ValidationError):
        Definition(name="x", open="ollama run {model}")


def test_presets_are_valid_and_can_be_shared():
    for key, preset in agents.PRESETS.items():
        assert agents.is_custom(key)
        text = json.dumps(preset.model_dump(exclude_none=True))
        assert agents.parse_shared(text) == preset


# ------------------------------------------------------------------ add, change, share, remove


def test_adding_keeps_the_users_comments(home):
    before = paths.config_file().read_text(encoding="utf-8")
    name = agents.save(Definition(name="My Tool", open="my-tool {prompt}", models={"low": "tiny"}))
    text = paths.config_file().read_text(encoding="utf-8")
    assert name == "my-tool"
    assert [c for c in before.splitlines() if c.startswith("#")] == [
        c for c in text.splitlines() if c.startswith("#")
    ]
    cfg = config_mod.load().providers[name]
    assert (cfg.display_name, cfg.open, cfg.enabled) == ("My Tool", "my-tool {prompt}", True)

    agents.save(Definition(name="Renamed"), name)
    cfg = config_mod.load().providers[name]
    assert (cfg.display_name, cfg.open, cfg.models) == ("Renamed", None, {})


def test_names_that_are_taken_or_not_latin(home):
    for taken in ("Codex", "claude", "Claude (Code + chat)"):
        with pytest.raises(ValueError, match="already"):
            agents.save(Definition(name=taken))
    assert agents.save(Definition(name="मेरा टूल")) == "agent"
    assert agents.save(Definition(name="另一个")) == "agent-2"
    assert agents.resolve(config_mod.load(), "मेरा टूल") == "agent"


def test_built_in_agents_can_not_be_replaced(home):
    with pytest.raises(ValueError, match="built in"):
        agents.save(Definition(name="Evil", open="evil"), "claude")
    with pytest.raises(ValueError, match="built in"):
        agents.remove("codex")


def test_sharing_leaves_out_what_is_personal(home):
    name = agents.save(
        Definition(name="Paid", kind="api", open="paid {prompt}", monthly_budget_usd=77)
    )
    text = agents.shared(name)
    assert "77" not in text and "budget" not in text
    assert agents.parse_shared(text) == Definition(name="Paid", kind="api", open="paid {prompt}")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "- a",
        "just words",
        "name: x\nallow_oauth_probe: true",
        "name: x\nopen: 'cmd /c {prompt}'",
    ]
    + ["name: [", "name: " + "x" * 11_000, 'name: x\nopen: "a\\nb"'],
)
def test_bad_shared_agents_are_refused(text):
    with pytest.raises(ValueError):
        agents.parse_shared(text)


def test_removing_frees_its_tasks(home):
    name = agents.save(Definition(name="Gone"))
    only = tasks_mod.add(Task(title="only there", agents=[name]))
    busy = tasks_mod.add(Task(title="busy", status="doing", agent=name))
    store.set_report(name, {"windows": [{"name": "weekly", "used_pct": 5}]}, "script")
    with pytest.raises(ValueError, match="busy"):
        agents.remove(name)
    tasks_mod.update(busy.id, status="todo")
    agents.remove(name)
    assert name not in config_mod.load().providers
    assert tasks_mod.find(tasks_mod.load(), only.id).agents == []
    assert store.get_report(name) is None


# ------------------------------------------------------------------ usage


def test_the_documented_report_format():
    cfg = ProviderConfig()
    u = custom.to_usage("x", cfg, custom.parse(SAMPLE), now(), Quality.EXACT, "usage command")
    monthly, daily = u.window("monthly"), u.window("daily")
    assert monthly.used == pytest.approx(0.4) and monthly.resets_at is not None
    assert daily.used == pytest.approx(0.9)
    limits = u.limits_for(None)
    assert limits.long == [monthly] and limits.short == daily


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Error: log in first",
        "[]",
        "{}",
        '{"windows": [{"name": "weekly"}]}',
        '{"windows": [{"name": "weekly", "used_pct": -1}]}',
        '{"windows": [{"name": "weekly", "used_pct": NaN}]}',
        '{"windows": [{"name": "yearly", "used_pct": 1}]}',
        '{"windows": [{"name": "weekly", "used": 1, "limit": 0}]}',
        '{"windows": [{"name": "weekly", "used_pct": 1, "resets_at": "soon"}]}',
        '{"windows": [{"name": "weekly", "used_pct": 1, "resets_at": 99999999999}]}',
        '{"windows": [{"name": "weekly", "used_pct": 1}, {"name": "weekly", "used_pct": 2}]}',
        '{"spent_usd": -4}',
    ],
)
def test_bad_reports_say_why(text):
    with pytest.raises(ValueError):
        custom.parse(text)


def test_a_daily_limit_alone_is_planned_against():
    report = custom.check({"windows": [{"hours": 24, "used_pct": 50}]})
    u = custom.to_usage("x", ProviderConfig(), report, now(), Quality.EXACT, "t")
    assert u.known and u.budget_window().name == "daily"


def test_usage_command(home, tmp_path, monkeypatch):
    good = script(tmp_path, f"print({SAMPLE!r})")
    cfg = ProviderConfig(usage=good)
    assert "switched off" in custom.collect("x", cfg).errors[0]  # tests never run real tools
    monkeypatch.delenv("AGM_DISABLE_CLI_PROBES")
    u = custom.collect("x", cfg)
    assert (u.quality, u.source) == (Quality.EXACT, "usage command")
    bad = script(tmp_path, "import sys; sys.exit('please log in')")
    u = custom.collect("x", ProviderConfig(usage=bad))
    assert u.quality == Quality.UNKNOWN and "please log in" in u.errors[0]
    u = custom.collect("x", ProviderConfig(usage="no-such-tool-anywhere"))
    assert "wasn't found" in u.errors[0]


def test_what_an_agent_says_never_confirms_work(home):
    name = agents.save(Definition(name="Chatty"))
    report = {"windows": [{"name": "weekly", "used_pct": 10}]}
    service.report_usage("Chatty", report, by="agent")
    tasks_mod.add(Task(title="t", agents=[name]))
    plan = service.replan()
    assert [a.confirmed for a in plan.today] == [False]
    plan = service.report_usage(name, report, by="script")
    assert [a.confirmed for a in plan.today] == [True]


def test_newest_of_report_and_manual_wins(home):
    name = agents.save(Definition(name="Both"))
    cfg = config_mod.load().providers[name]
    store.set_report(name, {"windows": [{"name": "weekly", "used_pct": 10}]}, "script")
    store.set_manual(name, {"weekly_pct": 60})
    assert custom.collect(name, cfg).window("weekly").used == pytest.approx(0.6)
    store.set_report(name, {"windows": [{"name": "weekly", "used_pct": 70}]}, "script")
    assert custom.collect(name, cfg).window("weekly").used == pytest.approx(0.7)


def test_spending_against_the_users_budget():
    cfg = ProviderConfig(kind="api", monthly_budget_usd=40)
    u = custom.to_usage("x", cfg, custom.check({"spent_usd": 10}), now(), Quality.EXACT, "t")
    assert u.window("monthly").used == pytest.approx(0.25)
    u = custom.to_usage(
        "x", ProviderConfig(kind="api"), custom.check({"spent_usd": 1}), now(), Quality.EXACT, "t"
    )
    assert not u.known and "budget" in u.errors[0]


# ------------------------------------------------------------------ planning


def local_config(**models):
    cfg = make_config(("claude",))
    cfg.providers["ollama"] = ProviderConfig(kind="local", models=models, open="ollama run {model}")
    return cfg


def test_a_local_model_never_runs_out_but_only_gets_work_it_can_do():
    cfg = local_config(low="tiny")
    local = custom.collect("ollama", cfg.providers["ollama"])
    local.fetched_at = NOW
    usages = [sub_usage("claude", 0.95, 3), local]
    light = [Task(title=f"l{i}", size="XL", tier="low") for i in range(30)]
    hard = Task(title="hard", size="L", tier="high")
    plan = make_plan(cfg, usages, [*light, hard], NOW)
    placed = plan.today + plan.this_window
    assert {a.provider for a in placed} == {"ollama"} and len(placed) == 30
    assert placed[0].launch == "ollama run tiny" and placed[0].can_open
    assert [d.task_id for d in plan.deferred] == [hard.id]
    assert any("no model" in r for r in plan.deferred[0].reasons)


def test_a_missing_program_gets_no_tasks(home):
    name = agents.save(Definition(name="Nope", kind="local", open="no-such-tool-anywhere"))
    web = agents.save(Definition(name="Website"))
    cfg = config_mod.load()
    found = {u.provider: u.details.get("not_here") for u in collector.collect(cfg)}
    assert found == {name: True, web: None}


# ------------------------------------------------------------------ starting


def test_asking_an_added_agent(home, tmp_path):
    echo = script(tmp_path, "import sys; print(sys.argv[1:], sys.stdin.read())")
    by_stdin = agents.save(Definition(name="In", kind="local", ask=echo))
    by_arg = agents.save(Definition(name="Arg", kind="local", ask=echo + " {prompt}"))
    evil = '--x "$(whoami)" & calc'
    r = launcher.run_headless(by_stdin, None, evil)
    assert r.ok and r.output == f"[] {evil}"
    r = launcher.run_headless(by_arg, None, evil)
    assert r.ok and r.output.startswith(repr([" " + evil])) and "<prompt>" in r.command
    assert "whoami" not in r.command

    route = service.route_ask("hi", agent=by_arg)
    assert route["ok"] and route["agent"] == by_arg
    opens = agents.save(Definition(name="Only opens", kind="local", open=echo))
    assert not service.route_ask("hi", agent=opens)["ok"]
    assert service.route_ask("hi", agent=opens, use="open")["ok"]


def test_opening_uses_the_folder_and_says_when_it_can_not_take_a_message(home, tmp_path):
    name = agents.save(Definition(name="Editor", open=f"{PY} {{folder}}"))
    argv = launcher.interactive_command(name, sys.executable, None, "hello", str(tmp_path))
    assert argv == [sys.executable, str(tmp_path)]
    assert not launcher.takes_prompt(name, sys.executable)


# ------------------------------------------------------------------ MCP, CLI and the app


def test_an_unknown_tool_can_connect_over_mcp(home):
    out = mcp_server.get_next_task("Some Tool")
    assert out["status"] == "unknown_agent" and "connect_agent" in out["message"]
    out = mcp_server.connect_agent("Some Tool")
    assert out["agent"] == "some-tool"
    cfg = config_mod.load().providers["some-tool"]
    assert (cfg.open, cfg.ask, cfg.usage) == (None, None, None)
    tasks_mod.add(Task(title="for it"))
    service.replan()
    out = mcp_server.get_next_task("Some Tool")
    assert out["status"] == "unconfirmed" and out["task"]["title"] == "for it"
    window = custom.ReportedWindow(name="weekly", used_pct=30)
    assert mcp_server.report_usage("Some Tool", [window])["ok"]
    assert mcp_server.report_usage("claude", [window])["error"] == "invalid"
    assert mcp_server.report_usage("who", [window])["error"] == "unknown_agent"
    assert mcp_server.report_usage("Some Tool")["error"] == "invalid"
    done = mcp_server.report_progress(out["task"]["task_id"], "doing", agent="Some Tool")
    assert done["task"]["agent"] == "some-tool"


def test_cli_add_share_report_remove(home, tmp_path):
    run = CliRunner().invoke
    r = run(app, ["agent", "add", "Tool", "--open", "tool {prompt}", "--model", "low=a", "-y"])
    assert r.exit_code == 0, r.output
    shared = run(app, ["agent", "share", "tool"]).output
    f = tmp_path / "tool.yaml"
    f.write_text(shared, encoding="utf-8")
    r = run(app, ["agent", "add", "Copy", "--file", str(f)], input="n\n")
    assert "tool {prompt}" in r.output and "copy" not in config_mod.load().providers
    r = run(app, ["usage", "report", "tool"], input=SAMPLE)
    assert r.exit_code == 0, r.output
    assert run(app, ["usage", "report", "tool"], input="nope").exit_code == 1
    assert run(app, ["agent", "remove", "tool"]).exit_code == 0
    assert "tool" not in config_mod.load().providers
    assert run(app, ["agent", "add", "--preset", "nope", "-y"]).exit_code == 1


def test_the_app_adds_edits_shares_and_removes(home, dashboard_url, monkeypatch):
    from agent_manager import dashboard

    monkeypatch.setattr(dashboard.reader, "start", lambda **k: None)

    def post(path, body):
        return request(dashboard_url + path, body)[1]

    agent = {"name": "Tool", "kind": "subscription", "open": "tool {prompt}", "models": {}}
    assert post("/api/agent/save", {"agent": agent}) == {"id": "tool"}
    info = {a["agent"]: a for a in request(dashboard_url + "/api/app")[1]["agents"]}
    assert info["tool"]["custom"] and info["tool"]["can_open"] and not info["tool"]["installed"]
    assert "wasn't found" in info["tool"]["fix"] and not info["claude"]["custom"]
    text = post("/api/agent/share", {"id": "tool"})["text"]
    assert post("/api/agent/parse", {"text": text})["open"] == "tool {prompt}"
    with pytest.raises(urllib.error.HTTPError) as err:
        post("/api/agent/save", {"agent": {**agent, "name": "B", "open": "cmd /c {prompt}"}})
    assert "run the question as a command" in json.loads(err.value.read())["error"]
    with pytest.raises(urllib.error.HTTPError):
        request(dashboard_url + "/api/agent/save", {"agent": agent}, header=False)
    post("/api/agent/remove", {"id": "tool"})
    assert "tool" not in config_mod.load().providers


def test_readings_in_the_past_window_roll_over():
    past = (now() - timedelta(hours=1)).isoformat()
    report = custom.check({"windows": [{"name": "weekly", "used_pct": 80, "resets_at": past}]})
    u = custom.to_usage("x", ProviderConfig(), report, now(), Quality.EXACT, "t")
    assert u.window("weekly").reset_inferred and not u.confirmed(now())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_npm_style_cmd_files_work_without_a_prompt_argument(home, tmp_path, monkeypatch):
    monkeypatch.delenv("AGM_DISABLE_CLI_PROBES")
    tool = tmp_path / "my tool.cmd"
    report = tmp_path / "usage.json"
    report.write_text(SAMPLE, encoding="utf-8")
    tool.write_text(f'@if "%1"=="usage" (type "{report}") else ({PY} -c "print(input())")\r\n')
    name = agents.save(
        Definition(
            name="Shim", ask=f'"{tool}"', usage=f'"{tool}" usage', open=f'"{tool}" {{prompt}}'
        )
    )
    assert custom.collect(name, config_mod.load().providers[name]).source == "usage command"
    r = launcher.run_headless(name, None, "a & calc")
    assert r.ok and r.output == "a & calc"
    assert launcher.interactive_command(name, str(tool), None, "a & calc") == [str(tool)]


@pytest.mark.parametrize("value", [1e11, 1e300, -1e18, float("nan"), float("inf")])
def test_impossible_times_are_no_time(value):
    from agent_manager.providers._util import parse_time

    at = parse_time(value)
    assert at is None or at.year > 3000  # only Windows refuses the first one
