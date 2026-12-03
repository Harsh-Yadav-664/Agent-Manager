"""Antigravity usage via the local language server (read-only, on 127.0.0.1).

We never call Google's cloud endpoints with Antigravity's OAuth client: Google states that
third-party access with a personal Antigravity login is not permitted. Order:
1. local language server, token from --csrf_token (<= 2.33) or the app's own discovery
   record ~/.gemini/antigravity/daemon/hub_<port>.json (2.34+, desktop app and agy);
2. the official `agy --output-format json -p /usage` command;
3. manual readings.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import warnings
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import psutil

from agent_manager import paths
from agent_manager.config import ProviderConfig
from agent_manager.models import ProviderUsage, Quality, Window, now
from agent_manager.providers import manual
from agent_manager.providers._util import dig, parse_time

AGY_TIMEOUT = 40
RPC_PREFIX = "/exa.language_server_pb.LanguageServerService/"
METADATA = {
    "metadata": {
        "ideName": "antigravity",
        "extensionName": "antigravity",
        "ideVersion": "unknown",
        "locale": "en",
    }
}


@dataclass
class LanguageServer:
    pid: int
    csrf_token: str | None
    ports: list[int] = field(default_factory=list)
    source: str = "cmdline"


def _arg(cmdline: list[str], flag: str) -> str | None:
    for i, part in enumerate(cmdline):
        if part == flag and i + 1 < len(cmdline):
            return cmdline[i + 1]
        if part.startswith(flag + "="):
            return part.split("=", 1)[1]
    return None


def is_antigravity_server(name: str, cmdline: list[str]) -> bool:
    if "language_server" not in (name or "").lower():
        return False
    joined = " ".join(cmdline).lower()
    app_dir = (_arg(cmdline, "--app_data_dir") or "").lower()
    return (
        app_dir.startswith("antigravity")
        or re.search(r"[\\/]antigravity[\\/ ]", joined) is not None
        or "agy" in app_dir
    )


def _listening_ports(pid: int) -> list[int]:
    ports: set[int] = set()
    try:
        proc = psutil.Process(pid)
        getter = getattr(proc, "net_connections", None) or proc.connections
        conns = getter(kind="tcp")
    except (psutil.Error, OSError):
        try:
            conns = [c for c in psutil.net_connections(kind="tcp") if c.pid == pid]
        except (psutil.Error, OSError):
            conns = []
    for c in conns:
        if c.status == psutil.CONN_LISTEN and c.laddr:
            ports.add(c.laddr.port)
    return sorted(ports)


SAFE_DIR = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def daemon_dirs(app_data_dir: str | None = None) -> list[Path]:
    """Folders where Antigravity 2.34+ writes its local discovery records."""
    names = []
    for n in (app_data_dir, "antigravity"):
        if n and SAFE_DIR.match(n) and ".." not in n and n not in names:
            names.append(n)
    return [paths.user_home() / ".gemini" / n / "daemon" for n in names]


def read_daemon_records(app_data_dir: str | None = None) -> list[dict[str, Any]]:
    """Read hub_<port>.json / ls_<id>.json records (pid, httpsPort, httpPort, csrfToken).

    Antigravity 2.34+ no longer puts --csrf_token on the language server's command line; the
    app and the `agy` CLI publish the local endpoint and token in these files instead.
    """
    records: list[dict[str, Any]] = []
    for d in daemon_dirs(app_data_dir):
        if not d.is_dir():
            continue
        files = sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for f in files:
            if not (f.name.startswith("hub_") or f.name.startswith("ls_")):
                continue
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            token = data.get("csrfToken") if isinstance(data, dict) else None
            if not isinstance(token, str) or not token or any(ord(c) < 32 for c in token):
                continue
            data["_file"] = f.name
            records.append(data)
    return records


def _record_ports(rec: dict[str, Any]) -> list[int]:
    out = []
    for key in ("httpsPort", "httpPort"):
        v = rec.get(key)
        if isinstance(v, int) and 0 < v < 65536:
            out.append(v)
    return out


def _attach_daemon_record(server: LanguageServer, app_data_dir: str | None) -> None:
    """Fill in token + ports for a token-less server from its discovery record."""
    records = read_daemon_records(app_data_dir)
    listening = set(server.ports)
    match = next((r for r in records if r.get("pid") == server.pid), None)
    if match is None:
        match = next((r for r in records if listening & set(_record_ports(r))), None)
    if match is None:
        return
    server.csrf_token = match["csrfToken"]
    server.source = f"daemon:{match['_file']}"
    preferred = _record_ports(match)
    server.ports = preferred + [p for p in server.ports if p not in preferred]


def find_servers() -> list[LanguageServer]:
    servers: list[LanguageServer] = []
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = proc.info.get("name") or ""
            cmdline = proc.info.get("cmdline") or []
        except (psutil.Error, OSError):
            continue
        if not is_antigravity_server(name, cmdline):
            continue
        ports = _listening_ports(proc.info["pid"])
        ext = _arg(cmdline, "--extension_server_port")
        if ext and ext.isdigit():
            # The RPC port is usually near the extension port; try it last.
            ports += [p for p in (int(ext) + 1, int(ext)) if p not in ports]
        server = LanguageServer(
            pid=proc.info["pid"], csrf_token=_arg(cmdline, "--csrf_token"), ports=ports
        )
        if not server.csrf_token:
            _attach_daemon_record(server, _arg(cmdline, "--app_data_dir"))
        servers.append(server)
    if not servers:
        # Process listing can be restricted; live discovery records still identify the hub.
        for rec in read_daemon_records():
            pid = rec.get("pid")
            if isinstance(pid, int) and psutil.pid_exists(pid):
                servers.append(
                    LanguageServer(
                        pid=pid,
                        csrf_token=rec["csrfToken"],
                        ports=_record_ports(rec),
                        source=f"daemon:{rec['_file']}",
                    )
                )
    return servers


# ------------------------------------------------------------------ agy CLI (official /usage)


def find_agy() -> str | None:
    found = shutil.which("agy") or shutil.which("agy.exe")
    if found:
        return found
    env = os.environ.get("ANTIGRAVITY_CLI_PATH")
    candidates = [Path(env)] if env else []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        base = Path(local)
        candidates += [
            base / "agy" / "bin" / "agy.exe",
            base / "Antigravity" / "agy.exe",
            base / "Programs" / "Antigravity" / "resources" / "bin" / "agy.exe",
        ]
    candidates += [paths.user_home() / ".local" / "bin" / "agy"]
    return next((str(c) for c in candidates if c.is_file()), None)


def _window_from_group(label: str, item: dict[str, Any], at: datetime) -> Window | None:
    used: float | None = None
    if item.get("remainingFraction") is not None:
        used = 1 - float(item["remainingFraction"])
    else:
        for key in ("remainingPercent", "percentRemaining", "remaining_percent"):
            if item.get(key) is not None:
                used = 1 - float(item[key]) / 100
                break
        else:
            for key in ("usedPercent", "percentUsed", "used_percent", "utilization"):
                if item.get(key) is not None:
                    used = float(item[key]) / 100
                    break
    if used is None:
        return None
    resets = None
    for key in ("resetTime", "resetsAt", "resetAt", "reset_at", "resets_at"):
        resets = parse_time(item.get(key))
        if resets:
            break
    if resets is not None and resets <= at:
        used, resets = 0.0, None
    low = label.lower().replace(" ", "")
    if "week" in low:
        prefix = "weekly:"
    elif "5h" in low or "fivehour" in low or "5-hour" in low:
        prefix = "5h:"
    else:
        prefix = "model:"
    return Window(name=prefix + label, used=used, resets_at=resets, label=label)


def parse_agy_usage(data: Any, at: datetime) -> list[Window]:
    """Walk agy's JSON and turn every labelled quota entry into a window."""
    windows: list[Window] = []

    def walk(obj: Any, parent_label: str = "") -> None:
        if isinstance(obj, dict):
            label = next(
                (
                    str(obj[k])
                    for k in ("label", "name", "displayName", "group", "id")
                    if isinstance(obj.get(k), str) and obj.get(k)
                ),
                "",
            )
            full = f"{parent_label} {label}".strip() if label else parent_label
            w = _window_from_group(full, obj, at) if full else None
            if w is not None:
                windows.append(w)
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    walk(v, full)
        elif isinstance(obj, list):
            for v in obj:
                walk(v, parent_label)

    walk(data)
    seen: set[str] = set()
    return [w for w in windows if not (w.name in seen or seen.add(w.name))]


