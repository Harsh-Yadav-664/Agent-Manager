"""Automatic copies of the user's data, so no update or mistake can lose it.

The first change of each day, and the first after an update, saves a copy before anything is written.
"""

from __future__ import annotations

import contextlib
import re
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

from agent_manager import __version__, paths

KEEP = 14
# What can't be worked out again. Readings and plans can.
FILES = (
    "config.yaml",
    "tasks.yaml",
    "state/ledger.jsonl",
    "state/links.json",
    "state/manual_usage.json",
    "state/task_starts.json",
    "state/claude_capacity.json",
    "state/claude_statusline_chain.json",
)
NAME = re.compile(r"\d{4}-\d{2}-\d{2}_\d{6}_v[\w.+-]+")


def folder() -> Path:
    return paths.home() / "backups"


def names() -> list[str]:
    """Oldest first."""
    try:
        return sorted(p.name for p in folder().iterdir() if p.is_dir() and NAME.fullmatch(p.name))
    except OSError:
        return []


def create() -> str | None:
    """Copy the data now and drop the oldest copies. None when there is nothing to copy."""
    found = [f for f in FILES if (paths.home() / f).is_file()]
    if not found:
        return None
    folder().mkdir(parents=True, exist_ok=True)
    name = f"{datetime.now():%Y-%m-%d_%H%M%S}_v{__version__}"
    if (folder() / name).exists():
        return name  # made this same second
    # Built aside and renamed, so a copy is either complete or not there.
    part = Path(tempfile.mkdtemp(prefix=".part-", dir=folder()))
    try:
        for f in found:
            (part / f).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(paths.home() / f, part / f)
        part.rename(folder() / name)
    finally:
        shutil.rmtree(part, ignore_errors=True)
    for old in names()[:-KEEP]:
        shutil.rmtree(folder() / old, ignore_errors=True)
    return name


def create_if_due() -> None:
    """Called before every change. A failed copy must not stop the user's work."""
    today = f"{datetime.now():%Y-%m-%d}_"
    if any(n.startswith(today) and n.endswith(f"_v{__version__}") for n in names()):
        return
    with contextlib.suppress(OSError):
        create()


def restore(name: str) -> str | None:
    """Put a copy back, after saving the present state. Returns that safety copy's name.

    Files the copy doesn't have are left as they are.
    """
    if name not in names():
        raise KeyError(f"no backup named {name!r}")
    from agent_manager import store

    source = folder() / name
    # Read before locking: that and the safety copy may drop the oldest backup, even this one.
    data = {f: (source / f).read_bytes() for f in FILES if (source / f).is_file()}
    with store.locked():
        before = create()
        for f, content in data.items():
            store.write_bytes(paths.home() / f, content)
    return before
