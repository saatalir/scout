#!/usr/bin/env python3
"""V2 C4 live check of the desktop helper on the browser VM (needs the VM; never run by the tests).

    python scripts/desktop_check.py [profile] [--keep]

Starts a disposable desktop (building the image first when it is missing or older than deploy/desktop/), copies
deploy/desktop/fixture_app.py into it and starts it, then checks, one OK / FAIL line per layer: the helper's
version and accessibility, the element table (the fixture's widgets, the password field flagged and its text
absent from everything that crossed the wire), a press by element and a click by coordinates, typing by element and
by keys, holding and letting go of a key, a killed connection with a key held (reconnected, nothing down), capture
timing (a full frame and an unchanged one), the window list; then closes the desktop (unless --keep).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scout import desktop as dmod  # noqa: E402
from scout.browser.config import load_browser_config  # noqa: E402
from scout.computer import events as ev  # noqa: E402

FIXTURE = ROOT / "deploy" / "desktop" / "fixture_app.py"
MARKER = "fixture-secret-7f3a"          # fixture_app.MARKER: the password field's text
failures: list[str] = []


def line(ok: bool, layer: str, detail: str = "") -> bool:
    print(f"{'OK  ' if ok else 'FAIL'} {layer}" + (f": {detail}" if detail else ""), flush=True)
    if not ok:
        failures.append(layer)
    return ok


def wait(fn, seconds: float, step: float = 0.5):
    end = time.monotonic() + seconds
    while True:
        got = fn()
        if got or time.monotonic() > end:
            return got
        time.sleep(step)


def table_of(bk) -> dict:
    r = bk.elements(15)
    return {e.name: e for e in r.value} if r.ok else {}


def status(bk) -> str:
    return next((n for n in table_of(bk) if n.startswith("Pressed")), "")


def centre(e) -> tuple[float, float]:
    x, y, w, h = e.rect
    return x + w / 2, y + h / 2


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("profile", nargs="?", default=None)
    ap.add_argument("--keep", action="store_true", help="leave the desktop running")
    a = ap.parse_args()
    cfg = load_browser_config()
    profile = cfg.profile(a.profile or cfg.search.profile)
    d = dmod.Desktop(profile, "desktop-check", notify=lambda s: print(f"     {s}", flush=True))
    wire: list[str] = []
    try:
        began = time.monotonic()
        d.start("about:blank")
        line(True, "desktop started", f"{time.monotonic() - began:.1f} s (image build included, if one ran)")
        r = dmod._ssh(profile.host, ["podman", "exec", "-i", d.container, "sh", "-c", "cat > /tmp/fixture_app.py"],
                      timeout=60, data=FIXTURE.read_bytes())
        line(r.returncode == 0, "fixture copied in", r.stderr.decode(errors="replace").strip()[-200:])
        r = dmod._ssh(profile.host, ["podman", "exec", "-d", d.container, "python3", "/tmp/fixture_app.py"],
                      timeout=60)
        line(r.returncode == 0, "fixture started", r.stderr.decode(errors="replace").strip()[-200:])

        bk = d.backend(tap=lambda way, text: wire.append(text))
        hello = bk.connect()
        if not line(hello.ok, "helper connected", str(hello.value if hello.ok else hello.error)[:300]):
            return 1
        line(bool(bk.hello.get("accessibility")), "accessibility bus", str(bk.hello.get("accessibility_error") or
                                                                         "on"))
        t = wait(lambda: (lambda tb: tb if "Log in" in tb else None)(table_of(bk)), 30)
        if not line(bool(t), "element table", f"{len(t or {})} elements; partial: {bk.partial}"):
            return 1
        for name in ("User name", "Password", "Notes", "Remember me", "Log in", "Count"):
            e = t.get(name)
            line(e is not None, f"element {name!r}", f"#{e.id} {e.role} {tuple(int(v) for v in e.rect)}" if e else
                 "missing")
        pw = t.get("Password")
        line(bool(pw and pw.password and pw.value is None), "password field flagged, no value")
        line(t.get("Notes") is not None and t["Notes"].role in ("text", "entry multi line"), "notes is multi-line",
             t["Notes"].role if t.get("Notes") else "")

        r = bk.act(t["Log in"], "press", None, 10)
        line(r.ok and wait(lambda: status(bk).startswith("Pressed 1"), 5), "press by element", f"{r.value or r.error}")
        x, y = centre(t["Count"])
        r = bk.post([ev.MouseMove(x, y), ev.MouseDown("left"), ev.MouseUp("left")], 10)
        line(r.ok and wait(lambda: status(bk).startswith("Pressed 2"), 5), "click by coordinates", status(bk))
        r = bk.act(t["User name"], "type", "scout", 10)
        typed = wait(lambda: (table_of(bk).get("User name") or t["User name"]).value == "scout", 5)
        line(r.ok and bool(typed), "type by element", f"{r.value or r.error}")
        r1 = bk.act(t["Notes"], "focus", None, 10)
        r2 = bk.post([ev.Text("line one\nline two")], 15)
        notes = wait(lambda: "line two" in ((table_of(bk).get("Notes") or t["Notes"]).value or ""), 5)
        line(r1.ok and r2.ok and bool(notes), "type by keys", f"{r1.value or r1.error}; {r2.error or 'posted'}")
        r = bk.act(t["Password"], "type", "x", 10)
        line(not r.ok and r.code == "refused", "typing into the password field refused", r.error or "")

        r = bk.post([ev.KeyDown("shift")], 10)
        held = bk.held(10)
        released = bk.release_all(10)
        after = bk.held(10)
        line(r.ok and held.value == ["shift"] and after.value == [], "hold and let go of a key",
             f"held {held.value}, released {released.value}, then {after.value}")

        bk.post([ev.KeyDown("shift")], 10)
        bk.wire.proc.kill()
        bk.wire.proc.wait(10)
        after = bk.held(15)
        line(after.ok and after.value == [] and bk.reconnects == 1, "killed connection with a key held",
             f"reconnected {bk.reconnects}x; held afterwards {after.value if after.ok else after.error}")

        t0 = time.monotonic()
        full = bk.capture(15)
        t1 = time.monotonic()
        same = bk.capture(15)
        t2 = time.monotonic()
        line(full.ok and same.ok and same.value is full.value, "capture timing",
             f"a full frame {(t1 - t0) * 1000:.0f} ms ({len(full.value.png) // 1024 if full.ok else 0} KiB), "
             f"an unchanged one {(t2 - t1) * 1000:.0f} ms")
        w = bk.windows(10)
        line(w.ok and any(x.get("title") == "Scout fixture" for x in w.value), "window list",
             json.dumps(w.value if w.ok else w.error)[:300])
        line(not any(MARKER in x for x in wire), "the password's text never crossed the wire",
             f"{len(wire)} lines checked")
        bk.close()
    finally:
        if not a.keep:
            d.stop()
            print("     desktop removed", flush=True)
    print("FAILED: " + ", ".join(failures) if failures else "ALL OK", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
