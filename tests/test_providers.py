from __future__ import annotations

import json
import os
import stat
import sys
import textwrap
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from agent_manager import paths, store
from agent_manager.config import default_config
from agent_manager.models import Quality
from agent_manager.providers import antigravity, api, claude, codex
from tests.conftest import NOW

# ------------------------------------------------------------------ claude


def test_statusline_parse_and_rollover():
    future = int((NOW + timedelta(days=2)).timestamp())
    past = int((NOW - timedelta(minutes=5)).timestamp())
    windows = claude.parse_statusline_rate_limits(
        {
            "five_hour": {"used_percentage": 80, "resets_at": past},
            "seven_day": {"used_percentage": 41.5, "resets_at": future},
        },
        NOW,
    )
    by = {w.name: w for w in windows}
    assert by["weekly"].used == pytest.approx(0.415)
    assert by["5h"].used == 0.0  # rolled over
    assert by["5h"].resets_at > NOW


def test_statusline_hook_end_to_end(monkeypatch):
    from typer.testing import CliRunner

    from agent_manager.cli import app

    payload = {
        "model": {"display_name": "Sonnet"},
        "rate_limits": {
            "five_hour": {"used_percentage": 12, "resets_at": 4102444800},
            "seven_day": {"used_percentage": 33, "resets_at": 4102444800},
        },
    }
    res = CliRunner().invoke(app, ["hook", "claude-statusline"], input=json.dumps(payload))
    assert res.exit_code == 0, res.output
    assert "wk 33%" in res.output
    usage = claude.collect("claude", default_config().providers["claude"])
    assert usage.quality == Quality.EXACT
    assert usage.window("weekly").used == pytest.approx(0.33)


def test_oauth_probe_is_opt_in(monkeypatch):
    called = []
    monkeypatch.setattr(claude, "from_oauth", lambda at: called.append(1))
    usage = claude.collect("claude", default_config().providers["claude"])
    assert not called
    assert usage.quality == Quality.UNKNOWN


def test_oauth_payload_percentages():
    data = {
        "five_hour": {"utilization": 50.0, "resets_at": "2099-01-01T00:00:00Z"},
        "seven_day": {"utilization": 25.0, "resets_at": "2099-01-01T00:00:00+00:00"},
        "seven_day_opus": None,
    }
    ws = {w.name: w for w in claude.parse_oauth_usage(data, NOW)}
    assert ws["5h"].used == 0.5 and ws["weekly"].used == 0.25 and "weekly:opus" not in ws


def test_transcript_estimate_after_calibration(isolated_home):
    proj = isolated_home / ".claude" / "projects" / "demo"
    proj.mkdir(parents=True)
    rows = []
    ts = (NOW.replace(year=2099) - timedelta(days=1)).isoformat()
    for i in range(3):
        rows.append(
            {
                "timestamp": ts,
                "requestId": f"r{i}",
                "message": {"id": f"m{i}", "usage": {"input_tokens": 1000, "output_tokens": 0}},
            }
        )
    rows.append(rows[0])  # duplicate is ignored
    f = proj / "s.jsonl"
    f.write_text("\n".join(json.dumps(r) for r in rows))
    future = NOW.replace(year=2099).timestamp()
    os.utime(f, (future, future))
    from agent_manager.providers._util import parse_time

    store.write_json(
        paths.state_dir() / "claude_capacity.json",
        {"capacity_tokens": 10000, "weekly_resets_at": "2099-01-01T00:00:00Z"},
    )
    usage = claude.from_transcripts(
        default_config().providers["claude"], parse_time("2098-12-31T12:00:00Z")
    )
    assert usage.quality == Quality.ESTIMATED
    assert usage.window("weekly").used == pytest.approx(0.3)


# ------------------------------------------------------------------ codex


def test_codex_app_server_shape():
    rl = {
        "primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": 4102444800},
        "secondary": {"usedPercent": 64, "windowDurationMins": 10080, "resetsAt": 4102444800},
    }
    ws = {w.name: w for w in codex.parse_rate_limits(rl, NOW)}
    assert ws["5h"].used == pytest.approx(0.10)
    assert ws["weekly"].used == pytest.approx(0.64)


