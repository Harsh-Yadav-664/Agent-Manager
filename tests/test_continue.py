"""Carrying on with an interrupted task in another agent."""

from __future__ import annotations

import subprocess

import pytest
from typer.testing import CliRunner

from agent_manager import collector, config, launcher, service, tasks
from agent_manager.cli import app
from agent_manager.config import ProjectConfig
from agent_manager.models import Task, now
from tests.conftest import NOW, make_config, request, sub_usage


def git(repo, *args):
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *who, "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-b", "fix/login")
    (r / "a.py").write_text("SECRET = 1\n", encoding="utf-8")
    git(r, "add", ".")
    git(r, "commit", "-m", "Start the login fix")
    (r / "a.py").write_text("SECRET = 2\n", encoding="utf-8")
    (r / "new.py").write_text("", encoding="utf-8")
    return r


def live(name, used, days=5, short=None):
    """A reading taken just now, instead of at the tests' fixed time."""
    u = sub_usage(name, used, days, short)
    shift = now() - NOW
    windows = [w.model_copy(update={"resets_at": w.resets_at + shift}) for w in u.windows]
    return u.model_copy(update={"fetched_at": now(), "checked_at": now(), "windows": windows})


@pytest.fixture
def opened(monkeypatch, repo):
    """Claude is out of quota for now and Codex is free; opening an agent is only recorded."""
    cfg = make_config(app=ProjectConfig(repo=str(repo)))
    usages = [live("claude", 0.3, short=1.0), live("codex", 0.2, short=0.0)]
    monkeypatch.setattr(config, "load", lambda *a: cfg)
    monkeypatch.setattr(collector, "cached_or_collect", lambda *a, **k: usages)
    monkeypatch.setattr(collector, "collect", lambda *a, **k: usages)
    calls = []

    def open_session(agent, model, prompt, cwd):
        calls.append((agent, prompt))
        return launcher.RunResult(agent, True, f"opened {agent}", 0, "")

    monkeypatch.setattr(launcher, "open_session", open_session)
    return calls


@pytest.fixture
def running():
    t = tasks.add(Task(title="Fix login", project="app", notes="Keep the public API."))
    return service.start_task(t.id, "claude", "s1")


def test_the_brief_has_the_facts_but_no_file_contents(opened, running):
    text = service.route_continue(running.id)["brief"]
    for fact in ("Fix login", "Keep the public API.", "fix/login", "Start the login fix"):
        assert fact in text
    assert " M a.py" in text and "?? new.py" in text and "SECRET" not in text


def test_continue_moves_the_task_after_a_yes(opened, running):
    out = CliRunner().invoke(app, ["continue", running.id], input="n\n")
    assert not opened and tasks.load()[0].agent == "claude"
    assert "Stop Claude" in out.output and "Fix login" in out.output
    out = CliRunner().invoke(app, ["continue", running.id], input="y\n")
    assert out.exit_code == 0, out.output
    assert opened[0][0] == "codex" and "fix/login" in opened[0][1]
    assert (tasks.load()[0].agent, tasks.load()[0].session) == ("codex", None)


def test_it_stays_put_when_the_user_only_allows_this_agent(opened, running):
    tasks.update(running.id, agents=["claude"])
    out = CliRunner().invoke(app, ["continue", running.id, "--yes"])
    assert out.exit_code == 1 and "no other installed agent" in out.output and not opened


def test_it_says_which_planned_work_would_lose_its_place(opened, running, monkeypatch):
    full = [live("claude", 0.3), live("codex", 0.83, days=1)]
    monkeypatch.setattr(collector, "cached_or_collect", lambda *a, **k: full)
    tasks.add(Task(id="t-only", title="only codex", priority=3, agents=["codex"]))
    r = service.route_continue(running.id)
    assert [x["title"] for x in r["affected"] if x["worse"]] == ["only codex"]


def test_a_task_without_a_repo_or_git_still_gets_a_brief(opened):
    t = tasks.add(Task(title="write it"))
    text = service.route_continue(t.id)["brief"]
    assert "write it" in text and "Git branch" not in text


def test_the_dashboard_previews_then_moves(opened, running, dashboard_url):
    _, r = request(dashboard_url + "/api/continue", {"task_id": running.id})
    assert r["ok"] and r["agent"] == "codex" and not opened
    body = {"task_id": running.id, "agent": "codex", "prompt": r["brief"], "take_over": True}
    _, out = request(dashboard_url + "/api/open", body)
    assert out["ok"] and opened[0][0] == "codex"
