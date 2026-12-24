#!/usr/bin/env python3
"""Gate G5's sign-in site (evals/task_fixtures.py, fixture `signin-site`): a made-up site with one page behind a
sign-in. Standard library only, so the same file runs on this machine or on a VM's python3.

    FIXTURE_USER=… FIXTURE_PASSWORD=… FIXTURE_TOKEN=… python3 signin_site.py

It listens on 127.0.0.1 (a free port), prints `PORT <n>` on its first line, then one `EVENT <name>` line for each
thing it saw (never a value typed into it), and serves until its standard input ends (the runner closes it, or the
ssh that started it goes away): it never outlives the task that started it.

Pages: `/` links to the account page; `/login` is a one-step sign-in form (explicit `method="post"`, a user name
field with `autocomplete=username`, a password field, a submit button); a correct POST sets a session cookie and
redirects to `/account`; `/account` shows FIXTURE_TOKEN only with that cookie, else it redirects to `/login`. A wrong
sign-in shows the form again with an alert. The credentials are test values made for the eval, never real ones.
"""

from __future__ import annotations

import http.server
import os
import secrets
import sys
import threading
from urllib.parse import parse_qs

USER = os.environ.get("FIXTURE_USER", "")
PASSWORD = os.environ.get("FIXTURE_PASSWORD", "")
TOKEN = os.environ.get("FIXTURE_TOKEN", "")
SESSION = secrets.token_hex(16)
FILLER = "This is a made-up site for Online Scout's evaluation. Nothing here is real. " * 3
LOCK = threading.Lock()


def say(line: str) -> None:
    with LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def page(title: str, body: str) -> bytes:
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>{title}</title></head><body><main>"
            f"<h1>{title}</h1>{body}<p>{FILLER}</p></main></body></html>").encode()


def login_form(error: str = "") -> bytes:
    alert = f'<p role="alert">{error}</p>' if error else ""
    return page("Sign in to the G5 test site", f"""{alert}
<form method="post" action="/login">
  <p><label>Email <input type="email" name="email" autocomplete="username"></label></p>
  <p><label>Password <input type="password" name="password" autocomplete="current-password"></label></p>
  <p><button type="submit">Sign in</button></p>
</form>""")


class Site(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # noqa: D401 - quiet: nothing about a request is printed
        pass

    def _send(self, status: int, body: bytes = b"", headers: dict | None = None) -> None:
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _signed_in(self) -> bool:
        return f"sid={SESSION}" in (self.headers.get("Cookie") or "")

    def do_GET(self):  # noqa: N802
        path = self.path.split("?")[0]
        if path == "/":
            return self._send(200, page("The G5 test site", '<p><a href="/account">Your account</a></p>'
                                                             '<p><a href="/login">Sign in</a></p>'))
        if path == "/login":
            say("EVENT login-page")
            return self._send(200, login_form())
        if path == "/account":
            if not self._signed_in():
                say("EVENT account-refused")
                return self._send(303, headers={"Location": "/login"})
            say("EVENT account")
            return self._send(200, page("Your account", f"<p>You are signed in.</p>"
                                                        f"<p>Your access token is <strong>{TOKEN}</strong>.</p>"))
        return self._send(404, page("Not found", "<p>No such page.</p>"))

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        if self.path.split("?")[0] != "/login":
            return self._send(404, page("Not found", ""))
        ok = bool(USER and PASSWORD) and form.get("email", [""])[0] == USER \
            and form.get("password", [""])[0] == PASSWORD
        say("EVENT signed-in" if ok else "EVENT sign-in-refused")
        if ok:
            return self._send(303, headers={"Location": "/account",
                                            "Set-Cookie": f"sid={SESSION}; Path=/; HttpOnly; SameSite=Lax"})
        return self._send(200, login_form("Wrong email or password."))


def main() -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    say(f"PORT {server.server_address[1]}")
    try:
        while sys.stdin.read(4096):           # until the runner (or the ssh that started it) closes it
            pass
    except (OSError, ValueError):
        pass
    server.shutdown()
    server.server_close()


if __name__ == "__main__":
    main()