def test_codex_session_log(isolated_home):
    d = isolated_home / ".codex" / "sessions" / "2026" / "12" / "03"
    d.mkdir(parents=True)
    event = {
        "timestamp": "2099-01-01T00:00:00Z",
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "rate_limits": {
                "primary": {"used_percent": 5.0, "window_minutes": 300, "resets_in_seconds": 3600},
                "secondary": {
                    "used_percent": 40.0,
                    "window_minutes": 10080,
                    "resets_at": 4102444800,
                },
            },
        },
    }
    (d / "rollout-x.jsonl").write_text('{"type":"session_meta"}\n' + json.dumps(event) + "\n")
    usage = codex.from_sessions(NOW)
    assert usage is not None and usage.source == "codex-session-log"
    assert usage.window("weekly").used == pytest.approx(0.40)
    assert usage.window("5h").used == pytest.approx(0.05)


@pytest.mark.skipif(os.name == "nt", reason="uses a POSIX shebang script as a fake codex")
def test_codex_app_server_protocol(tmp_path):
    fake = tmp_path / "codex"
    fake.write_text(
        textwrap.dedent(f"""\
        #!{sys.executable}
        import json, sys
        for line in sys.stdin:
            msg = json.loads(line)
            if msg.get("method") == "initialize":
                print(json.dumps({{"id": msg["id"], "result": {{"userAgent": "fake"}}}}), flush=True)
            elif msg.get("method") == "account/rateLimits/read":
                print(json.dumps({{"method": "noise"}}), flush=True)
                print(json.dumps({{"id": msg["id"], "result": {{"rateLimits": {{
                    "primary": {{"usedPercent": 7, "windowDurationMins": 300, "resetsAt": 4102444800}},
                    "secondary": {{"usedPercent": 55, "windowDurationMins": 10080,
                                  "resetsAt": 4102444800}}}}}}}}), flush=True)
        """)
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    result = codex.read_app_server(str(fake), timeout=10)
    ws = {w.name: w for w in codex.parse_rate_limits(result["rateLimits"], NOW)}
    assert ws["weekly"].used == pytest.approx(0.55)


# ------------------------------------------------------------------ antigravity


def test_antigravity_parse_user_status():
    data = {
        "userStatus": {
            "planStatus": {"planInfo": {"planName": "Pro"}},
            "cascadeModelConfigData": {
                "clientModelConfigs": [
                    {
                        "label": "Gemini Pro (High)",
                        "quotaInfo": {
                            "remainingFraction": 0.25,
                            "resetTime": "2099-01-01T00:00:00Z",
                        },
                    },
                    {"label": "Claude Sonnet", "quotaInfo": {"resetTime": "2099-01-01T00:00:00Z"}},
                    {"label": "No quota"},
                ]
            },
        }
    }
    windows, plan = antigravity.parse_user_status(data, NOW)
    by = {w.label: w for w in windows}
    assert plan == "Pro"
    assert by["Gemini Pro (High)"].used == pytest.approx(0.75)
    assert by["Claude Sonnet"].used == 1.0  # proto3 omitted zero -> exhausted


def test_antigravity_process_match():
    assert antigravity.is_antigravity_server(
        "language_server_windows_x64.exe",
        [
            "C:\\x\\language_server_windows_x64.exe",
            "--app_data_dir",
            "antigravity",
            "--csrf_token",
            "abc",
        ],
    )
    assert not antigravity.is_antigravity_server(
        "language_server_linux",
        ["/opt/windsurf/language_server_linux", "--app_data_dir", "windsurf"],
    )
    assert antigravity._arg(["x", "--csrf_token=tok"], "--csrf_token") == "tok"


def test_antigravity_falls_back_to_manual(monkeypatch):
    monkeypatch.setattr(antigravity, "find_servers", lambda: [])
    store.set_manual("antigravity", {"weekly_pct": 30})
    usage = antigravity.collect("antigravity", default_config().providers["antigravity"])
    assert usage.quality == Quality.MANUAL
    assert usage.window("weekly").used == pytest.approx(0.3)


# ------------------------------------------------------------------ api


def _client(body: dict) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=body)))


def test_anthropic_cost_report_cents():
    body = {
        "data": [
            {"results": [{"amount": "1250.5", "currency": "USD"}]},
            {"results": [{"amount": "249.5"}]},
        ],
        "has_more": False,
    }
    assert api.anthropic_month_spend("k", NOW, _client(body)) == pytest.approx(15.0)


