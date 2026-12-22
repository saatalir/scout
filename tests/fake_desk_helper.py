#!/usr/bin/env python3
"""Runs deploy/desktop/desk-helper's real request loop on tests/fake_desk.py's fake screen and bus, as `podman exec
-i <container> desk-helper` would in the container (tests/fake_podman.py starts it).

$FAKE_DESK_DIR holds the shared state (screen.json, tree.json, bus.json); `noaccess` there: no accessibility bus
(the helper's own refusal, with its cause and fix); `version` there: the protocol version to claim; `die` there: the
next request whose op is named in it kills this helper before it answers (the file is removed first, so the next
helper lives); `spawned.jsonl`: what `open` started. The session bus address is removed, so a real bus is never reached.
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


def handle_or_die(line):
    die = folder / "die"
    if die.exists() and json.loads(line).get("op") in die.read_text().split():
        die.unlink()
        os._exit(3)                         # dies as a killed process would: no answer, nothing let go
    return handle(line)


helper.handle = handle_or_die
dh.serve(helper, sys.stdin.buffer, sys.stdout.buffer)
