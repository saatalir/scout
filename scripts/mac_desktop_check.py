#!/usr/bin/env python3
"""V2 C12 live check of Scout on your own Mac. Run it yourself, on your Mac; the tests never run it, and it needs no
model server and no VM. It needs the macOS extra (pip install -e '.[mac]') and the three permissions for the app you
run it from (Accessibility, Screen Recording, Input Monitoring: `python -m scout doctor --desktop local` says which
are missing and where to grant them).

    python scripts/mac_desktop_check.py [--drive] [--no-person] [--no-password] [--yes]

It says what it will do and asks before it does anything. Then, one OK / FAIL line per layer: the checks of
`scout doctor --desktop local` (macOS, PyObjC, each permission, the input tap); it writes a small text file into a
temporary folder and opens it in TextEdit (which ships with macOS); it binds to TextEdit (its pid and start time);
the frame (nothing outside TextEdit's windows and its menu bar's titles is shown); the element table (TextEdit's own,
in device pixels); typing into the document by element (accessibility only); a real click refused without
SCOUT_COMPUTER_DRIVE=yes (with --drive: a click inside TextEdit allowed and its tagged events never taken for yours,
one outside refused). Unless --no-password, it shows a dialog with a hidden answer (osascript's `display dialog …
with hidden answer`, a password field holding a marker) and checks that the field is flagged and the marker is in
nothing that came back. Unless --no-person, it asks you to move the mouse (Scout pauses, and goes on once you are
idle), to bring another app to the front (every acting line refused) and to press Escape twice (the stop).

At the end it deletes its temporary file; close TextEdit's window yourself (Don't Save). Keep your hands off the
keyboard and mouse except when it asks.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scout.computer import binding as bnd  # noqa: E402
from scout.computer import events as ev  # noqa: E402
from scout.computer import local_mac as lm  # noqa: E402
from scout.computer import person  # noqa: E402
from scout.computer.capture import decode  # noqa: E402

MARKER = "scout-check-7f3a"             # the document's text
SECRET = "fixture-secret-7f3a"          # the hidden answer's text: must never come back
APP = "TextEdit"
failures: list[str] = []

PLAN = """This check will:
  1. read macOS's permissions for this terminal (no prompt is shown);
  2. write a small text file into a temporary folder and open it in TextEdit;
  3. bind Scout to TextEdit and read its windows, a frame and its accessibility elements;
  4. type a few characters into that document through accessibility{drive};
  5. {password}
  6. {person}
