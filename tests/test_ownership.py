"""One owner per task, and no edit is lost between processes (roadmap R13)."""

from __future__ import annotations

import subprocess
import sys
from datetime import timedelta

import pytest
from typer.testing import CliRunner

from agent_manager import collector, launcher, mcp_server, service, store, tasks
from agent_manager.cli import app
from agent_manager.models import Task
from agent_manager.planner import make_plan
from tests.conftest import NOW, make_config, sub_usage


@pytest.fixture
def task():
    return tasks.add(Task(title="x"))


def processes(code, args):
    """Run `code` in one real process per argument, all at once; returns their output."""
    running = [
        subprocess.Popen([sys.executable, "-c", code, str(a)], stdout=subprocess.PIPE, text=True)
        for a in args
    ]
    out = [p.communicate(timeout=60)[0].strip() for p in running]
    assert all(p.returncode == 0 for p in running)
    return out


def test_processes_adding_tasks_at_once_lose_none():
    code = (
        "import sys; from agent_manager import tasks; from agent_manager.models import Task\n"
        "for i in range(8): tasks.add(Task(title=f'{sys.argv[1]}-{i}'))"
    )
    processes(code, range(4))
    assert len({t.title for t in tasks.load()}) == 32


def test_of_processes_racing_for_a_task_one_wins(task):
    code = (
        "import sys; from agent_manager import service\n"
        f"try: service._claim('{task.id}', 'claude', sys.argv[1], False); print('won')\n"
        "except service.TaskTaken: print('taken')"
    )
    out = processes(code, ["s1", "s2", "s3", "s4"])
    assert sorted(out) == ["taken", "taken", "taken", "won"]
    assert tasks.load()[0].session == f"s{out.index('won') + 1}"


def test_a_process_that_dies_does_not_leave_the_lock_behind():
    processes(
        "import os; from agent_manager import store\n"
        "c = store.locked(); c.__enter__(); os.close(1); os._exit(0)",
        ["x"],
    )
    with store.locked(timeout=1):
        pass


def test_waiting_for_the_lock_gives_up(monkeypatch):
    monkeypatch.setattr(store, "_try_lock", lambda fh: False)
    with pytest.raises(TimeoutError), store.locked(timeout=0.05):
        pass


def test_another_agent_cannot_start_a_running_task_unless_told_to(task):
    service.start_task(task.id, "claude", "s1")
    with pytest.raises(service.TaskTaken, match="claude"):
        service.start_task(task.id, "codex")
    with pytest.raises(service.TaskTaken, match="another claude session"):
        service.start_task(task.id, "claude", "s2")
    service.start_task(task.id, "claude", "s1")  # repeating your own claim is fine
    t = service.start_task(task.id, "codex", "s3", take_over=True)
    assert (t.agent, t.session) == ("codex", "s3")


def test_a_claim_that_names_no_agent_is_still_exclusive(task):
    service.start_task(task.id, session="s1")
    assert tasks.load()[0].agent is None
    with pytest.raises(service.TaskTaken, match="another agent session"):
        service.start_task(task.id, session="s2")
    with pytest.raises(service.TaskTaken):
        service.start_task(task.id, "claude", "s2")
    assert service.start_task(task.id, "claude", "s1").agent == "claude"


def test_opening_a_task_a_session_is_on_needs_a_take_over(monkeypatch, task):
    opened = []

    def open_session(agent, *a):
        opened.append(agent)
        return launcher.RunResult(agent, True, "opened", 0, "")

    monkeypatch.setattr(launcher, "open_session", open_session)
    service.start_task(task.id, "claude", "s1")
    with pytest.raises(service.TaskTaken):
        service.open_task(task.id, "claude", None)
    assert not opened and tasks.load()[0].session == "s1"
    service.open_task(task.id, "claude", None, take_over=True)
    assert opened == ["claude"] and tasks.load()[0].session is None


def test_a_session_can_claim_what_the_user_opened_for_it(task):
    service.start_task(task.id, "claude")
    assert service.start_task(task.id, "claude", "s1").session == "s1"


def test_releasing_a_task_frees_it(task):
    service.start_task(task.id, "claude", "s1")
    t = tasks.update(task.id, status="todo")
    assert t.agent is None and t.session is None
    service.start_task(task.id, "codex", "s2")


def test_another_session_cannot_finish_it_but_the_user_can(task):
    service.start_task(task.id, "claude", "s1")
    with pytest.raises(service.TaskTaken):
        service.finish_task(task.id, provider="claude", session="s2")
    assert service.finish_task(task.id).status == "done"
    assert store.read_ledger()[0].provider == "claude"  # charged to who did it


