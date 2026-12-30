"""A one-off ask never pushes planned work out without the user saying so (roadmap R09)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import timedelta

import pytest
from typer.testing import CliRunner

from agent_manager import config, launcher, service, store, tasks
from agent_manager.cli import app
from agent_manager.models import ProviderUsage, Quality, Task, Window, now
from tests.conftest import request

FULL = 0.837  # with a 10% reserve this leaves 6.3%: room for the 6% task, or for the ask


def usage(short=None, **used):
    def windows(u):
        out = [("weekly", u, timedelta(hours=20), 7 * 86400)]
        if short is not None:
            out.append(("5h", short, timedelta(hours=2), 5 * 3600))
        return [
            Window(name=n, used=x, resets_at=now() + left, length_seconds=s)
            for n, x, left, s in out
        ]

    store.save_usage(
        [
            ProviderUsage(provider=n, quality=Quality.EXACT, source="test", windows=windows(u))
            for n, u in used.items()
        ]
    )


@pytest.fixture(autouse=True)
def machine(monkeypatch):
    """Claude and Codex enabled and installed; running them only records the call."""
    cfg = config.default_config()
    for name, p in cfg.providers.items():
        p.enabled = name in ("claude", "codex")
    monkeypatch.setattr(config, "load", lambda *a: cfg)
    monkeypatch.setattr(launcher, "find_binary", lambda agent: f"{agent}.exe")
    monkeypatch.setattr(service, "reread", lambda provider: None)
    runs = []

    def run(agent, model, prompt, *a):
        runs.append((agent, model))
        return launcher.RunResult(agent, True, "answer", 0.1, "x")

    monkeypatch.setattr(launcher, "run_headless", run)
    monkeypatch.setattr(launcher, "open_session", run)
    return runs


@pytest.fixture
def backlog():
    return tasks.add(Task(title="backlog", priority=2, agents=["claude"]))


def conflict(url, body):
    with pytest.raises(urllib.error.HTTPError) as err:
        request(url, body)
    assert err.value.code == 409
    return json.loads(err.value.read())["route"]


def test_an_ask_that_displaces_a_task_says_so(backlog):
    usage(claude=FULL, codex=1.0)
    r = service.route_ask("question")
    assert r["agent"] == "claude" and r["needs_confirmation"]
    assert [(x["title"], x["worse"]) for x in r["affected"]] == [("backlog", True)]
    assert r["spare"] < r["cost"]
    assert "0.7%" in r["warnings"][0] and "0.3%" in r["warnings"][0]


def test_an_agent_with_real_room_is_chosen_first(backlog):
    usage(claude=FULL, codex=0.85)  # the planner alone would prefer Claude
    assert service.route_ask("question")["agent"] == "codex"
    forced = service.route_ask("question", agent="claude")
    assert forced["agent"] == "claude" and forced["needs_confirmation"]
    assert [(o["agent"], o["displaces"]) for o in forced["alternatives"]] == [("codex", 0)]


def test_an_ask_with_room_needs_no_confirmation(backlog):
    usage(claude=0.2, codex=1.0)
    r = service.route_ask("question")
    assert r["agent"] == "claude" and not r["needs_confirmation"] and not r["affected"]


def test_an_agent_without_quota_right_now_is_a_warning():
    usage(short=1.0, claude=0.2, codex=1.0)
    r = service.route_ask("question")
    assert r["needs_confirmation"] and "5-hour" in r["warnings"][0]


def test_routing_writes_nothing(backlog):
    usage(claude=FULL, codex=1.0)
    before = service.input_revision()
    service.route_ask("question")
    assert service.input_revision() == before


@pytest.mark.parametrize("path", ["/api/ask", "/api/open"])
def test_dashboard_runs_only_the_approved_decision(dashboard_url, machine, backlog, path):
    usage(claude=FULL, codex=1.0)
    body = {"prompt": "question", "agent": "claude", "tier": "low"}
    route = conflict(dashboard_url + path, body)
    assert not machine
    assert request(dashboard_url + path, {**body, "token": route["token"]})[1]["ok"]
    assert len(machine) == 1


def test_a_stale_approval_has_to_be_given_again(dashboard_url, machine, backlog):
    usage(claude=FULL, codex=1.0)
    body = {"prompt": "question", "agent": "claude", "tier": "low"}
    url = dashboard_url + "/api/ask"
    token = service.route_ask("question", agent="claude")["token"]
    tasks.update(backlog.id, title="renamed")  # a different task list was approved
    conflict(url, {**body, "token": token})
    token = service.route_ask("question", agent="claude")["token"]
    service.config_mod.load().providers["claude"].models["low"] = "other"
    route = conflict(url, {**body, "token": token})
    conflict(url, {**body, "prompt": "another question", "token": route["token"]})
    assert not machine


def test_an_approval_survives_an_unrelated_new_reading(backlog):
    usage(claude=0.2, codex=1.0)
    token = service.route_ask("q", agent="claude")["token"]
    usage(claude=0.21, codex=1.0)
    assert service.check_ask("q", "low", "claude", token)[0]


def test_an_ask_that_ran_is_in_the_ledger_without_its_text(dashboard_url, backlog):
    usage(claude=0.2, codex=1.0)
    request(dashboard_url + "/api/ask", {"prompt": "my secret", "agent": "claude"})
    (entry,) = store.read_ledger()
    assert entry.project == "quick-ask" and entry.planned_cost == pytest.approx(0.007, abs=0.001)
    assert "secret" not in store.paths.ledger_file().read_text(encoding="utf-8")


def test_cli_asks_before_displacing_work(machine, backlog):
    usage(claude=FULL, codex=1.0)
    out = CliRunner().invoke(app, ["ask", "question", "--run"], input="n\n")
    assert out.exit_code == 1 and "backlog" in out.output and not machine
    out = CliRunner().invoke(app, ["ask", "question", "--run"], input="y\n")
    assert out.exit_code == 0 and len(machine) == 1
    assert CliRunner().invoke(app, ["ask", "question", "--run", "--yes"]).exit_code == 0


def test_cli_stops_when_the_plan_changes_during_the_question(machine, backlog, monkeypatch):
    usage(claude=FULL, codex=1.0)

    def confirm(*a, **k):
        tasks.update(backlog.id, title="renamed")
        return True

    monkeypatch.setattr("typer.confirm", confirm)
    out = CliRunner().invoke(app, ["ask", "question", "--run"])
    assert out.exit_code == 1 and "changed" in out.output and not machine


def test_an_agent_that_is_not_installed_is_never_chosen(monkeypatch):
    usage(claude=0.7, codex=0.0)
    monkeypatch.setattr(launcher, "find_binary", lambda a: "x" if a == "claude" else None)
    assert service.route_ask("question")["agent"] == "claude"
    forced = service.route_ask("question", agent="codex")
    assert not forced["ok"] and "not installed" in forced["reasons"][0]
    monkeypatch.setattr(launcher, "find_binary", lambda a: None)
    assert not service.route_ask("question")["ok"]


def test_a_disabled_agent_is_not_an_option():
    usage(claude=0.2, codex=0.0)
    service.config_mod.load().providers["codex"].enabled = False
    assert service.route_ask("question")["agent"] == "claude"
