"""Q3: is a task's run alive? A run writes `run.json` in its task folder when it starts (pid, the process's start
time, host, command line, steps so far) and removes it when it ends: normally, by an exception or by Ctrl-C.

A pid alone is not proof: pids are reused. A run is live only when its pid exists *and* that process started at
the recorded time (`ps -p <pid> -o lstart=`, on macOS and Linux; no new dependency). A `run.json` written on
another host cannot be checked from here: its state is unknown, and the host is named.

    classify(rec) -> (kind, detail)   kind: live | finished | died on launch | died mid-step | unknown
"""

from __future__ import annotations

import datetime as dt
import json
import os
import socket
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

FILE = "run.json"
LIVE, FINISHED, DIED_ON_LAUNCH, DIED_MID_STEP, UNKNOWN = "live", "finished", "died on launch", "died mid-step", "unknown"


def host() -> str:
    return socket.gethostname()


def _is_pid(pid: object) -> bool:
    """A process id a run can have. 0 and negative numbers mean process groups to kill(2), and True is an int."""
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0


def process_start(pid: int) -> str | None:
    """The process's start time as `ps` prints it (whitespace normalised), or None when there is no such process
    or `ps` cannot tell. `ps` prints local time, so the zone and the language are fixed here: the same process
    must read the same from a shell, from cron and from launchd."""
    if not _is_pid(pid):
        return None
    try:
        out = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True,
                             timeout=10, env={**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    text = " ".join(out.stdout.split())
    return text if out.returncode == 0 and text else None


def _parse_start(recorded: str) -> dt.datetime:
    """Parse the C-locale UTC stamp produced by process_start, regardless of the reader's locale."""
    days = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    if not isinstance(recorded, str):
        raise ValueError("invalid process start time")
    day, month, date, clock, year = recorded.split()
    hour, minute, second = map(int, clock.split(":"))
    stamp = dt.datetime(int(year), months.index(month) + 1, int(date), hour, minute, second, tzinfo=dt.timezone.utc)
    if " ".join(recorded.split()) != f"{days[stamp.weekday()]} {month} {stamp.day} {stamp:%H:%M:%S %Y}":
        raise ValueError("inconsistent process start time")
    return stamp


def shown_start(recorded: str | None) -> str:
    """A recorded start time (`ps`'s lstart, read in UTC by process_start) as this machine's local time, for people.
    Comparisons always use the recorded text; only what is shown changes. Text that is not lstart's is shown as is."""
    if not recorded:
        return "?"
    try:
        utc = _parse_start(recorded).timestamp()
    except (ValueError, OverflowError):
        return str(recorded)
    return time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(utc))


def pid_exists(pid: int) -> bool:
    if not _is_pid(pid):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:               # exists, owned by someone else
        return True
    except (OSError, ValueError, OverflowError):
        return False
    return True


_own_start: dict[int, str] = {}           # pid -> start time: one `ps` per process, however many runs it starts


def own_start() -> str | None:
    pid = os.getpid()
    if pid not in _own_start:
        started = process_start(pid)
        if started is None:
            return None
        _own_start[pid] = started
    return _own_start[pid]


def write(folder: Path, *, steps: int = 0, argv: list[str] | None = None) -> dict:
    pid = os.getpid()
    info = {"pid": pid, "started": own_start(), "host": host(), "command": list(argv or sys.argv),
            "steps_at_start": steps, "written": round(time.time(), 3),
            "run_id": uuid.uuid4().hex}           # C10: this run's own id; a stop request names it
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / (FILE + ".tmp")
    tmp.write_text(json.dumps(info, ensure_ascii=False, indent=1))
    tmp.replace(folder / FILE)
    return info


def read(folder: Path) -> dict | None:
    try:
        info = json.loads((folder / FILE).read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return info if isinstance(info, dict) else None


def remove(folder: Path, *, force: bool = False) -> None:
    """Remove run.json: our own (default), or any (force: a stale one)."""
    info = read(folder)
    if info is None and not (folder / FILE).exists():
        return
    if force or info is None or (info.get("pid") == os.getpid() and info.get("host") == host()):
        try:
            (folder / FILE).unlink()
        except OSError:
            pass


@contextmanager
def running(folder: Path, *, steps: int = 0, argv: list[str] | None = None) -> Iterator[dict]:
    """run.json for as long as the block runs; removed however it ends (return, exception, KeyboardInterrupt)."""
    from .vms import use_lease
    with use_lease():
        info = write(folder, steps=steps, argv=argv)
        try:
            yield info
        finally:
            remove(folder)


def alive(info: dict) -> bool | None:
    """True: the recorded process is running. False: it is gone, or the pid now belongs to another process (its
    start time differs). None: the run is on another host and cannot be checked from here."""
    if info.get("host") != host():
        return None
    pid = info.get("pid")
    if not _is_pid(pid) or not pid_exists(pid):
        return False
    recorded = info.get("started")
    if not recorded:
        return True                       # `ps` could not tell when it was written: the pid is all there is
    now = process_start(pid)
    return now is not None and " ".join(str(recorded).split()) == now


def classify(rec) -> tuple[str, str]:
    """What the record's last run is doing: (kind, detail)."""
    try:
        info = read(rec.dir)
    except (UnicodeError, RecursionError):
        return UNKNOWN, "cannot read run.json"
    return classify_snapshot(rec, info)


def classify_snapshot(rec, info: dict | None) -> tuple[str, str]:
    """Classify a run using the metadata read alongside this task."""
    if info is not None:
        # A missing start means ps was unavailable. A malformed one proves neither life nor death.
        if (stamp := info.get("started")) is not None:
            try:
                _parse_start(stamp)
            except (TypeError, ValueError, OverflowError):
                return UNKNOWN, "run.json has an unreadable process start time"
        live = alive(info)
        if live is None:
            return UNKNOWN, f"run.json was written on another host ({info.get('host')}); check there"
        if live:
            return LIVE, f"pid {info.get('pid')} on this host, started {shown_start(info.get('started'))}"
    if rec.status != "running":
        return FINISHED, f"status {rec.status}" + (f", pause reason {rec.pause_reason}" if rec.pause_reason else "")
    try:
        base = int(info.get("steps_at_start") or 0) if info else 0
    except (TypeError, ValueError, OverflowError):  # a damaged run.json: count every step as that run's
        base = 0
    how = f"pid {info.get('pid')} is gone" if info else "no run.json (the run left none)"
    if len(rec.steps) <= base:
        return DIED_ON_LAUNCH, f"{how}; no step recorded by that run"
    return DIED_MID_STEP, f"{how}; last step {rec.steps[-1].n} ({rec.steps[-1].tool})"
