"""The desktop app: the dashboard in its own window, a tray icon, and alerts while it runs."""

from __future__ import annotations

import contextlib
import json
import os
import platform
import re
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from collections.abc import Callable
from importlib import resources
from pathlib import Path
from typing import IO, Any

from agent_manager import alerts, appstate, dashboard, paths, service, sessions, store
from agent_manager import config as config_mod
from agent_manager.models import Freshness, now
from agent_manager.planner import Plan

NAME = "Agent Manager"
CHECK_EVERY = 15 * 60  # seconds between readings
LISTEN_EVERY = 10  # seconds between looks at what sessions have reported
WINDOWS = platform.system() == "Windows"
# Microsoft's id for the WebView2 runtime, which draws the window on Windows.
WEBVIEW2 = r"Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"


# ------------------------------------------------------------------ one app at a time


class OnlyOne:
    """Held by the running app. The operating system drops the lock if the app dies."""

    def __init__(self) -> None:
        self._file: IO[bytes] | None = None

    def take(self) -> bool:
        path = paths.state_dir() / "app.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = path.open("a+b")
        if not store._try_lock(fh):
            fh.close()
            return False
        self._file = fh
        return True

    def release(self) -> None:
        if self._file is not None:
            with contextlib.suppress(OSError):
                store._unlock(self._file)
            self._file.close()
            self._file = None


def _port_file() -> Path:
    return paths.state_dir() / "app-port.json"