Nothing else is opened, clicked or typed, and no file of yours is touched. Go on?"""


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


def lit_outside(png: bytes, keep, scale: float) -> int:
    """Sampled pixels that are not black outside what the binding keeps (must be none)."""
    img = decode(png).image
    n = 0
    for y in range(0, img.height, 6):
        row = img.rows[y]
        for x in range(0, img.width, 6):
            if any(row[x * img.channels:x * img.channels + 3]) and not bnd.contains(keep, x / scale, y / scale):
                n += 1
    return n


def ask(question: str, yes: bool) -> bool:
    if yes:
        return True
    try:
        return input(question + " [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--drive", action="store_true", help="also check real pointer and keyboard events (Quartz)")
    ap.add_argument("--no-person", action="store_true", help="skip the steps that need your mouse and keyboard")
    ap.add_argument("--no-password", action="store_true", help="skip the hidden-answer dialog")
    ap.add_argument("--yes", action="store_true", help="do not ask before starting")
    a = ap.parse_args()
    if sys.platform != "darwin":
        print("FAIL macos: this check runs on a Mac (on Linux: scripts/local_desktop_check.py)")
        return 1
    plan = PLAN.format(
        drive=("; with --drive also one real click inside TextEdit and one point outside it (refused, not "
               "clicked)" if a.drive else "; a real click is tried and must be refused (SCOUT_COMPUTER_DRIVE)"),
        password=("show a dialog with a hidden answer (a password field holding a marker) and read its elements; "
                  "you press Cancel" if not a.no_password else "(no password dialog: --no-password)"),
        person=("ask you to move the mouse, to bring another app to the front and to press Escape twice"
                if not a.no_person else "(no steps with your mouse and keyboard: --no-person)"))
    print(plan)
    if not ask("", a.yes):
        print("Nothing was done.")
        return 1

    for check in lm.preflight(platform=sys.platform):
        if not line(check.ok, check.name, check.detail + ("" if check.ok else f" Fix: {check.fix}")):
            return 1
    folder = Path(tempfile.mkdtemp(prefix="scout-mac-check-"))
    doc = folder / "scout-check.txt"
    doc.write_text(f"{MARKER}\n")
    subprocess.run(["open", "-a", APP, str(doc)], check=False)
    stops: list[str] = []
    b = None
    try:
        screen = lm.QuartzWindows.open()
        ok = wait(lambda: any(w.app == APP and w.title.startswith("scout-check") for w in screen.snapshot()[0]), 15)
        if not line(bool(ok), "textedit", "its window is on the screen" if ok else "no TextEdit window in 15 s"):
            return 1
        time.sleep(1.0)                                    # let it take the focus
        b = lm.LocalMacBackend(app=APP, drive=a.drive, on_stop=stops.append)
        r = b.connect()
        if not line(r.ok, "bind", f"{b.binding.describe()}, start time {b.binding.process.started}" if r.ok
                    else r.error):
            return 1
        v = b.view()
        if not line(v.acting, "in-front", v.reason or "TextEdit is in front"):
            print("     Click on TextEdit's window once, then keep still; the check goes on.", flush=True)
            wait(lambda: b.view().acting and not b.monitor.paused, 30)
        frame = b.capture(10).value
        if line(frame is not None, "frame", f"{frame.width}x{frame.height} pixels, scale {frame.scale:g}, "
                                            f"by {b.screen.capture_used}" if frame else "no frame"):
            outside = lit_outside(frame.png, b.view().keep, frame.scale)
            line(outside == 0, "frame-masked", "nothing outside TextEdit's windows and menus is shown" if outside == 0
                 else f"{outside} sampled pixels outside them are not black")
        r = b.elements(15)
        table = list(r.value) if r.ok else []
        text = next((e for e in table if e.role == "entry multi line" and MARKER in (e.value or "")), None)
        line(text is not None, "elements", f"{len(table)} elements, the document's text area among them"
             if text else (r.error or f"{len(table)} elements, no text area holding the document's text"))
        line(not any(e.name == "Apple" for e in table), "no-apple-menu")
        if text is not None:
            r = b.act(text, "type", " ok")
            line(r.ok and r.value in ("ax-insert", "ax-value"), "type-by-element", r.value if r.ok else r.error)
        x, y, w, h = b._to_points(text.rect) if text else (10, 10, 10, 10)
        r = b.post([ev.MouseMove(x + w / 2, y + h / 2), ev.MouseDown("left"), ev.MouseUp("left")])
        if a.drive:
            line(r.ok, "drive-click", "a real click inside TextEdit" if r.ok else r.error)
            line(not b.monitor.paused, "own-events-ignored", f"{b.monitor.own} of Scout's tagged events seen, "
                                                             "no pause")
            sw, sh = b.screen.size()
            outside = next(((px, py) for px, py in ((sw - 5, sh - 5), (5, sh - 5), (sw - 5, sh / 2))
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
            if got and text is not None:
                r = b.act(text, "type", "x")
                line(not r.ok and "using the computer" in (r.error or ""), "paused-refuses")
                print(f"     Now keep still for {person.IDLE_SECONDS:g} s ...", flush=True)
                line(bool(b.wait_for_person(30)), "idle-resumes")
            print("\n     Bring another app to the front (click on its window), keep still, then wait ...", flush=True)
            ok = wait(lambda: b.view().state == bnd.NOT_FRONT and not b.monitor.paused, 30)
            if line(bool(ok), "other-front", "another app is in front" if ok else "TextEdit stayed in front"):
                r = b.act(text, "type", "x") if text is not None else None
                line(r is not None and not r.ok and "not the app in front" in (r.error or ""), "other-front-refuses",
                     r.error if r is not None else "")
                got = b.windows().value or []
                line(all(w.get("app") == APP for w in got), "windows-only-textedit", f"{len(got)} window(s)")
        b.close()
        b = None
        if not a.no_password:
            check_password(a)
        if not a.no_person:
            b = lm.LocalMacBackend(app=APP, drive=False, on_stop=stops.append)
            if b.connect().ok:
                print("\n     Now press Escape twice, quickly ...", flush=True)
                got = wait(lambda: stops, 20, 0.1)
                line(bool(got), "escape-twice-stops", stops[0] if stops else "no stop in 20 s")
                line(b.held().value == [], "nothing-held")
    finally:
        if b is not None:
            b.close()
        shutil.rmtree(folder, ignore_errors=True)
    print("\nClose TextEdit's window yourself (Don't Save).")
    print("\n" + ("All layers OK." if not failures else f"{len(failures)} failed: {', '.join(failures)}"))
    return 1 if failures else 0


def check_password(a) -> None:
    """A dialog with a hidden answer (a secure text field holding SECRET): flagged, its text in nothing returned."""
    script = (f'display dialog "Scout check: a password field. Press Cancel." default answer "{SECRET}" '
              'with hidden answer')
    dialog = subprocess.Popen(["osascript", "-e", script], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    b = None
    try:
        screen = lm.QuartzWindows.open()
        ok = wait(lambda: any(w.pid == dialog.pid for w in screen.snapshot()[0]), 10)
        if not line(bool(ok), "password-dialog", "the dialog is on the screen" if ok else "no dialog in 10 s"):
            return
        time.sleep(0.5)
        app = next(w.app for w in screen.snapshot()[0] if w.pid == dialog.pid)
        b = lm.LocalMacBackend(app=app, drive=False)
        r = b.connect()
        if not line(r.ok, "password-bind", r.error or b.binding.describe()):
            return
        r = b.elements(10)
        table = list(r.value) if r.ok else []
        pw = next((e for e in table if e.password), None)
        line(pw is not None and pw.value is None, "password-flagged", pw.describe() if pw else "no password field")
        line(SECRET not in repr([(e.name, e.value) for e in table]), "password-text-absent")
        if pw is not None:
            r = b.act(pw, "type", "x")
            line(not r.ok, "password-typing-refused", r.error or "it was typed")
        print("     Press Cancel on the dialog.", flush=True)
        wait(lambda: dialog.poll() is not None, 30)
    finally:
        if b is not None:
            b.close()
        if dialog.poll() is None:
            dialog.terminate()


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    raise SystemExit(main())
