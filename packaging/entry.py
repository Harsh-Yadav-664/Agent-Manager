"""What both .exe files run. AgentManager.exe opens the app, agm.exe is the command line."""

import os
import sys
from pathlib import Path

for name in ("stdout", "stderr"):
    stream = getattr(sys, name)
    if stream is not None and hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

WINDOWED = Path(sys.executable).stem.lower() == "agentmanager"
if WINDOWED and len(sys.argv) == 1:
    sys.argv.append("app")
if WINDOWED and sys.stdout is None and sys.argv[1] != "app":
    sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115

from agent_manager.cli import main  # noqa: E402

main()
