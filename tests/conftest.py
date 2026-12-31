from __future__ import annotations

import json
import os
import tempfile
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer

import pytest

from agent_manager import launcher, paths
from agent_manager.config import Config, ProjectConfig, default_config
from agent_manager.models import ProviderUsage, Quality, Window

# Baseline for the whole test process, under the per-test fixture below. If a test drops its
# monkeypatched environment (`monkeypatch.undo()` does), it must land here and not in the
# developer's real ~/.agent-manager.
_SANDBOX = tempfile.mkdtemp(prefix="agm-tests-")
os.environ.update(
    AGM_HOME=os.path.join(_SANDBOX, "agm"),
    HOME=_SANDBOX,
    USERPROFILE=_SANDBOX,
    AGM_DISABLE_CLI_PROBES="1",
)

UTC = timezone.utc
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
WEEK = 7 * 24 * 3600


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Every test gets its own AGM_HOME and user home, so nothing touches the real machine."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("AGM_HOME", str(tmp_path / "agm"))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("AGM_DISABLE_CLI_PROBES", "1")  # never run the real claude / agy
    # The same agents on every machine, whatever is installed on it.
    monkeypatch.setattr(launcher, "find_binary", lambda agent: f"/fake/{agent}")
    (tmp_path / "agm" / "state").mkdir(parents=True)
    return home


def sub_usage(
    name: str,
    used: float,
    days_left: float,
    short: float | None = None,
    quality: Quality = Quality.EXACT,
) -> ProviderUsage:
    windows = [
        Window(
            name="weekly", used=used, resets_at=NOW + timedelta(days=days_left), length_seconds=WEEK
        )
    ]
    if short is not None:
        windows.append(
            Window(
                name="5h", used=short, resets_at=NOW + timedelta(hours=2), length_seconds=5 * 3600
            )
        )
    return ProviderUsage(
        provider=name, quality=quality, source="test", fetched_at=NOW, windows=windows
    )


def make_config(providers=("claude", "codex"), **projects: ProjectConfig) -> Config:
    cfg = default_config()
    for name, p in cfg.providers.items():
        p.enabled = name in providers
    cfg.projects.update(projects)
    return cfg


@pytest.fixture
def dashboard_url():
    from agent_manager.dashboard import Handler

    paths.ensure_home()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def request(url, body=None, header=True):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    req.add_header("Content-Type", "application/json")
    if header:
        req.add_header("X-AGM", "1")
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.status, json.loads(r.read() or b"null") if "json" in r.headers[
            "Content-Type"
        ] else r.read()
