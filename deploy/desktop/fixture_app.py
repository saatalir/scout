#!/usr/bin/env python3
"""A small GTK 3 window for the live check of the desktop helper (V2 C4, scripts/desktop_check.py). Not part of the
image: the check copies it into a running desktop's /tmp and starts it there with `podman exec -d`.

What it shows, each with an accessible name: a user-name entry, a password entry pre-filled with MARKER (the check
proves that text never leaves the helper), a multi-line notes area, a check box, a "Log in" button and a "Count"
button; the status label says how often a button was pressed and what the user-name entry holds. It never prints
the password field's text.

`--record FILE` (gate G5's desktop task, evals/task_fixtures.py `desktop-app`): one JSON line once the window is up,
then one per button press, what the fixture was told: the button's name and what the user-name entry held then
(`record`). Never the password field's text. Without it nothing is written, as before.
"""

from __future__ import annotations

import argparse
import json
import time

MARKER = "fixture-secret-7f3a"
TITLE = "Scout fixture"


def record(path, button: str | None, user: str = "") -> dict:
    """One press, as the eval reads it back: the button and the user-name entry's text (never the password's).
    With no button: the first line, written once the window is up (`ready`)."""
    event = {"at": round(time.time(), 3), "button": button, "user": user} if button else \
        {"at": round(time.time(), 3), "ready": True}
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(event) + "\n")
    return event


def named(widget, name):
    widget.get_accessible().set_name(name)
    return widget


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--record", help="append one JSON line per button press to this file")
    a = ap.parse_args()
    import gi
    gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk
    win = Gtk.Window(title=TITLE)
    win.set_default_size(600, 420)
    win.move(0, 0)
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=16)
    win.add(box)
    status = named(Gtk.Label(label="Pressed 0"), "Status")
    user = named(Gtk.Entry(), "User name")
    secret = named(Gtk.Entry(), "Password")
    secret.set_visibility(False)
    secret.set_text(MARKER)
    notes = named(Gtk.TextView(), "Notes")
    notes.set_size_request(400, 80)
    remember = named(Gtk.CheckButton(label="Remember me"), "Remember me")
    login = named(Gtk.Button(label="Log in"), "Log in")
    count = named(Gtk.Button(label="Count"), "Count")
    pressed = [0]

    def press(button):
        pressed[0] += 1
        record(a.record, button.get_label(), user.get_text())
        status.set_text(f"Pressed {pressed[0]}; user {user.get_text()}")
        status.get_accessible().set_name(status.get_text())

    login.connect("clicked", press)
    count.connect("clicked", press)
    for w in (status, user, secret, notes, remember, login, count):
        box.pack_start(w, False, False, 0)
    win.connect("destroy", Gtk.main_quit)
    win.show_all()
    record(a.record, None)
    Gtk.main()


if __name__ == "__main__":
    main()
