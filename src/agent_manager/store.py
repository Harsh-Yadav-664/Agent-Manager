"""Small JSON/JSONL state store: usage cache, ledger, calibration, manual readings."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median
from typing import IO, Any

from pydantic import BaseModel, Field

from agent_manager import backup, paths
from agent_manager.models import ProviderUsage, now


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def write_text(path: Path, text: str) -> None:
    write_bytes(path, text.replace("\n", os.linesep).encode("utf-8"))


def write_bytes(path: Path, data: bytes) -> None:
    """Atomic write so a crash or concurrent reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        _replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _replace(tmp: str, path: Path) -> None:
    """os.replace, retried: Windows refuses while another process has the target open."""
    for delay in (0.02, 0.05, 0.1, 0.2):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(delay)
    os.replace(tmp, path)


_held = threading.local()


@contextmanager
def locked(timeout: float = 10.0) -> Iterator[None]:
    """One process at a time for a read-change-write of our files. Re-entrant within a thread.

    The operating system drops the lock when its owner dies, so a crash never leaves it behind.
    Keep slow work (probing an agent) outside.
    """
    if getattr(_held, "depth", 0):
        _held.depth += 1
        try:
            yield
        finally:
            _held.depth -= 1
        return
    path = paths.state_dir() / "write.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as fh:
        deadline = time.monotonic() + timeout
        while not _try_lock(fh):
            if time.monotonic() > deadline:
                raise TimeoutError("another agm process is still writing; try again")
            time.sleep(0.02)
        _held.depth = 1
        try:
            backup.create_if_due()
            yield
        finally:
            _held.depth = 0
            _unlock(fh)


if os.name == "nt":
    import msvcrt

    def _try_lock(fh: IO[bytes]) -> bool:
        fh.seek(0)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fh: IO[bytes]) -> None:
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fh: IO[bytes]) -> bool:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(fh: IO[bytes]) -> None:
        fcntl.flock(fh, fcntl.LOCK_UN)


def write_json(path: Path, data: Any) -> None:
    write_text(path, json.dumps(data, indent=2, default=str))


# ---------------------------------------------------------------- usage cache


def save_usage(usages: list[ProviderUsage]) -> None:
    write_json(paths.usage_cache(), [u.model_dump(mode="json") for u in usages])


def load_usage() -> list[ProviderUsage]:
    raw = read_json(paths.usage_cache(), [])
    out: list[ProviderUsage] = []
    for item in raw or []:
        try:
            out.append(ProviderUsage.model_validate(item))
        except ValueError:
            continue
    return out


# ---------------------------------------------------------------- ledger


CLEAN = "clean"
FROM_LOGS = "from local logs"  # the agent's own token counts for the task's folder
TEACHES = (CLEAN, FROM_LOGS)
MIN_SAMPLES = 5  # measurements before they replace the default task costs


class LedgerEntry(BaseModel):
    ts: datetime = Field(default_factory=now)
    task_id: str
    attempt: int = 1
    project: str
    provider: str
    tier: str
    size: str
    status: str  # done | blocked | progress
    planned_cost: float | None = None  # fraction of the provider budget window
    actual_cost: float | None = None  # measured fraction (usage delta), if known
    sample: str | None = None  # CLEAN, FROM_LOGS, or why actual_cost couldn't be measured
    note: str | None = None


def append_ledger(entry: LedgerEntry) -> None:
    p = paths.ledger_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(entry.model_dump_json() + "\n")


_ledger_cache: tuple[object, list[LedgerEntry]] = (None, [])


def read_ledger(since: datetime | None = None) -> list[LedgerEntry]:
    """Parsed ledger rows. One plan asks many times, so the last parse is kept until it changes."""
    global _ledger_cache
    p = paths.ledger_file()
    try:
        stat = p.stat()
    except FileNotFoundError:
        return []
    key = (str(p), stat.st_mtime_ns, stat.st_size)
    if _ledger_cache[0] != key:
        _ledger_cache = (key, _parse_ledger(p))
    return [e for e in _ledger_cache[1] if since is None or e.ts >= since]


def _parse_ledger(p: Path) -> list[LedgerEntry]:
    out: list[LedgerEntry] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            e = LedgerEntry.model_validate_json(line)
        except ValueError:
            continue
        out.append(e)
    return out


def attempts(since: datetime | None = None) -> list[LedgerEntry]:
    """The last report of every attempt, so a repeated or corrected report counts once."""
    latest: dict[tuple[str, int, str], LedgerEntry] = {}
    for e in read_ledger(since):
        latest[(e.task_id, e.attempt, e.provider)] = e
    return list(latest.values())


def project_spend(project: str, provider: str, since: datetime | None) -> float:
    """Spend of a project in the current window: measured, or planned for finished work."""
    total = 0.0
    for e in attempts(since):
        if e.project != project or e.provider != provider:
            continue
        if e.actual_cost is not None:
            total += e.actual_cost  # blocked work used quota too
        elif e.status != "blocked":
            total += e.planned_cost or 0.0
    return total


def calibration(provider: str, size: str | None = None) -> tuple[float, int]:
    """(median actual/planned ratio, samples behind it) from finished tasks.

    Prefers tasks of the same size, then all sizes. With too few of either the ratio is 1.0, and
    the count says how many samples there are so far.
    """
    done = [
        e
        for e in attempts(now() - timedelta(days=60))
        if e.provider == provider
        and e.status == "done"  # blocked work says nothing about the cost of finishing
        and e.sample in TEACHES
        and e.actual_cost is not None
        and e.planned_cost
    ]
    for group in ([e for e in done if e.size == size], done):
        if len(group) >= MIN_SAMPLES:
            ratio = median(e.actual_cost / e.planned_cost for e in group)
            return float(min(4.0, max(0.25, ratio))), len(group)
    return 1.0, len(done)


# ---------------------------------------------------------------- manual usage


def set_manual(provider: str, data: dict[str, Any]) -> None:
    cur = read_json(paths.manual_usage_file(), {}) or {}
    data = {**data, "entered_at": now().isoformat()}
    cur[provider] = data
    write_json(paths.manual_usage_file(), cur)


def get_manual(provider: str) -> dict[str, Any] | None:
    cur = read_json(paths.manual_usage_file(), {}) or {}
    return cur.get(provider)


def clear_manual(provider: str) -> None:
    cur = read_json(paths.manual_usage_file(), {}) or {}
    cur.pop(provider, None)
    write_json(paths.manual_usage_file(), cur)


# ---------------------------------------------------------------- reported usage


def set_report(provider: str, report: dict[str, Any], by: str) -> None:
    """What a script (`by="script"`) or the agent itself (`by="agent"`) says is used."""
    with locked():
        cur = read_json(paths.reported_usage_file(), {}) or {}
        cur[provider] = {"report": report, "by": by, "at": now().isoformat()}
        write_json(paths.reported_usage_file(), cur)


def get_report(provider: str) -> dict[str, Any] | None:
    return (read_json(paths.reported_usage_file(), {}) or {}).get(provider)


def clear_report(provider: str) -> None:
    with locked():
        cur = read_json(paths.reported_usage_file(), {}) or {}
        if cur.pop(provider, None) is not None:
            write_json(paths.reported_usage_file(), cur)
