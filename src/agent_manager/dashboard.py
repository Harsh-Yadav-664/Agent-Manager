"""Local one-click dashboard (stdlib HTTP server, bound to 127.0.0.1 only)."""

from __future__ import annotations

import contextlib
import json
import subprocess
import threading
import webbrowser
from collections.abc import Callable
from datetime import date, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from agent_manager import (
    agents,
    appstate,
    backup,
    integrations,
    launcher,
    paths,
    review,
    service,
    sessions,
    settings,
    store,
)
from agent_manager import config as config_mod
from agent_manager import tasks as tasks_mod
from agent_manager.models import Task

_lock = threading.Lock()
CSP = "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; base-uri 'none'"
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
}
UNREADABLE = (yaml.YAMLError, ValueError, TypeError, AttributeError, OSError)
ALLOWED_HOSTS = {"127.0.0.1", "localhost"}


# ------------------------------------------------------------------ what the page can read and do


class _Reader:
    """Re-reads agents in the background, one run at a time, so the page never waits for them."""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._guard = threading.Lock()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, everything: bool = False) -> None:
        with self._guard:
            if not self.running:
                target = service.refresh_plan if everything else service.read_due_agents
                self._thread = threading.Thread(target=self._run, args=(target,), daemon=True)
                self._thread.start()

    @staticmethod
    def _run(target: Callable[[], Any]) -> None:
        # The page asks for the plan again and gets any lasting problem from there.
        with contextlib.suppress(Exception):
            target()


reader = _Reader()


def _state() -> dict[str, Any]:
    with _lock:
        plan, due = service.plan_without_waiting()
    if due:
        reader.start()
    return {
        "plan": plan.model_dump(mode="json"),
        "tasks": [t.model_dump(mode="json") for t in tasks_mod.load()],
        "refreshing": reader.running,
        "sessions": sessions.current(),
        "projects": sorted(config_mod.load().projects),
        "ready": appstate.onboarded(),
    }


def _task_fields(b: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in b.items() if k != "id"}
    if "title" in out:
        out["title"] = str(out["title"] or "").strip()
        if not out["title"]:
            raise ValueError("Give the task a title")
    if "project" in out:
        out["project"] = str(out["project"] or "").strip() or "general"
    if "deadline" in out:
        due = out["deadline"] or None
        out["deadline"] = date.fromisoformat(due) if due and len(due) == 10 else due
    if "agents" in out:
        out["agents"] = [a for a in out["agents"] or [] if a]
    return out


def _add(b: dict[str, Any]) -> dict[str, Any]:
    t = Task(**_task_fields({"title": "", **b}))
    tasks_mod.add(t)
    return t.model_dump(mode="json")


def _edit(b: dict[str, Any]) -> None:
    tasks_mod.edit(str(b.get("id")), _task_fields(b))


def _delete(b: dict[str, Any]) -> None:
    if tasks_mod.remove(str(b.get("id"))) is None:
        raise KeyError("That task is already gone")


def _status(b: dict[str, Any]) -> None:
    task_id, status = str(b.get("id")), b.get("status")
    if status == "doing":
        service.start_task(task_id)
    elif status in ("done", "blocked"):
        service.finish_task(task_id, status=status, note=b.get("note") or None)
    elif status == "todo":
        tasks_mod.update(task_id, status="todo")
    else:
        raise ValueError("unknown status")


def _settings(b: dict[str, Any]) -> None:
    settings.update(b)


def _app(b: dict[str, Any]) -> None:
    if "alerts" in b:
        appstate.set_alerts(b["alerts"] is True)
    if "autostart" in b:
        appstate.set_autostart(b["autostart"] is True)
    if "watching" in b:
        sessions.watch(b["watching"] is True)


def _setup(b: dict[str, Any]) -> None:
    appstate.finish_setup(b.get("agents") or {})


def _link(b: dict[str, Any]) -> dict[str, Any]:
    project, repo = str(b.get("project") or "").strip(), str(b.get("repo") or "").strip()
    if not project or not repo:
        raise ValueError("Choose a folder")
    changed = service.link_project(Path(repo), project)
    return {"changed": changed}


def _manual(b: dict[str, Any]) -> None:
    agent = str(b.get("agent"))
    if agent not in config_mod.load().providers:
        raise KeyError(f"no agent named {agent}")
    if b.get("clear"):
        store.clear_manual(agent)
        return
    data: dict[str, Any] = {}
    for key, top in (("weekly_pct", 100), ("five_hour_pct", 100), ("spent_usd", None)):
        if b.get(key) not in (None, ""):
            data[key] = float(b[key])
            if not 0 <= data[key] <= (top or float("inf")):
                raise ValueError("Use a number from 0 to 100" if top else "Use a positive amount")
    for key in ("weekly_resets_at", "five_hour_resets_at"):
        if b.get(key):
            data[key] = datetime.fromisoformat(b[key]).astimezone().isoformat()
    if not data:
        raise ValueError("Enter how much is used")
    store.set_manual(agent, data)


