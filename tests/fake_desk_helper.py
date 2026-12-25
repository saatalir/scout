#!/usr/bin/env python3
"""Runs deploy/desktop/desk-helper's real request loop on tests/fake_desk.py's fake screen and bus, as `podman exec
-i <container> desk-helper` would in the container (tests/fake_podman.py starts it).

$FAKE_DESK_DIR holds the shared state (screen.json, tree.json, bus.json); `noaccess` there: no accessibility bus
(the helper's own refusal, with its cause and fix); `version` there: the protocol version to claim; `die` there: the
next request whose op is named in it kills this helper before it answers (the file is removed first, so the next
helper lives); `die_after` there: the same, but the request is carried out first (an action applied, then no
answer: a lost reply); `exit_after` there, "OP N": the Nth request of OP in this helper is answered, then the helper
exits; `spawned.jsonl`: what `open` started. The session bus address is removed, so a real bus is never reached.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.pop("DBUS_SESSION_BUS_ADDRESS", None)

import fake_desk  # noqa: E402

folder = Path(os.environ["FAKE_DESK_DIR"])
dh = fake_desk.dh
if (folder / "version").exists():
    dh.PROTOCOL = int((folder / "version").read_text())


def spawn(argv):
    with (folder / "spawned.jsonl").open("a") as f:
        f.write(json.dumps(argv) + "\n")


bus = None if (folder / "noaccess").exists() else fake_desk.FakeBus(folder=folder)
helper = dh.Helper(fake_desk.FakeScreen(folder=folder), bus, spawn=spawn,
                   env_file=folder / "desk-session.json")
handle = helper.handle


seen: dict[str, int] = {}


def handle_or_die(line):
    op = json.loads(line).get("op")
    die = folder / "die"
    if die.exists() and op in die.read_text().split():
        die.unlink()
        os._exit(3)                         # dies as a killed process would: no answer, nothing let go
    after = folder / "die_after"
    if after.exists() and op in after.read_text().split():
        after.unlink()
        handle(line)                        # carried out, recorded in screen.json / bus.json ...
        os._exit(3)                         # ... and no answer
    answer = handle(line)
    seen[op] = seen.get(op, 0) + 1
    exit_after = folder / "exit_after"
    if exit_after.exists():
        name, _, count = exit_after.read_text().partition(" ")
        if name == op and seen[op] == int(count or 1):
            exit_after.unlink()
            sys.stdout.buffer.write((json.dumps(answer, separators=(",", ":")) + "\n").encode())
            sys.stdout.buffer.flush()
            os._exit(3)                     # answered, then gone (before the next request)
    return answer


helper.handle = handle_or_die
dh.serve(helper, sys.stdin.buffer, sys.stdout.buffer)
