"""Local one-click dashboard (stdlib HTTP server, bound to 127.0.0.1 only)."""

from __future__ import annotations

import json
import subprocess
import threading
import webbrowser
from datetime import date
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any

import yaml

from agent_manager import integrations, launcher, paths, service, store
from agent_manager import tasks as tasks_mod
from agent_manager.models import Task

_lock = threading.Lock()
UNREADABLE = (yaml.YAMLError, ValueError, TypeError, AttributeError, OSError)
ALLOWED_HOSTS = {"127.0.0.1", "localhost"}


class Handler(BaseHTTPRequestHandler):
    server_version = "agent-manager"

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet
        return

    # -------------------------------------------------------------- helpers
    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        return host in ALLOWED_HOSTS

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, data: Any, status: int = 200) -> None:
        self._send(status, json.dumps(data, default=str).encode(), "application/json")

    def _body(self) -> dict[str, Any]:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 100_000:
            return {}
        try:
            data = json.loads(self.rfile.read(n))
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    # -------------------------------------------------------------- routes
    def do_GET(self) -> None:  # noqa: N802
        if not self._host_ok():
            return self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain")
        if self.path in ("/", "/index.html"):
            html = resources.files("agent_manager").joinpath("web/index.html").read_bytes()
            return self._send(200, html, "text/html; charset=utf-8")
        if self.path == "/api/plan":
            try:
                with _lock:
                    plan = service.current_plan()
            except service.PlanUnavailable as exc:
                return self._json({"error": str(exc)}, 503)
            return self._json(plan.model_dump(mode="json"))
        if self.path == "/api/health":  # slow (asks the OS), so apart from the plan
            health = integrations.schedule_health().model_dump(mode="json")
            log = store.read_json(paths.refresh_log(), {}) or {}
            return self._json({"schedule": health, "refresh": log})
        if self.path == "/api/tasks":
            try:
                return self._json([t.model_dump(mode="json") for t in tasks_mod.load()])
            except UNREADABLE as exc:
                return self._json({"error": f"can't read {paths.tasks_file()}: {exc}"}, 503)
        self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

    def do_POST(self) -> None:  # noqa: N802
        # Custom header + host check: blocks cross-site requests and DNS rebinding.
        if not self._host_ok() or self.headers.get("X-AGM") != "1":
            return self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain")
        if self.path == "/api/schedule/enable":
            try:
                return self._json(integrations.enable_schedule().model_dump(mode="json"))
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                return self._json({"error": str(exc)}, 400)
        # Long-running agent calls stay outside the plan lock.
        if self.path in ("/api/route", "/api/ask", "/api/open", "/api/continue"):
            return self._agent_call()
        try:
            with _lock:
                if self.path == "/api/refresh":
                    agent = self._body().get("agent")
                    one = agent in launcher.AGENTS
                    plan = service.reread(agent) if one else service.refresh_plan()
                    return self._json(plan.model_dump(mode="json"))
                if self.path == "/api/tasks":
                    b = self._body()
                    if not str(b.get("title", "")).strip():
                        return self._json({"error": "title is required"}, 400)
                    dl = b.get("deadline") or None
                    t = Task(
                        title=str(b["title"]).strip(),
                        project=str(b.get("project") or "general").strip(),
                        priority=b.get("priority", "P2"),
                        deadline=date.fromisoformat(dl) if dl and len(dl) == 10 else dl,
                        size=b.get("size", "M"),
                        tier=b.get("tier", "mid"),
                        agents=[a for a in b.get("agents", []) if a],
                    )
                    tasks_mod.add(t)
                    plan = service.build_plan(refresh=False)
                    return self._json(plan.model_dump(mode="json"))
                if self.path.startswith("/api/tasks/"):
                    task_id = self.path.rsplit("/", 1)[1]
                    b = self._body()
                    status = b.get("status")
                    if status == "doing":
                        service.start_task(task_id)
                    elif status in ("done", "blocked"):
                        service.finish_task(task_id, status=status, note=b.get("note"))
                    elif status == "todo":
                        tasks_mod.update(task_id, status="todo")
                    else:
                        return self._json({"error": "bad status"}, 400)
                    plan = service.build_plan(refresh=False)
                    return self._json(plan.model_dump(mode="json"))
        except service.PlanUnavailable as exc:
            return self._json({"error": str(exc)}, 503)
        except (KeyError, ValueError) as exc:
            return self._json({"error": str(exc)}, 400)
        except UNREADABLE as exc:  # a file with a typo in it, or one another process is holding
            return self._json({"error": str(exc)}, 503)
        self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain")

    def _agent_call(self) -> None:
        b = self._body()
        prompt = str(b.get("prompt") or "").strip()
        tier = b.get("tier") if b.get("tier") in ("low", "mid", "high") else "low"
        agent = b.get("agent") if b.get("agent") in launcher.AGENTS else None
        try:
            if self.path == "/api/route":
                return self._json(service.route_ask(prompt, tier=tier, agent=agent))
            if self.path == "/api/continue":  # a preview; /api/open does the move
                return self._json(service.route_continue(str(b.get("task_id")), agent))
            if self.path == "/api/ask":
                if not prompt or agent is None:
                    return self._json({"error": "prompt and agent are required"}, 400)
                approved, route = service.check_ask(prompt, tier, agent, b.get("token"))
                if not approved:
                    return self._decide(route)
                result = launcher.run_headless(agent, route["model"], prompt)
                service.record_ask(route, result.ok)
                return self._json(launcher.as_dict(result))
            # /api/open: interactive session, optionally for a task (opens in its repo)
            if agent is None:
                return self._json({"error": "agent is required"}, 400)
            model = b.get("model") or None
            if b.get("task_id"):
                with _lock:
                    result = service.open_task(
                        str(b["task_id"]), agent, model, prompt, b.get("take_over") is True
                    )
                return self._json(launcher.as_dict(result))
            if prompt:
                approved, route = service.check_ask(prompt, tier, agent, b.get("token"))
                if not approved:
                    return self._decide(route)
                model = route["model"]
            result = launcher.open_session(agent, model, prompt or None, None)
            return self._json(launcher.as_dict(result))
        except KeyError as exc:
            return self._json({"error": str(exc)}, 404)
        except (RuntimeError, *UNREADABLE) as exc:
            return self._json({"error": str(exc)}, 400)

    def _decide(self, route: dict[str, Any]) -> None:
        """Nothing ran: the ask costs planned work, or things changed since it was approved."""
        error = "This needs your OK first" if route["ok"] else "; ".join(route["reasons"])
        self._json({"error": error, "route": route}, HTTPStatus.CONFLICT)


def serve(port: int = 7878, open_browser: bool = True) -> None:
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"Agent Manager dashboard: {url}  (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