def test_openai_costs_usd():
    body = {
        "data": [{"results": [{"amount": {"value": 3.25, "currency": "usd"}}]}],
        "has_more": False,
    }
    assert api.openai_month_spend("k", NOW, _client(body)) == pytest.approx(3.25)


def test_api_without_key_uses_manual(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_ADMIN_KEY", raising=False)
    cfg = default_config().providers["anthropic-api"]
    store.set_manual("anthropic-api", {"spent_usd": 20})
    usage = api.collect_anthropic("anthropic-api", cfg)
    assert usage.quality == Quality.MANUAL
    assert usage.window("monthly").used == pytest.approx(20 / cfg.monthly_budget_usd)


def test_collector_reuses_last_good_reading():
    from agent_manager import collector
    from agent_manager.models import ProviderUsage, Window

    prev = ProviderUsage(
        provider="claude",
        quality=Quality.EXACT,
        source="x",
        windows=[
            Window(name="weekly", used=0.4, resets_at=NOW.replace(year=2099), length_seconds=604800)
        ],
    )
    fresh = ProviderUsage(provider="claude", quality=Quality.UNKNOWN, errors=["down"])
    out = collector._reuse_last_good(fresh, prev)
    assert out.quality == Quality.EXACT and out.details["live_read_failed"]


def test_paths_respect_agm_home(tmp_path):
    assert paths.home() == Path(os.environ["AGM_HOME"])


# ------------------------------------------------------------------ antigravity 2.34+


def _write_hub(home, pid=4242, https=56712, http=56713, token="tok-123"):
    d = home / ".gemini" / "antigravity" / "daemon"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"hub_{http}.json").write_text(
        json.dumps({"pid": pid, "httpsPort": https, "httpPort": http, "csrfToken": token})
    )


def test_antigravity_2x_token_from_daemon_record(isolated_home, monkeypatch):
    _write_hub(isolated_home)
    server = antigravity.LanguageServer(pid=4242, csrf_token=None, ports=[55086, 56712, 56713])
    antigravity._attach_daemon_record(server, "antigravity")
    assert server.csrf_token == "tok-123"
    assert server.ports[:2] == [56712, 56713]
    assert server.source == "daemon:hub_56713.json"


def test_antigravity_daemon_record_matched_by_port_when_pid_differs(isolated_home):
    _write_hub(isolated_home, pid=1)
    server = antigravity.LanguageServer(pid=999, csrf_token=None, ports=[56713])
    antigravity._attach_daemon_record(server, None)
    assert server.csrf_token == "tok-123"


def test_antigravity_rejects_bad_records(isolated_home):
    _write_hub(isolated_home, token="bad\x01token")
    assert antigravity.read_daemon_records() == []
    assert antigravity.daemon_dirs("../../etc")[0].parent.name == "antigravity"


def test_antigravity_full_probe_with_daemon_token(isolated_home, monkeypatch):
    _write_hub(isolated_home)
    srv = antigravity.LanguageServer(pid=4242, csrf_token=None, ports=[56712])
    antigravity._attach_daemon_record(srv, None)
    monkeypatch.setattr(antigravity, "find_servers", lambda: [srv])
    seen = {}

    def fake_post(port, method, csrf, timeout=3.0):
        seen["csrf"] = csrf
        return {
            "userStatus": {
                "cascadeModelConfigData": {
                    "clientModelConfigs": [
                        {
                            "label": "Gemini Flash",
                            "quotaInfo": {
                                "remainingFraction": 0.6,
                                "resetTime": "2099-01-01T00:00:00Z",
                            },
                        }
                    ]
                }
            }
        }

    monkeypatch.setattr(antigravity, "_post", fake_post)
    usage = antigravity.collect("antigravity", default_config().providers["antigravity"])
    assert seen["csrf"] == "tok-123"
    assert usage.quality == Quality.EXACT
    assert usage.details["token_source"] == "daemon:hub_56713.json"


