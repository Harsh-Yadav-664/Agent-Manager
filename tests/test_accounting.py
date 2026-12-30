"""Every attempt at a task is charged once, however often it is reported (roadmap R10)."""

from __future__ import annotations

import pytest

from agent_manager import service, store, tasks
from agent_manager.models import Task


def spend():
    return store.project_spend("general", "claude", None)


@pytest.fixture
def task():
    return tasks.add(Task(title="x"))  # medium: 6%


def finish(task, status="done", provider="claude", **kw):
    return service.finish_task(task.id, status, provider=provider, **kw)


def ledger(task, status, attempt=1, actual=None):
    store.append_ledger(
        store.LedgerEntry(
            task_id=task.id,
            attempt=attempt,
            project="general",
            provider="claude",
            tier="mid",
            size="M",
            status=status,
            planned_cost=0.06,
            actual_cost=actual,
        )
    )


def test_repeating_done_changes_nothing(task):
    first = finish(task, note="shipped")
    again = finish(task, note="retry")
    assert again == first
    assert len(store.read_ledger()) == 1
    assert spend() == pytest.approx(0.06)


def test_a_retry_from_another_agent_is_not_charged_to_it(task):
    finish(task)
    finish(task, provider="codex")
    assert store.project_spend("general", "codex", None) == 0


@pytest.mark.parametrize("status", ["todo", "doing"])
def test_reopening_starts_a_new_attempt(task, status):
    assert finish(task).done_at
    reopened = tasks.update(task.id, status=status)
    assert reopened.attempt == 2 and reopened.done_at is None
    finish(task)
    finish(task)
    assert [e.attempt for e in store.read_ledger()] == [1, 2]
    assert spend() == pytest.approx(0.12)


def test_reopening_by_hand_in_the_file_also_counts_as_new(task):
    finish(task)
    items = tasks.load()
    items[0].status = "todo"
    tasks.save(items)
    assert finish(task).attempt == 2
    assert spend() == pytest.approx(0.12)


def test_unblocking_and_finishing_is_one_attempt(task):
    finish(task, "blocked")
    assert spend() == 0  # nothing was measured
    finish(task)
    assert tasks.load()[0].attempt == 1
    assert spend() == pytest.approx(0.06)


def test_measured_blocked_work_counts_as_spend_but_not_as_a_task_cost(task):
    ledger(task, "blocked", actual=0.03)
    ledger(task, "blocked", actual=0.03)
    assert spend() == pytest.approx(0.03)
    assert store.calibration("claude") == (1.0, 0)


def test_old_ledgers_with_duplicate_rows_are_counted_once(task):
    ledger(task, "done", actual=0.12)
    lines = store.paths.ledger_file().read_text(encoding="utf-8")
    old = lines.replace('"attempt":1,', "")
    assert "attempt" not in old
    store.paths.ledger_file().write_text(old * 2, encoding="utf-8")
    assert spend() == pytest.approx(0.12)
    # Nobody checked what else ran during these, so they count as spend but teach nothing.
    assert store.calibration("claude") == (1.0, 0)


def test_first_attempts_leave_the_task_file_unchanged(task):
    assert "attempt" not in store.paths.tasks_file().read_text(encoding="utf-8")
