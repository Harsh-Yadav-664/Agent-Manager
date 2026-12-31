"""Checks an installed copy on Windows, the way agents and people use it. Used by CI.

python packaging/check_installed.py "%LOCALAPPDATA%/Programs/Agent Manager" out-folder
"""

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
folder, out = Path(sys.argv[1]), Path(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)
agm, gui = str(folder / "agm.exe"), str(folder / "AgentManager.exe")
env = {**os.environ, "AGM_HOME": tempfile.mkdtemp(), "AGM_DISABLE_CLI_PROBES": "1"}


def run(*args: str, timeout: int = 90) -> str:
    p = subprocess.run(
        args, env=env, capture_output=True, timeout=timeout, encoding="utf-8", errors="replace"
    )
    print("$", " ".join(args[1:]), "->", p.returncode, p.stdout[-600:], p.stderr[-1500:])
    if p.returncode != 0:
        raise SystemExit(f"{args} failed")
    return p.stdout


# 1. the command line, with every module that plans and writes files
print(run(agm, "version"))
run(agm, "init")
run(agm, "task", "add", "Report", "--due", "tomorrow")
assert "Report" in run(agm, "task", "list")
run(agm, "plan")
run(agm, "doctor")

# 2. the MCP server, as an agent starts it
mcp = subprocess.Popen(
    [agm, "mcp"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
)
hello = {
    "protocolVersion": "2025-03-26",
    "capabilities": {},
    "clientInfo": {"name": "check", "version": "1"},
}
for message in (
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": hello},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
):
    mcp.stdin.write(json.dumps(message) + "\n")
    mcp.stdin.flush()
mcp.stdout.readline()
tools = [t["name"] for t in json.loads(mcp.stdout.readline())["result"]["tools"]]
print("tools:", tools)
assert "report_progress" in tools
mcp.stdin.close()
mcp.wait(20)

# 3. the window: is the page drawn, does it come back from the tray?
result = out / "window.json"
code = subprocess.run([gui, "app", "--smoke-test", str(result)], env=env, timeout=120).returncode
seen = json.loads(result.read_text(encoding="utf-8")) if result.exists() else {}
print("window:", code, json.dumps(seen, indent=2))
if code != 0:
    log = Path(env["AGM_HOME"]) / "state" / "app-error.log"
    print(log.read_text(encoding="utf-8") if log.exists() else "no error log")
    raise SystemExit("the app window failed")

# 4. a second start hands over to the first, and --stop closes it
first = subprocess.Popen([gui, "app", "--hidden"], env=env)
time.sleep(6)
assert first.poll() is None, "the app closed by itself"
assert subprocess.run([gui], env=env, timeout=30).returncode == 0
assert first.poll() is None
server = subprocess.Popen([agm, "mcp"], env=env, stdin=subprocess.PIPE)
time.sleep(3)
said = run(agm, "app", "--stop")
assert first.wait(15) == 0
assert "ended: 1" in said, "the MCP server would block an update"
server.wait(5)
print("all good")
