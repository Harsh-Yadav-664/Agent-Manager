"""Antigravity usage via the local language server (read-only, on 127.0.0.1).

We never call Google's cloud endpoints with Antigravity's OAuth client: Google states that
third-party access with a personal Antigravity login is not permitted. The local probe only
works while Antigravity (or `agy`) is running; otherwise we fall back to manual readings.
"""

from __future__ import annotations

import re
import warnings
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import httpx
import psutil

from agent_manager.config import ProviderConfig
from agent_manager.models import ProviderUsage, Quality, Window, now
from agent_manager.providers import manual
from agent_manager.providers._util import dig, parse_time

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
        servers.append(
            LanguageServer(
                pid=proc.info["pid"], csrf_token=_arg(cmdline, "--csrf_token"), ports=ports
            )
        )
    return servers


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
    for server in servers:
        for port in server.ports[:8]:
            for method in ("GetUserStatus", "GetCommandModelConfigs"):
                data = _post(port, method, server.csrf_token)
                if not data:
                    continue
                windows, plan = parse_user_status(data, at)
                if windows:
                    return ProviderUsage(
                        provider="antigravity",
                        quality=Quality.EXACT,
                        source=f"language-server:{method}",
                        windows=windows,
                        plan_name=plan,
                    )
    raise RuntimeError("language server found but no quota response on its ports")


def collect(name: str, cfg: ProviderConfig) -> ProviderUsage:
    at = now()
    errors: list[str] = []
    result: ProviderUsage | None = None
    try:
        result = from_language_server(at)
    except Exception as exc:
        errors.append(f"local language server: {exc}")
    if result is None:
        result = manual.from_manual(name, cfg)
    if result is None:
        return manual.unknown(name, cfg, errors)
    result.provider = name
    if result.quality != Quality.EXACT:
        result.errors = errors
    return result