def _agent_save(b: dict[str, Any]) -> dict[str, Any]:
    definition = agents.Definition.model_validate(b.get("agent") or {})
    name = agents.save(definition, str(b["id"]) if b.get("id") else None)
    reader.start(everything=True)
    return {"id": name}


def _agent_parse(b: dict[str, Any]) -> dict[str, Any]:
    return agents.parse_shared(str(b.get("text") or "")).model_dump(exclude_none=True)


def _backup(b: dict[str, Any]) -> dict[str, Any]:
    with store.locked():
        return {"name": backup.create()}


def _restore(b: dict[str, Any]) -> dict[str, Any]:
    return {"saved": backup.restore(str(b.get("name")))}


def _refresh_in_background(b: dict[str, Any]) -> None:
    reader.start(everything=True)


def _show(b: dict[str, Any]) -> None:
    if appstate.show is None:
        raise OSError("this isn't the desktop app")
    appstate.show()


def _quit(b: dict[str, Any]) -> None:
    if appstate.quit_app is None:
        raise OSError("this isn't the desktop app")
    threading.Timer(0.2, appstate.quit_app).start()  # after this answer is sent


def _pick_folder(b: dict[str, Any]) -> dict[str, Any]:
    if appstate.pick_folder is None:
        raise OSError("this isn't the desktop app")
    return {"folder": appstate.pick_folder(str(b.get("start") or ""))}


READS: dict[str, Callable[[], Any]] = {
    "/api/state": _state,
    "/api/app": appstate.info,
    "/api/review": review.review,
}
ACTIONS: dict[str, Callable[[dict[str, Any]], Any]] = {
    "/api/task/add": _add,
    "/api/task/edit": _edit,
    "/api/task/delete": _delete,
    "/api/task/status": _status,
    "/api/session/dismiss": lambda b: sessions.dismiss(str(b.get("id"))),
    "/api/settings": _settings,
    "/api/app": _app,
    "/api/setup": _setup,
    "/api/link": _link,
    "/api/connect": lambda b: {"message": integrations.connect(str(b.get("agent")))},
    "/api/manual": _manual,
    "/api/backup": _backup,
    "/api/agent/save": _agent_save,
    "/api/agent/parse": _agent_parse,
    "/api/agent/remove": lambda b: agents.remove(str(b.get("id"))),
    "/api/agent/share": lambda b: {"text": agents.shared(str(b.get("id")))},
    "/api/restore": _restore,
    "/api/show": _show,
    "/api/quit": _quit,
    "/api/pick-folder": _pick_folder,
    "/api/read": _refresh_in_background,
}


def plain(exc: Exception) -> str:
    """A pydantic error as one readable line; other errors as they are."""
    if isinstance(exc, ValidationError):
        first = exc.errors()[0]
        if exc.title == "Definition":
            return agents.plain(exc)
        where = " ".join(str(x).replace("_", " ") for x in first["loc"][-2:])
        return f"{where}: {first['msg']}".removeprefix(": ")
    return str(exc)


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
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", CSP)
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
        if self.path in FILES:
            name, ctype = FILES[self.path]
            data = resources.files("agent_manager").joinpath("web", name).read_bytes()
            return self._send(200, data, ctype)
        if self.path in READS:
            try:
                return self._json(READS[self.path]())
            except (service.PlanUnavailable, *UNREADABLE) as exc:
                return self._json({"error": str(exc)}, 503)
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
        if self.path in ACTIONS:
            try:
                return self._json(ACTIONS[self.path](self._body()) or {"ok": True})
            except KeyError as exc:
                return self._json({"error": str(exc.args[0])}, 404)
            except (service.PlanUnavailable, yaml.YAMLError) as exc:
                return self._json({"error": str(exc)}, 503)
            except (ValidationError, ValueError, TypeError) as exc:
                return self._json({"error": plain(exc)}, 400)
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                return self._json({"error": str(exc)}, 400)
        # Long-running agent calls stay outside the plan lock.
        if self.path in ("/api/route", "/api/ask", "/api/open", "/api/continue"):
            return self._agent_call()
        try:
            with _lock:
                if self.path == "/api/refresh":
                    agent = self._body().get("agent")
                    one = agent in config_mod.load().enabled_providers()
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
        use = "ask" if self.path == "/api/ask" or b.get("use") == "ask" else "open"
        try:
            can = launcher.startable(config_mod.load(), use)
            agent = b.get("agent") if b.get("agent") in can else None
            if self.path == "/api/route":
                return self._json(service.route_ask(prompt, tier=tier, agent=agent, use=use))
            if self.path == "/api/continue":  # a preview; /api/open does the move
                return self._json(service.route_continue(str(b.get("task_id")), agent))
            if self.path == "/api/ask":
                if not prompt or agent is None:
                    return self._json({"error": "prompt and agent are required"}, 400)
                approved, route = service.check_ask(prompt, tier, agent, b.get("token"), use)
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
                approved, route = service.check_ask(prompt, tier, agent, b.get("token"), use)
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


def start_server(port: int = 0) -> ThreadingHTTPServer:
    """A server for this computer only. Port 0 picks a free one. The caller runs it."""
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    return httpd


def serve(port: int = 7878, open_browser: bool = True) -> None:
    httpd = start_server(port)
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