def test_agy_usage_json_groups():
    data = {
        "command": {
            "data": {
                "groups": [
                    {
                        "name": "Gemini",
                        "buckets": [
                            {
                                "name": "5h",
                                "remainingFraction": 0.9,
                                "resetTime": "2099-01-01T00:00:00Z",
                            },
                            {
                                "name": "weekly",
                                "remainingFraction": 0.4,
                                "resetTime": "2099-01-05T00:00:00Z",
                            },
                        ],
                    },
                    {"name": "Claude + GPT", "buckets": [{"name": "weekly", "usedPercent": 75}]},
                ]
            }
        }
    }
    windows = antigravity.parse_agy_usage(data, NOW)
    names = {w.name: w.used for w in windows}
    assert names["weekly:Gemini"] == pytest.approx(0.6)
    assert names["5h:Gemini"] == pytest.approx(0.1)
    assert names["weekly:Claude + GPT"] == pytest.approx(0.75)
    from agent_manager.models import ProviderUsage

    u = ProviderUsage(provider="antigravity", quality=Quality.EXACT, windows=windows)
    assert u.budget_window().used == pytest.approx(0.75)  # most constrained weekly bucket
    assert u.short_window().used == pytest.approx(0.1)


def test_antigravity_falls_back_to_agy(monkeypatch):
    monkeypatch.setattr(antigravity, "find_servers", lambda: [])
    monkeypatch.setattr(
        antigravity,
        "from_agy_cli",
        lambda at: antigravity.ProviderUsage(
            provider="antigravity", quality=Quality.EXACT, source="agy-cli-usage"
        ),
    )
    usage = antigravity.collect("antigravity", default_config().providers["antigravity"])
    assert usage.source == "agy-cli-usage"


def test_antigravity_merges_weekly_buckets_from_quota_summary(isolated_home, monkeypatch):
    srv = antigravity.LanguageServer(pid=1, csrf_token="t", ports=[5000])
    monkeypatch.setattr(antigravity, "find_servers", lambda: [srv])

    def fake_post(port, method, csrf, timeout=3.0):
        if method == "RetrieveUserQuotaSummary":
            return {
                "buckets": [
                    {
                        "id": "gemini-weekly",
                        "remainingFraction": 0.3,
                        "resetTime": "2099-01-05T00:00:00Z",
                    },
                    {
                        "id": "gemini-5h",
                        "remainingFraction": 0.96,
                        "resetTime": "2099-01-01T00:00:00Z",
                    },
                ]
            }
        return {
            "userStatus": {
                "cascadeModelConfigData": {
                    "clientModelConfigs": [
                        {
                            "label": "Gemini Flash",
                            "quotaInfo": {
                                "remainingFraction": 0.96,
                                "resetTime": "2099-01-01T00:00:00Z",
                            },
                        }
                    ]
                }
            }
        }

    monkeypatch.setattr(antigravity, "_post", fake_post)
    usage = antigravity.collect("antigravity", default_config().providers["antigravity"])
    assert usage.budget_window().name == "weekly:gemini-weekly"
    assert usage.budget_window().used == pytest.approx(0.7)
    assert usage.details["group_quota"].endswith("RetrieveUserQuotaSummary")


def test_antigravity_weekly_from_agy_when_server_lacks_it(isolated_home, monkeypatch):
    from agent_manager.models import ProviderUsage, Window

    srv = antigravity.LanguageServer(pid=1, csrf_token="t", ports=[5000])
    monkeypatch.setattr(antigravity, "find_servers", lambda: [srv])
    monkeypatch.setattr(
        antigravity,
        "_post",
        lambda port, method, csrf, timeout=3.0: (
            None
            if method == "RetrieveUserQuotaSummary"
            else {
                "clientModelConfigs": [
                    {"label": "Gemini Flash", "quotaInfo": {"remainingFraction": 0.9}}
                ]
            }
        ),
    )
    monkeypatch.setattr(
        antigravity,
        "from_agy_cli",
        lambda at: ProviderUsage(
            provider="antigravity", windows=[Window(name="weekly:Gemini weekly", used=0.5)]
        ),
    )
    usage = antigravity.collect("antigravity", default_config().providers["antigravity"])
    assert usage.budget_window().used == pytest.approx(0.5)
    assert usage.details["group_quota"] == "agy-cli-usage"


# ------------------------------------------------------------------ real payloads (Dec 2026)

FIXTURES = Path(__file__).parent / "fixtures"