def _tell_running(action: str) -> bool:
    port = (store.read_json(_port_file(), {}) or {}).get("port")
    if not port:
        return False
    req = urllib.request.Request(
        f"http://127.0.0.1:{int(port)}/api/{action}", data=b"{}", headers={"X-AGM": "1"}
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with contextlib.suppress(OSError), opener.open(req, timeout=3) as r:
        return r.status == 200
    return False


def show_running(tries: int = 20) -> bool:
    """Bring the app that is already running to the front."""
    for left in range(tries, 0, -1):  # it may still be starting
        if _tell_running("show"):
            return True
        if left > 1:
            time.sleep(0.25)
    return False


def stop_running(wait: float = 10) -> bool:
    """Close the running app and wait until it is gone. True when none is left."""
    _tell_running("quit")
    only = OnlyOne()
    end = time.monotonic() + wait
    while not only.take():
        if time.monotonic() > end:
            return False
        time.sleep(0.1)
    only.release()
    return True


def end_other_copies() -> int:
    """Before an update or uninstall: end what still runs from this installed folder, such as the
    MCP server an agent started. Windows can't replace a program that is running.

    The installer must not do this itself: it would send Ctrl+C to the whole console, and that
    ends the agent too.
    """
    if not getattr(sys, "frozen", False):
        return 0
    import psutil

    def folder_of(exe: str) -> str:
        return os.path.normcase(os.path.dirname(os.path.abspath(exe)))

    folder, ours = folder_of(sys.executable), []
    for p in psutil.process_iter():
        with contextlib.suppress(psutil.Error, OSError):
            if p.pid != os.getpid() and folder_of(p.exe()) == folder:
                ours.append(p)
    left = _still_running(ours, 3)  # the app itself may be on its way out
    for p in left:
        with contextlib.suppress(psutil.Error, OSError):
            p.terminate()
    _still_running(left, 5)
    return len(left)


def _still_running(processes: list[Any], wait: float) -> list[Any]:
    """Those left after `wait` seconds. Not psutil.wait_procs: Windows denies access to a process
    that is just ending, and that one error would leave all the others running."""
    end = time.monotonic() + wait
    while (left := [p for p in processes if p.is_running()]) and time.monotonic() < end:
        time.sleep(0.1)
    return left


# ------------------------------------------------------------------ what the tray says


def glance(plan: Plan | None) -> str:
    """One line for the tray tooltip. Windows shows at most 127 characters."""
    parts = []
    for s in plan.providers if plan else []:
        known = s.used is not None and s.freshness != Freshness.RESET_UNVERIFIED.value
        left = f"{max(0.0, 1 - s.used) * 100:.0f}% left" if known else "not read"
        parts.append(f"{s.name.split(' (')[0]} {left}")
    return (" · ".join(parts) or NAME)[:127]


def for_app(text: str) -> str:
    """Alerts name commands for people in a terminal. In the app, there are buttons."""
    return re.sub(r"`agm continue \S+` moves it\.", "Open Agent Manager to move it.", text)


# ------------------------------------------------------------------ the app


def _icon_path() -> str:
    return str(resources.files("agent_manager").joinpath("web", "icon.ico"))


def has_webview2() -> bool:
    if not WINDOWS:
        return True
    import winreg

    for root, prefix in (
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node"),
        (winreg.HKEY_LOCAL_MACHINE, "SOFTWARE"),
        (winreg.HKEY_CURRENT_USER, "Software"),
    ):
        with contextlib.suppress(OSError), winreg.OpenKey(root, rf"{prefix}\{WEBVIEW2}") as key:
            if winreg.QueryValueEx(key, "pv")[0] not in ("", "0.0.0.0"):
                return True
    return False


def _signing_out() -> bool:
    """Windows is shutting down or signing out: a window that refuses to close would block it."""
    if not WINDOWS:
        return False
    import ctypes

    return bool(ctypes.windll.user32.GetSystemMetrics(0x2000))  # SM_SHUTTINGDOWN


class App:
    def __init__(self, hidden: bool = False) -> None:
        self.hidden = hidden
        self.window: Any = None
        self.tray: Any = None
        self.stopping = threading.Event()
        self.server = dashboard.start_server()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"

    # -------------------------------------------------------------- window
    def show(self) -> None:
        if self.window is None:
            webbrowser.open(self.url)
            return
        self.window.show()
        self.window.restore()

    def pick_folder(self, start: str) -> str | None:
        if self.window is None:
            raise OSError("no window to ask in")
        import webview

        start = start if start and os.path.isdir(start) else str(Path.home())
        chosen = self.window.create_file_dialog(webview.FileDialog.FOLDER, directory=start)
        return str(chosen[0]) if chosen else None

    def _closing(self) -> bool:
        """The X hides the window when there is a tray icon to bring it back with."""
        if self.stopping.is_set() or self.tray is None or _signing_out():
            self.stopping.set()
            return True
        # Not from inside the window's own event: that would wait for itself.
        threading.Thread(target=self._hide, daemon=True).start()
        return False

    def _hide(self) -> None:
        self.window.hide()
        if not appstate.flags().get("told_tray"):
            appstate.set_flags(told_tray=True)
            self.notify(NAME, "Still running here. Right-click the icon to quit.")

    # -------------------------------------------------------------- tray
    def _start_tray(self) -> None:
        if platform.system() == "Darwin":  # a tray icon and a window both want the main thread
            return
        try:
            import pystray
            from PIL import Image

            menu = pystray.Menu(
                pystray.MenuItem("Open", lambda *_: self.show(), default=True),
                pystray.MenuItem("Read quota again", lambda *_: self._look(everything=True)),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Quit", lambda *_: self.quit()),
            )
            tray = pystray.Icon("agent-manager", Image.open(_icon_path()), NAME, menu)
            tray.run_detached()
            self.tray = tray
        except Exception:  # no tray on this desktop: closing the window then quits
            self.tray = None

    def notify(self, title: str, body: str) -> None:
        if self.tray is not None and self.tray.HAS_NOTIFICATION:
            self.tray.notify(for_app(body), title)
        else:
            alerts.system_deliver(title, for_app(body))

    # -------------------------------------------------------------- background
    def _look(self, everything: bool = False) -> None:
        """Read what is due, alert if that is on, and update the tray."""
        with contextlib.suppress(Exception):
            if everything:
                service.refresh_plan()
            if appstate.flags().get("alerts"):
                alerts.check()
        if self.tray is not None:
            with contextlib.suppress(Exception):
                self.tray.title = glance(service.load_plan())

    def _loop(self) -> None:
        due = time.monotonic() + 20  # let the window open first
        while not self.stopping.wait(LISTEN_EVERY):
            self._listen()
            if time.monotonic() >= due:
                self._look()
                due = time.monotonic() + CHECK_EVERY

    def _listen(self) -> None:
        """Tell the user about a session that has been waiting for them."""
        with contextlib.suppress(Exception):
            quiet = config_mod.load().alerts.quiet_at(now().astimezone().time())
            if appstate.flags().get("alerts") and not quiet and (lines := sessions.news()):
                self.notify(NAME, "\n".join(lines[: alerts.MAX_LINES]))

    # -------------------------------------------------------------- life
    def quit(self) -> None:
        self.stopping.set()
        if self.window is not None:
            self.window.destroy()

    def run(self, on_window: Callable[[App], None] | None = None) -> None:
        appstate.desktop = True
        appstate.show, appstate.quit_app = self.show, self.quit
        appstate.pick_folder = self.pick_folder
        alerts.deliver = self.notify
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        store.write_json(_port_file(), {"port": self.server.server_address[1]})
        self._start_tray()
        threading.Thread(target=self._loop, daemon=True).start()
        try:
            if not self._run_window(on_window) and on_window is None:
                self._run_in_browser()
        finally:
            self.stopping.set()
            if self.tray is not None:
                with contextlib.suppress(Exception):
                    self.tray.stop()
            self.server.shutdown()
            self.server.server_close()
            _port_file().unlink(missing_ok=True)

    def _run_window(self, on_window: Callable[[App], None] | None) -> bool:
        if not has_webview2():
            return False
        try:
            import webview
        except ImportError:
            return False
        self.window = webview.create_window(
            NAME,
            self.url,
            width=1200,
            height=820,
            min_size=(380, 560),
            hidden=self.hidden and self.tray is not None,
            text_select=True,
            background_color="#00463c",
        )
        self.window.events.closing += self._closing
        try:
            webview.start(on_window, (self,) if on_window else None, icon=_icon_path())
        except webview.WebViewException:
            self.window = None
            return False
        return True

    def _run_in_browser(self) -> None:
        """No way to draw a window here: the same screens in a browser tab."""
        if not self.hidden:
            webbrowser.open(self.url)
        self.stopping.wait()


def log_error() -> tuple[Path, str]:
    """Keep the current error in a file, since a windowed program has nowhere to print it."""
    log, text = paths.state_dir() / "app-error.log", traceback.format_exc()
    with contextlib.suppress(OSError):
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(text, encoding="utf-8")
    return log, text


def _failed() -> None:
    log, text = log_error()
    if WINDOWS and sys.stderr is None:  # the windowed .exe has nowhere to print
        import ctypes

        ctypes.windll.user32.MessageBoxW(
            None, f"Agent Manager couldn't start.\n\nDetails are in {log}", NAME, 0x10
        )
    else:
        print(text, file=sys.stderr)


def run(hidden: bool = False, smoke: Path | None = None) -> int:
    """Start the app, or bring the running one to the front. Returns an exit code."""
    only = OnlyOne()
    if not only.take():
        return 0 if hidden or show_running() else 1
    try:
        if WINDOWS:  # its own taskbar button, not Python's
            import ctypes

            with contextlib.suppress(Exception):
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AgentManager.App")
        app = App(hidden)
        if smoke is None:
            app.run()
            return 0
        result: dict[str, Any] = {"ok": False, "heading": None}
        app.run(lambda a: result.update(_smoke(a, smoke)))
        smoke.write_text(json.dumps(result, indent=2), encoding="utf-8")
        return 0 if result["ok"] else 1
    except Exception:
        _failed()
        return 1
    finally:
        only.release()


def _smoke(app: App, out: Path) -> dict[str, Any]:
    """For the build: is the page really drawn in the window, and does hide/show work?"""
    seen: dict[str, Any] = {"tray": app.tray is not None}
    try:
        for _ in range(60):
            time.sleep(0.5)
            text = str(app.window.run_js("document.querySelector('#view h1')?.innerText") or "")
            if text.strip('"') not in ("", "null"):
                break
        seen["heading"] = text.strip('"')
        time.sleep(1)
        if WINDOWS:
            from PIL import ImageGrab

            ImageGrab.grab().save(out.with_suffix(".png"))
        app.window.hide()
        seen["shown_again"] = show_running(1)
        app.notify(NAME, "Test notification")
        seen["ok"] = bool(seen["heading"]) and seen["shown_again"] and (seen["tray"] or not WINDOWS)
    except Exception:
        seen |= {"ok": False, "why": traceback.format_exc()}
    app.quit()
    return seen
