#!/usr/bin/env python3
"""V2 C11 live check of Scout on your own Linux desktop (X11). Run it yourself, in your X11 session; the tests never
run it, and it needs no model server and no VM.

    python scripts/local_desktop_check.py [--drive] [--no-person]

It starts the GTK fixture (deploy/desktop/fixture_app.py, with the system python3) next to your other windows,
binds to it by its app name and checks, one OK / FAIL line per layer: the session (X11, not Wayland), the X display,
the accessibility bus and the input monitor (as `scout doctor --desktop local` does); the binding (the fixture's pid
and start time); the frame (nothing outside the fixture's window is shown); the element table (the fixture's widgets
only, its password field flagged and its text in nothing that came back); a press and typing by element (elements
only); a real click refused without SCOUT_COMPUTER_DRIVE=yes (with --drive: allowed inside the fixture, refused
outside it, and Scout's own events never taken for yours); another app in front refusing every acting line. Then,
unless --no-person, it asks you to move the mouse (Scout pauses, and goes on once you are idle) and to press Escape
twice (the stop). It closes the fixture at the end.

Keep your hands off the keyboard and mouse except when it asks.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scout.computer import binding as bnd  # noqa: E402
from scout.computer import events as ev  # noqa: E402
from scout.computer import local_x11 as lx  # noqa: E402
from scout.computer import person  # noqa: E402
from scout.computer.capture import decode  # noqa: E402

FIXTURE = ROOT / "deploy" / "desktop" / "fixture_app.py"
MARKER = "fixture-secret-7f3a"          # fixture_app.MARKER: the password field's text
APP = "fixture_app.py"                  # its WM_CLASS
failures: list[str] = []


def line(ok: bool, layer: str, detail: str = "") -> bool:
    print(f"{'OK  ' if ok else 'FAIL'} {layer}" + (f": {detail}" if detail else ""), flush=True)
    if not ok:
        failures.append(layer)
    return ok


def wait(fn, seconds: float, step: float = 0.25):
    end = time.monotonic() + seconds
    while True:
        got = fn()
        if got or time.monotonic() > end:
            return got
        time.sleep(step)


def lit_outside(png: bytes, keep) -> int:
    """Pixels that are not black outside what the binding keeps (must be none)."""
    img = decode(png).image
    n = 0
    for y in range(0, img.height, 4):
        row = img.rows[y]
        for x in range(0, img.width, 4):
            if any(row[x * img.channels:x * img.channels + 3]) and not bnd.contains(keep, x, y):
                n += 1
    return n


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--drive", action="store_true", help="also check real pointer and keyboard events (XTest)")
    ap.add_argument("--no-person", action="store_true", help="skip the steps that need your mouse and keyboard")
    a = ap.parse_args()

    for check in lx.preflight(platform=sys.platform):
        if not line(check.ok, check.name, check.detail + ("" if check.ok else f" Fix: {check.fix}")):
            return 1
    python = shutil.which("python3") or "/usr/bin/python3"
    fixture = subprocess.Popen([python, str(FIXTURE)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               start_new_session=True)
    stops: list[str] = []
    b = None
    try:
        screen = lx.X11Local.open()
        ok = wait(lambda: any(w.pid == fixture.pid for w in screen.snapshot()[0]), 15)
        if not line(bool(ok), "fixture", f"pid {fixture.pid}" if ok else "its window did not appear in 15 s"):
            return 1
        time.sleep(1.0)                                    # let it take the focus
        b = lx.LocalX11Backend(app=APP, drive=a.drive, on_stop=stops.append)
        r = b.connect()
        if not line(r.ok, "bind", f"{b.binding.describe()}, start time {b.binding.process.started}" if r.ok
                    else r.error):
            return 1
        line(b.binding.process.pid == fixture.pid, "bind-pid", f"bound {b.binding.process.pid}, fixture "
                                                               f"{fixture.pid}")
        v = b.view()
        if not line(v.acting, "in-front", v.reason or "the fixture is in front"):
            print("     Click on the fixture's window once, then wait; the check goes on.", flush=True)
            wait(lambda: b.view().acting and not b.monitor.paused, 30)
        frame = b.capture(10).value
        outside = lit_outside(frame.png, b.view().keep)
        line(outside == 0, "frame", "nothing outside the fixture's window is shown" if outside == 0 else
             f"{outside} sampled pixels outside it are not black")
        r = b.elements(15)
        table = {e.name: e for e in r.value} if r.ok else {}
        line(r.ok and {"User name", "Password", "Log in", "Count"} <= set(table), "elements",
             f"{len(table)} elements" if r.ok else r.error)
        pw = table.get("Password")
        line(pw is not None and pw.password and pw.value is None, "password-flagged")
        line(MARKER not in repr([(e.name, e.value) for e in table.values()]), "password-text-absent")
        apps = b.helper.bus.apps()
        line(bool(apps) and all(b.bus.process_id(x) == fixture.pid for x in apps), "only-the-fixture",
             f"the table is walked from {len(apps)} accessible app(s), each of pid {fixture.pid}; "
             f"{len(b.bus.apps())} app(s) on the bus in all")
        if "Count" in table:
            r = b.act(table["Count"], "press")
            line(r.ok and r.value == "ax-press", "press-by-element", r.value if r.ok else r.error)
        if "User name" in table:
            r = b.act(table["User name"], "type", "scout")
            line(r.ok and r.value == "ax-insert", "type-by-element", r.value if r.ok else r.error)
        x, y, w, h = table["Count"].rect if "Count" in table else (10, 10, 10, 10)
        r = b.post([ev.MouseMove(x + w / 2, y + h / 2), ev.MouseDown("left"), ev.MouseUp("left")])
        if a.drive:
            line(r.ok, "drive-click", "a real click inside the fixture" if r.ok else r.error)
            seen_by = time.monotonic() + 2.0                 # the raw events arrive on the monitor's own thread
            while b.monitor.own == 0 and time.monotonic() < seen_by:
                time.sleep(0.05)
            line(b.monitor.own > 0 and not b.monitor.paused, "own-events-ignored",
                 f"{b.monitor.own} of Scout's own events seen, no pause" if b.monitor.own else
                 "none of Scout's own events reached the monitor within 2 s: it cannot be shown that they are told "
                 "from yours")
            sw, sh = screen.size()
            outside = next(((px, py) for px, py in ((sw - 5, sh - 5), (sw - 5, 5), (5, sh - 5))
                            if not bnd.contains(b.view().keep, px, py)), None)
            if outside is not None:
                r = b.post([ev.MouseMove(*outside)])
                line(not r.ok and "outside" in (r.error or ""), "drive-outside-refused", r.error or "it was posted")
        else:
            line(not r.ok and "SCOUT_COMPUTER_DRIVE=yes" in (r.error or ""), "drive-off-refused",
                 r.error or "it was posted")
        if not a.no_person:
            print("\n     Now move your mouse for a moment (Scout must pause) ...", flush=True)
            got = wait(lambda: b.monitor.paused, 20, 0.1)
            line(bool(got), "person-pauses", b.pause_reason() or "no input of yours was seen in 20 s")
            if got:
                r = b.act(table["Count"], "press") if "Count" in table else None
                line(r is not None and not r.ok and "using the computer" in (r.error or ""), "paused-refuses")
                print(f"     Now keep still for {person.IDLE_SECONDS:g} s ...", flush=True)
                line(bool(b.wait_for_person(30)), "idle-resumes")
            print("\n     Bring another window to the front (click on it), keep still, then wait ...", flush=True)
            ok = wait(lambda: b.view().state == bnd.NOT_FRONT and not b.monitor.paused, 30)
            if line(bool(ok), "other-front", "another app is in front" if ok else "the fixture stayed in front"):
                r = b.act(table["Count"], "press") if "Count" in table else None
                line(r is not None and not r.ok and "not the app in front" in (r.error or ""), "other-front-refuses",
                     r.error if r is not None else "")
                got = b.windows().value or []
                line(all(w.get("app") == APP or "fixture" in str(w.get("app")).lower() for w in got),
                     "windows-only-the-fixture", f"{len(got)} window(s) reported")
            print("\n     Now press Escape twice, quickly ...", flush=True)
            got = wait(lambda: stops, 20, 0.1)
            line(bool(got), "escape-twice-stops", stops[0] if stops else "no stop in 20 s")
            line(b.held().value == [], "nothing-held")
    finally:
        if b is not None:
            b.close()
        fixture.terminate()
        try:
            fixture.wait(5)
        except subprocess.TimeoutExpired:
            fixture.kill()
    print("\n" + ("All layers OK." if not failures else f"{len(failures)} failed: {', '.join(failures)}"))
    return 1 if failures else 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    raise SystemExit(main())
