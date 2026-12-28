"""Every interface answers from one current plan, never an outdated file (roadmap R02)."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from datetime import timedelta
from http.server import ThreadingHTTPServer

import pytest
from typer.testing import CliRunner

from agent_manager import collector, mcp_server, paths, service, store, tasks
from agent_manager.cli import app
from agent_manager.models import ProviderUsage, Quality, Task, now
from tests.test_freshness import reading

runner = CliRunner()


@pytest.fixture(autouse=True)
def claude_only(monkeypatch):
    """One enabled provider whose live read works until `down` is set."""

    class Live:
        down = False
        reads = 0

    live = Live()

    def collector_for(name, cfg):
        def run(name, cfg):
            live.reads += 1
            if live.down:
                return ProviderUsage(provider=name, quality=Quality.UNKNOWN, errors=["offline"])
            return reading(name, 0.1)

        return run

    monkeypatch.setattr(collector, "collector_for", collector_for)
    write_config()
    return live


def write_config(claude: bool = True, codex: bool = False, extra: str = "") -> None:
    paths.config_file().write_text(
        "providers:\n"
        f"  claude: {{enabled: {str(claude).lower()}}}\n"
        f"  codex: {{enabled: {str(codex).lower()}}}\n"
        "  antigravity: {enabled: false}\n" + extra,
        encoding="utf-8",
    )


@pytest.fixture
def dashboard():
    from agent_manager.dashboard import Handler

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    ).start()

    def get():
        url = f"http://127.0.0.1:{httpd.server_address[1]}/api/plan"
        with urllib.request.urlopen(url, timeout=30) as r:
            return json.loads(r.read())

    yield get
    httpd.shutdown()
    httpd.server_close()


def assigned(plan: dict) -> list[str]:
    return [a["title"] for a in plan["today"] + plan["this_window"]]


def mcp_next(agent: str = "claude") -> str | None:
    task = mcp_server.get_next_task(agent)["task"]
    return task and task["title"]


def edit_tasks(change) -> None:
    """A hand edit of tasks.yaml: nothing tells Agent Manager about it."""
    items = tasks.load()
    change(items)
    tasks.save(items)


def test_removed_task_disappears_from_every_interface(tmp_path, dashboard):
    repo = tmp_path / "repo"
    repo.mkdir()
    assert runner.invoke(app, ["link", str(repo), "-P", "demo"]).exit_code == 0
    linked = repo / ".agent-manager" / "PLAN.md"
    t = tasks.add(Task(title="ghost", project="demo", priority=0))
    service.build_plan()
    assert mcp_next() == "ghost" and "ghost" in linked.read_text(encoding="utf-8")

    assert runner.invoke(app, ["task", "rm", t.id]).exit_code == 0
    # Files are republished by the command itself, before anything else asks.
    assert "ghost" not in linked.read_text(encoding="utf-8")
    assert "ghost" not in paths.plan_md().read_text(encoding="utf-8")
    assert mcp_next() is None
    assert "ghost" not in mcp_server.get_plan()
    assert "ghost" not in assigned(dashboard())
    res = runner.invoke(app, ["next"])
    assert res.exit_code == 1 and "ghost" not in res.output


@pytest.mark.parametrize("surface", ["mcp", "cli", "dashboard", "statusline"])
def test_hand_edited_tasks_are_seen_at_once(surface, dashboard):
    tasks.add(Task(title="old title", priority=0))
    service.build_plan()
    edit_tasks(lambda items: setattr(items[0], "title", "new title"))
    seen = {
        "mcp": lambda: mcp_next(),
        "cli": lambda: runner.invoke(app, ["next"]).output,
        "dashboard": lambda: assigned(dashboard())[0],
        "statusline": lambda: runner.invoke(app, ["hook", "claude-statusline"], input="{}").output,
    }[surface]()
    assert "new title" in seen and "old title" not in seen


def test_edited_deadline_reorders_the_queue():
    first = tasks.add(Task(title="first", priority=1))
    second = tasks.add(Task(title="second", priority=2))
    service.build_plan()
    assert mcp_next() == first.title
    due = (now() + timedelta(days=1)).date().isoformat()
    assert runner.invoke(app, ["task", "edit", second.id, "--due", due]).exit_code == 0
    assert mcp_next() == second.title


def test_disabled_provider_gets_no_work():
    tasks.add(Task(title="x", priority=0))
    service.build_plan()
    assert mcp_next("claude") == "x"
    write_config(claude=False, codex=True)
    assert mcp_next("claude") is None
    assert mcp_next("codex") == "x"


def test_unchanged_inputs_reuse_the_saved_plan(claude_only):
    tasks.add(Task(title="x", priority=0))
    built = service.build_plan()
    reads = claude_only.reads
    assert service.current_plan().generated_at == built.generated_at
    assert claude_only.reads == reads


def test_expired_or_unversioned_plan_is_rebuilt(monkeypatch):
    tasks.add(Task(title="x", priority=0))
    built = service.build_plan()
    assert built.generated_at < built.valid_until <= built.generated_at + timedelta(minutes=31)
    later = built.valid_until + timedelta(seconds=1)
    with monkeypatch.context() as m:
        m.setattr(service, "now", lambda: later)
        assert service.current_plan().generated_at == later

    legacy = built.model_dump(mode="json")
    for key in ("valid_until", "revision"):
        legacy.pop(key)
    legacy["today"][0]["title"] = "from an old version"
    store.write_json(paths.plan_json(), legacy)
    assert service.current_plan().today[0].title == "x"


def test_failed_refresh_never_returns_a_confirmed_task(claude_only):
    tasks.add(Task(title="x", priority=0))
    service.build_plan()
    assert mcp_server.get_next_task("claude")["status"] == "confirmed"
    old = reading("claude", 0.1, age=timedelta(hours=2))
    store.save_usage([old])
    claude_only.down = True
    out = mcp_server.get_next_task("claude")
    assert out["status"] == "unconfirmed" and out["task"]["confirmed"] is False
    assert "Ask the user" in out["message"]
    assert "unconfirmed" in runner.invoke(app, ["next"]).output


def test_unreadable_tasks_are_an_error_not_the_old_plan(dashboard):
    tasks.add(Task(title="x", priority=0))
    service.build_plan()
    paths.tasks_file().write_text("tasks: [oops: {", encoding="utf-8")
    out = mcp_server.get_next_task("claude")
    assert out["task"] is None and out["status"] == "unavailable"
    res = runner.invoke(app, ["next"])
    assert res.exit_code == 2 and "can't build a plan" in res.output
    with pytest.raises(urllib.error.HTTPError) as err:
        dashboard()
    assert err.value.code == 503
    assert runner.invoke(app, ["hook", "claude-statusline"], input="{}").exit_code == 0


def test_edit_during_planning_invalidates_the_result(monkeypatch):
    """A task added while a plan is being computed must show up on the next read."""
    tasks.add(Task(title="x", priority=0))
    real = service.make_plan

    def slow(*args):
        plan = real(*args)
        monkeypatch.setattr(service, "make_plan", real)
        tasks.add(Task(title="added meanwhile", priority=1))
        return plan

    monkeypatch.setattr(service, "make_plan", slow)
    service.build_plan()
    assert "added meanwhile" in assigned(service.current_plan().model_dump(mode="json"))


def test_task_commands_do_not_wait_for_vendor_probes(claude_only):
    assert runner.invoke(app, ["task", "add", "quick"]).exit_code == 0
    assert claude_only.reads == 0
    assert "quick" in paths.plan_md().read_text(encoding="utf-8")


def test_dropping_the_test_environment_cannot_reach_the_real_home(monkeypatch):
    monkeypatch.undo()
    assert "agm-tests-" in str(paths.home()) and "agm-tests-" in str(paths.user_home())