def test_a_late_report_cannot_finish_a_reopened_task(task):
    attempt = service.start_task(task.id, "claude", "s1").attempt
    service.finish_task(task.id, session="s1", attempt=attempt)
    tasks.update(task.id, status="todo")
    assert service.finish_task(task.id, session="s1", attempt=attempt).status == "todo"
    assert len(store.read_ledger()) == 1


def test_a_running_task_keeps_its_agent_when_replanning():
    t = Task(title="x", status="doing", agent="claude")
    usages = [sub_usage("claude", 0.6, 3), sub_usage("codex", 0.0, 3)]
    (a,) = make_plan(make_config(), usages, [t], NOW).today
    assert a.provider == "claude" and a.in_progress
    t.agent = None
    assert make_plan(make_config(), usages, [t], NOW).today[0].provider == "codex"


def test_next_skips_what_another_session_is_doing():
    mine = Task(title="mine", status="doing", agent="claude", session="s1")
    free = Task(title="free")
    plan = make_plan(make_config(("claude",)), [sub_usage("claude", 0.0, 3)], [mine, free], NOW)
    assert plan.next_step("claude", session="s1").task.title == "mine"
    other = plan.next_step("claude", session="s2")
    assert other.task.title == "free"
    # After a crash or restart this is the only sign that the work was left unfinished.
    assert [h.title for h in other.held] == ["mine"]
    assert not plan.next_step("claude", session="s1").held
    assert not plan.next_step("codex", session="s2").held


@pytest.mark.parametrize("fails", ["raises", "not opened"])
def test_a_failed_launch_gives_the_task_back(monkeypatch, task, fails):
    def open_session(*a):
        if fails == "raises":
            raise FileNotFoundError("no CLI")
        return launcher.RunResult("claude", False, "run this", 0, "")

    monkeypatch.setattr(launcher, "open_session", open_session)
    CliRunner().invoke(app, ["open", "claude", "--task", task.id])
    assert tasks.load() == [task]


def test_mcp_reports_a_taken_or_reopened_task(monkeypatch, task):
    claimed = mcp_server.report_progress(task.id, "doing", agent="claude")
    assert claimed["attempt"] == 1
    monkeypatch.setattr(mcp_server, "SESSION", "other")
    assert mcp_server.report_progress(task.id, "doing", agent="claude")["error"] == "taken"
    assert mcp_server.report_progress(task.id, "done", agent="claude")["error"] == "taken"
    assert "task" in mcp_server.report_progress(task.id, "doing", agent="claude", take_over=True)
    tasks.update(task.id, status="done")
    tasks.update(task.id, status="todo")
    late = mcp_server.report_progress(task.id, "done", agent="claude", attempt=1)
    assert late["error"] == "outdated" and tasks.load()[0].status == "todo"


def test_cli_start_explains_and_can_take_over(task):
    service.start_task(task.id, "claude", "s1")
    out = CliRunner().invoke(app, ["start", task.id, "-a", "codex"])
    assert out.exit_code == 1 and "already being worked on" in out.output
    out = CliRunner().invoke(app, ["start", task.id, "-a", "codex", "--take-over"])
    assert out.exit_code == 0 and tasks.load()[0].agent == "codex"


def test_an_unclaimed_task_adds_nothing_to_the_file(task):
    text = store.paths.tasks_file().read_text(encoding="utf-8")
    assert "session" not in text and "agent:" not in text


def test_work_in_progress_for_a_day_is_pointed_out_and_can_be_released(task):
    t = service.start_task(task.id, "claude", "s1")
    first = t.started_at
    assert first and service.start_task(task.id, "claude", "s1").started_at == first
    usages = [sub_usage("claude", 0.0, 9)]

    def kinds(after):
        t.started_at = NOW - after
        p = make_plan(make_config(("claude",)), usages, [t], NOW)
        assert p.today[0].started_at == t.started_at
        return [a.kind for a in p.alerts if a.task_id == t.id]

    assert kinds(timedelta(hours=23)) == [] and kinds(timedelta(hours=25)) == ["long-running"]
    assert CliRunner().invoke(app, ["release", task.id]).exit_code == 0
    assert tasks.load() == [task]
    assert CliRunner().invoke(app, ["release", task.id]).exit_code == 1


def test_a_plan_expires_when_a_task_becomes_long_running(monkeypatch, task):
    monkeypatch.setattr(collector, "needs_refresh", lambda *a: False)
    usages = [sub_usage("claude", 0.0, 9)]
    t = task.model_copy(update={"status": "doing", "started_at": NOW - timedelta(hours=23.9)})
    until = service._valid_until(make_config(("claude",)), usages, [t], NOW)
    assert until == t.started_at + timedelta(hours=24)