def _fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_real_quota_summary_from_language_server():
    """RetrieveUserQuotaSummary as Antigravity 2.35.2 returned it on the owner's laptop."""
    windows = antigravity.parse_agy_usage(_fixture("antigravity_quota_summary.json"), NOW)
    by = {w.name: w for w in windows}
    assert set(by) == {"weekly:Gemini Models", "5h:Gemini Models"}
    weekly = by["weekly:Gemini Models"]
    assert weekly.used == pytest.approx(1 - 0.8040866)
    assert weekly.resets_at.isoformat() == "2026-12-08T13:56:56+00:00"
    assert weekly.length_seconds == 7 * 24 * 3600
    assert weekly.label == "Gemini Models · weekly"
    assert by["5h:Gemini Models"].used == pytest.approx(1 - 0.9570563)


def test_real_agy_usage_snake_case():
    """`agy --output-format json -p /usage` (agy 1.5.1) uses snake_case keys."""
    windows = antigravity.parse_agy_usage(_fixture("agy_usage.json"), NOW)
    by = {w.name: w for w in windows}
    assert set(by) == {"weekly:Gemini Models", "5h:Gemini Models"}
    assert by["weekly:Gemini Models"].used == pytest.approx(1 - 0.8040866255760193)
    assert by["5h:Gemini Models"].used == pytest.approx(0.0)
    from agent_manager.models import ProviderUsage

    u = ProviderUsage(provider="antigravity", quality=Quality.EXACT, windows=windows)
    assert u.budget_window().name == "weekly:Gemini Models"


def test_agy_cli_end_to_end_with_real_output(monkeypatch):
    monkeypatch.setattr(antigravity, "now", lambda: NOW)
    monkeypatch.delenv("AGM_DISABLE_CLI_PROBES")
    raw = (FIXTURES / "agy_usage.json").read_text(encoding="utf-8")
    monkeypatch.setattr(antigravity, "find_agy", lambda: "agy")
    monkeypatch.setattr(
        antigravity.subprocess,
        "run",
        lambda *a, **k: antigravity.subprocess.CompletedProcess(a, 0, stdout=raw, stderr=""),
    )
    monkeypatch.setattr(antigravity, "find_servers", lambda: [])
    usage = antigravity.collect("antigravity", default_config().providers["antigravity"])
    assert usage.quality == Quality.EXACT
    assert usage.source == "agy-cli-usage"
    assert usage.budget_window().used == pytest.approx(0.196, abs=0.001)


def test_agy_fixture_before_and_after_its_reset():
    """The same payload read after its reset time says nothing about the new window."""
    from agent_manager.models import ProviderUsage

    raw = _fixture("agy_usage.json")

    def weekly(at):
        usage = ProviderUsage(provider="antigravity", windows=antigravity.parse_agy_usage(raw, at))
        return usage.budget_window()

    assert weekly(NOW).used == pytest.approx(0.196, abs=0.001)
    assert weekly(NOW).resets_at > NOW
    late = weekly(NOW + timedelta(days=7))
    assert late.used == 0 and late.reset_inferred
    assert late.last_used == pytest.approx(0.196, abs=0.001)


def test_find_agy_in_gemini_bin(isolated_home, monkeypatch):
    monkeypatch.setattr(antigravity.shutil, "which", lambda name: None)
    monkeypatch.delenv("ANTIGRAVITY_CLI_PATH", raising=False)
    target = isolated_home / ".gemini" / "bin" / ("agy.exe" if os.name == "nt" else "agy")
    target.parent.mkdir(parents=True)
    target.write_text("")
    assert antigravity.find_agy() == str(target)


def test_stale_daemon_record_pid_is_ignored(isolated_home, monkeypatch):
    """A leftover hub_*.json whose PID now belongs to another process is not a server."""
    _write_hub(isolated_home, os.getpid())  # this pytest process: alive, not Antigravity
    monkeypatch.setattr(antigravity.psutil, "process_iter", lambda attrs=None: iter(()))
    assert antigravity.find_servers() == []


def test_claude_cli_usage_text():
    result = _fixture("claude_usage.json")["result"]
    windows = claude.parse_cli_usage(result, NOW)
    by = {w.name: w for w in windows}
    assert by["5h"].used == pytest.approx(0.37)
    assert by["weekly"].used == pytest.approx(0.74)
    # 1:30am Asia/Kolkata on Dec 5 = 20:00 UTC Dec 4 (local time if no tz database)
    assert by["weekly"].resets_at.day in (4, 5)
    assert by["weekly"].resets_at > NOW
    assert by["weekly"].length_seconds == 7 * 24 * 3600


