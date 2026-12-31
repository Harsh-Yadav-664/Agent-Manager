"""Desktop alerts: only what matters, only once, only from readings that hold."""

from __future__ import annotations

import os
import platform
import subprocess
import sys
import uuid
from datetime import datetime, time, timedelta
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from agent_manager import alerts, config, integrations, service
from agent_manager.cli import app
from agent_manager.config import AlertsConfig, Config
from agent_manager.models import Task
from agent_manager.planner import make_plan
from tests.conftest import NOW, make_config, sub_usage

ON_WINDOWS = platform.system() == "Windows"


def plan(claude=0.0, codex=0.0, tasks=(), at=NOW, weekly=0.2):
    usages = [sub_usage("claude", weekly, 3, claude), sub_usage("codex", 0.2, 3, codex)]
    return make_plan(make_config(), usages, list(tasks), at)


def tell(p, state, at=NOW):
    return alerts.news(p, state, at)


def test_a_limit_is_told_once_and_then_that_it_is_over():
    work = Task(title="release")
    sent, state = tell(plan(claude=1.0, tasks=[work]), {})
    assert len(sent) == 1 and sent[0].startswith("Claude (Code + chat) hit its limit. It's back")
    assert "Codex can start 'release' now." in sent[0]
    assert tell(plan(claude=1.0), state)[0] == []
    work.agents = ["claude"]
    sent, state = tell(plan(claude=0.1, tasks=[work]), state)
    assert sent == ["Claude (Code + chat) is available again. Next: 'release'."]
    assert tell(plan(claude=0.1), state)[0] == []


def test_a_limit_in_the_middle_of_a_task_says_how_to_go_on():
    t = Task(id="t-1", title="release", status="doing", agent="claude")
    (text,), _ = tell(plan(claude=1.0, tasks=[t]), {})
    assert "'release' was in progress: `agm continue t-1` moves it." in text


def test_a_used_up_week_counts_and_names_its_own_reset():
    (text,), _ = tell(plan(weekly=1.0), {})
    assert (NOW + timedelta(days=3)).astimezone().strftime("%a %H:%M") in text


def test_an_old_reading_says_nothing_either_way():
    later = NOW + timedelta(minutes=45)
    assert tell(plan(claude=1.0, at=later), {})[0] == []
    _, state = tell(plan(claude=1.0), {})
    sent, kept = tell(plan(claude=0.0, at=later), state)
    assert sent == [] and kept["full"] == {"claude": True}


def test_a_deadline_in_trouble_is_told_once_until_it_has_been_fine_for_a_while():
    late = Task(title="thesis", size="XL", deadline=NOW + timedelta(days=1), agents=["claude"])
    p = plan(weekly=0.95, tasks=[late])
    sent, state = tell(p, {})
    assert len(sent) == 1 and "thesis" in sent[0]
    for hours in (6, 12, 18):  # still in trouble
        sent, state = tell(p, state, NOW + timedelta(hours=hours))
        assert sent == []
    assert tell(p, state, NOW + timedelta(hours=40))[0]


def test_a_healthy_plan_is_silent():
    assert tell(plan(tasks=[Task(title="x")]), {})[0] == []


@pytest.fixture
def ready(monkeypatch):
    """Alerts with a plan where Claude is full, noon, and a fake notification."""
    cfg = Config(alerts=AlertsConfig(quiet_from="00:00", quiet_to="00:00"))
    shown = []
    monkeypatch.setattr(config, "load", lambda *a: cfg)
    monkeypatch.setattr(service, "current_plan", lambda: plan(claude=1.0))
    monkeypatch.setattr(alerts, "deliver", lambda title, body: shown.append(body))
    return SimpleNamespace(cfg=cfg, shown=shown)


def test_check_remembers_what_it_sent(ready):
    assert len(alerts.check()) == 1 and alerts.check() == []
    assert len(ready.shown) == 1


def test_a_failed_notification_is_tried_again(ready, monkeypatch):
    def broken(title, body):
        raise OSError("no desktop")

    with monkeypatch.context() as m:
        m.setattr(alerts, "deliver", broken)
        assert alerts.check() == []
    assert "no desktop" in CliRunner().invoke(app, ["alerts", "status"]).output
    assert len(alerts.check()) == 1
    assert alerts.load_state()["error"] is None


def test_quiet_hours_wait_for_the_morning(ready, monkeypatch):
    t = datetime.now().astimezone().time()
    ready.cfg.alerts = AlertsConfig(quiet_from=t.replace(minute=0, second=0), quiet_to=time.max)
    monkeypatch.setattr(service, "current_plan", lambda: pytest.fail("read during quiet hours"))
    assert alerts.check() == [] and alerts.load_state() == {}


def test_quiet_hours_cross_midnight_and_survive_yaml(tmp_path):
    f = tmp_path / "config.yaml"
    f.write_text("alerts: {quiet_from: 22:30, quiet_to: 07:00}", encoding="utf-8")
    a = config.load(f).alerts
    assert (a.quiet_from, a.quiet_to) == (time(22, 30), time(7, 0))
    assert a.quiet_at(time(23, 0)) and a.quiet_at(time(6, 59)) and not a.quiet_at(time(7, 0))


def test_many_alerts_make_one_notification(ready, monkeypatch):
    late = [
        Task(title=f"t{i}", size="XL", deadline=NOW + timedelta(days=1), agents=["claude"])
        for i in range(6)
    ]
    monkeypatch.setattr(service, "current_plan", lambda: plan(weekly=0.95, tasks=late))
    assert len(alerts.check()) == 6
    assert len(ready.shown) == 1 and ready.shown[0].endswith("and 2 more")


def test_it_runs_without_a_console():
    """pythonw has no stdout or stderr."""
    code = (
        "import sys; sys.stdout = sys.stderr = None\n"
        "from agent_manager.cli import app\n"
        "app(['alerts', 'check', '--quiet'])"
    )
    assert subprocess.run([sys.executable, "-c", code], timeout=60, check=False).returncode == 0
    assert "error" in alerts.load_state() or alerts.load_state() == {}  # {} in quiet hours


def test_tests_cannot_notify_the_developer():
    with pytest.raises(OSError, match="switched off"):
        alerts.deliver("t", "b")


def test_the_task_repeats_without_a_window():
    import xml.etree.ElementTree as ET

    text = integrations.alerts_task_xml()
    ET.fromstring(text.split("\n", 1)[1])
    assert "<Interval>PT15M</Interval>" in text and "alerts check --quiet" in text


@pytest.mark.skipif(not ON_WINDOWS, reason="Windows notifications")
def test_windows_shows_the_text_as_text():
    out = alerts._notify("Limit", 'It\'s <b>$(1+1)</b> & "done"', preview=True)
    assert out.returncode == 0, out.stderr
    assert "$(1+1)" in out.stdout and "&lt;b&gt;" in out.stdout


@pytest.mark.skipif(
    not (ON_WINDOWS and os.environ.get("GITHUB_ACTIONS")), reason="adds a real scheduled task"
)
def test_windows_accepts_the_task(monkeypatch):
    monkeypatch.delenv("AGM_DISABLE_CLI_PROBES")
    name = f"AgentManagerTest{uuid.uuid4().hex[:8]}"
    integrations.install_alerts(name)
    try:
        assert integrations.alerts_installed(name)
    finally:
        assert integrations.uninstall_alerts(name)
    assert not integrations.alerts_installed(name)