def _group_windows(windows: list[Window]) -> list[Window]:
    return [w for w in windows if w.name.startswith(("weekly:", "5h:"))]


def has_weekly(usage: ProviderUsage) -> bool:
    return any(w.name == "weekly" or w.name.startswith("weekly:") for w in usage.windows)


def from_agy_cli(at: datetime) -> ProviderUsage | None:
    binary = find_agy()
    if not binary:
        raise FileNotFoundError("agy CLI not found")
    env = {**os.environ, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    out = subprocess.run(
        [binary, "--output-format", "json", "-p", "/usage"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=AGY_TIMEOUT,
        env=env,
        check=False,
    )
    text = out.stdout.strip()
    data = None
    for candidate in (text, *reversed(text.splitlines())):
        try:
            data = json.loads(candidate)
            break
        except ValueError:
            continue
    if data is None:
        raise RuntimeError(f"agy /usage gave no JSON (exit {out.returncode})")
    windows = parse_agy_usage(data, at)
    if not windows:
        raise RuntimeError("agy /usage JSON had no quota entries")
    return ProviderUsage(
        provider="antigravity", quality=Quality.EXACT, source="agy-cli-usage", windows=windows
    )


def _post(port: int, method: str, csrf: str | None, timeout: float = 3.0) -> dict[str, Any] | None:
    headers = {"Content-Type": "application/json", "Connect-Protocol-Version": "1"}
    if csrf:
        headers["x-codeium-csrf-token"] = csrf
    for scheme in ("https", "http"):
        url = f"{scheme}://127.0.0.1:{port}{RPC_PREFIX}{method}"
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                # Self-signed certificate on a loopback-only server.
                resp = httpx.post(
                    url, json=METADATA, headers=headers, timeout=timeout, verify=False
                )
        except httpx.HTTPError:
            continue
        if resp.status_code == 200:
            try:
                return resp.json()
            except ValueError:
                return None
    return None


def parse_user_status(data: dict[str, Any], at: datetime) -> tuple[list[Window], str | None]:
    root = data.get("userStatus", data)
    configs = dig(root, "cascadeModelConfigData", "clientModelConfigs") or data.get(
        "clientModelConfigs"
    )
    windows: list[Window] = []
    for cfg in configs or []:
        if not isinstance(cfg, dict):
            continue
        label = cfg.get("label") or dig(cfg, "modelOrAlias", "model")
        quota = cfg.get("quotaInfo")
        if not label or not isinstance(quota, dict):
            continue
        remaining = quota.get("remainingFraction")
        resets = parse_time(quota.get("resetTime"))
        # proto3 omits zero values: no fraction but a reset time means exhausted.
        if remaining is None:
            remaining = 0.0 if resets else 1.0
        if resets is not None and resets <= at:
            remaining, resets = 1.0, None
        windows.append(
            Window(
                name=f"model:{label}", used=1.0 - float(remaining), resets_at=resets, label=label
            )
        )
    plan = dig(root, "planStatus", "planInfo", "planName")
    return windows, plan


def from_language_server(at: datetime) -> ProviderUsage | None:
    servers = find_servers()
    if not servers:
        raise RuntimeError("Antigravity is not running (no language server found)")
    tokenless = 0
    for server in servers:
        if not server.csrf_token:
            tokenless += 1
            continue
        for port in server.ports[:8]:
            for method in ("GetUserStatus", "GetCommandModelConfigs"):
                data = _post(port, method, server.csrf_token)
                if not data:
                    continue
                windows, plan = parse_user_status(data, at)
                if windows:
                    details: dict[str, Any] = {"token_source": server.source}
                    # Per-model entries only carry the short window; the group buckets
                    # (Gemini / Claude+GPT, 5h and weekly) come from the quota summary.
                    summary = _post(port, "RetrieveUserQuotaSummary", server.csrf_token)
                    groups = _group_windows(parse_agy_usage(summary, at)) if summary else []
                    if groups:
                        windows += groups
                        details["group_quota"] = "language-server:RetrieveUserQuotaSummary"
                    return ProviderUsage(
                        provider="antigravity",
                        quality=Quality.EXACT,
                        source=f"language-server:{method}",
                        windows=windows,
                        plan_name=plan,
                        details=details,
                    )
    if tokenless == len(servers):
        raise RuntimeError(
            "language server found but its local token is not available "
            "(no --csrf_token and no matching ~/.gemini/antigravity/daemon/hub_*.json)"
        )
    raise RuntimeError("language server found but no quota response on its ports")


def collect(name: str, cfg: ProviderConfig) -> ProviderUsage:
    at = now()
    errors: list[str] = []
    result: ProviderUsage | None = None
    for label, source in (
        ("local language server", from_language_server),
        ("agy /usage", from_agy_cli),
    ):
        try:
            result = source(at)
        except Exception as exc:
            errors.append(f"{label}: {exc}")
        if result is not None:
            break
    if (
        result is not None
        and result.source.startswith("language-server")
        and not has_weekly(result)
    ):
        # Weekly buckets missing from the local server: take them from the official CLI.
        try:
            extra = _group_windows(from_agy_cli(at).windows)
        except Exception as exc:
            extra = []
            errors.append(f"agy /usage (weekly buckets): {exc}")
        if extra:
            result.windows += extra
            result.details["group_quota"] = "agy-cli-usage"
        else:
            result.details["note"] = (
                "Antigravity's weekly limit was not readable; planning against per-model "
                "5-hour windows. Install the agy CLI for weekly buckets."
            )
    if result is None:
        result = manual.from_manual(name, cfg)
    if result is None:
        return manual.unknown(name, cfg, errors)
    result.provider = name
    if result.quality != Quality.EXACT:
        result.errors = errors
    return result