def test_claude_cli_scoped_week_and_bare_time():
    text = (
        "Current session: 5% used · resets 9pm (UTC)\n"
        "Current week (all models): 10% used · resets Dec 9, 9:00am (UTC)\n"
        "Current week (Opus only): 40% used · resets Dec 9, 9:00am (UTC)\n"
    )
    by = {w.name: w for w in claude.parse_cli_usage(text, NOW)}
    assert by["weekly"].used == pytest.approx(0.10)
    assert by["weekly:Opus only"].used == pytest.approx(0.40)
    if (
        by["5h"].resets_at.tzinfo is not None
        and by["5h"].resets_at.utcoffset().total_seconds() == 0
    ):
        assert by["5h"].resets_at.hour == 21


def test_claude_reset_rolls_into_next_year():
    from datetime import datetime, timezone

    late_dec = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
    dt = claude.parse_reset_text("Jan 2, 1:00am (UTC)", late_dec)
    assert dt.year == 2027


def test_claude_collect_uses_cli_when_no_fresh_statusline(monkeypatch):
    monkeypatch.delenv("AGM_DISABLE_CLI_PROBES")
    raw = (FIXTURES / "claude_usage.json").read_text(encoding="utf-8")
    monkeypatch.setattr(claude, "find_claude", lambda: "claude")
    monkeypatch.setattr(
        claude.subprocess,
        "run",
        lambda *a, **k: claude.subprocess.CompletedProcess(a, 0, stdout=raw, stderr=""),
    )
    usage = claude.collect("claude", default_config().providers["claude"])
    assert usage.quality == Quality.EXACT
    assert usage.source == "claude-cli-usage"
    assert usage.window("weekly").used == pytest.approx(0.74)


def test_claude_cli_ignores_model_answers(monkeypatch):
    monkeypatch.delenv("AGM_DISABLE_CLI_PROBES")
    fake = json.dumps({"result": "Current week (all models): 1% used", "type": "result"})
    monkeypatch.setattr(claude, "find_claude", lambda: "claude")
    monkeypatch.setattr(
        claude.subprocess,
        "run",
        lambda *a, **k: claude.subprocess.CompletedProcess(a, 0, stdout=fake, stderr=""),
    )
    with pytest.raises(RuntimeError, match="local command"):
        claude.from_cli(NOW)


def test_claude_cli_usage_text_2_1_358():
    """The December 2026 wording: an extra part before the reset, and a year in the date."""
    from datetime import datetime, timezone

    at = datetime(2026, 12, 30, 18, 15, tzinfo=timezone.utc)
    by = {
        w.name: w
        for w in claude.parse_cli_usage(_fixture("claude_usage_2_1_358.json")["result"], at)
    }
    assert by["5h"].used == pytest.approx(0.09)
    assert by["weekly"].used == pytest.approx(0.18)
    text = "Current week (all models): 18% used · day 5 of 7 · resets Jan 2, 2027, 1:30am (UTC)"
    (week,) = claude.parse_cli_usage(text, at)
    assert week.resets_at.replace(tzinfo=None) == datetime(2027, 1, 2, 1, 30)
    (week,) = claude.parse_cli_usage("Current week (all models): 18% used · day 5 of 7", at)
    assert week.used == pytest.approx(0.18) and week.resets_at is None


def test_claude_reset_with_a_year_on_a_month_end():
    from datetime import datetime, timezone

    at = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
    dt = claude.parse_reset_text("Feb 1, 2027, 1:30am (UTC)", at)
    assert (dt.year, dt.month, dt.day) == (2027, 2, 1)


def test_agy_failure_is_reported_without_its_sign_in_link(monkeypatch):
    monkeypatch.delenv("AGM_DISABLE_CLI_PROBES")
    raw = (FIXTURES / "agy_usage_not_eligible.json").read_text(encoding="utf-8")
    monkeypatch.setattr(antigravity, "find_agy", lambda: "agy")
    monkeypatch.setattr(antigravity, "find_servers", lambda: [])
    monkeypatch.setattr(
        antigravity.subprocess,
        "run",
        lambda *a, **k: antigravity.subprocess.CompletedProcess(a, 1, stdout=raw, stderr=""),
    )
    usage = antigravity.collect("antigravity", default_config().providers["antigravity"])
    assert usage.quality == Quality.UNKNOWN
    assert "Verify your account to continue" in " ".join(usage.errors)
    assert "http" not in " ".join(usage.errors)
