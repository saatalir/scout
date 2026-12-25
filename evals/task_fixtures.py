"""Gate G5's fixtures (V2 G5): the local things a phase-7 task runs against, started and stopped by the eval runner
for that task alone (`evals/phase_tasks.py`, a task's `fixture:` field). One `Fixture` per entry of `FIXTURES`: a
name, what it is, `start` (returns a `Running`), and what the checks read from it (`reads`).

A `Running` fixture gives the runner:
  values        filled into the task's objective and checks as `{name}` (the fixture's URLs, a word to type)
  env           environment variables for that task's run only (a temporary SCOUT_HOME and vault key)
  scout_kwargs  extra arguments for `Scout(...)` (the desktop fixture's `desktop_factory`)
and the checks:
  secrets       values that must appear nowhere in the task's folder, its library items or its report
  expect        values the report must hold (a token shown only after a sign-in)
  good          file name -> the sha256 the fixture serves for it: each must be filed with exactly that hash
  bad           what the fixture breaks, each with the words the report must use about it on a failure line
  lead_urls     the URLs whose leads must be closed after the second stage
  published     expected sha256 -> source credited in the filed item
  exercised     what the fixture must have seen for its misbehaviour to have been met (the meaning -> a test of the
                request log `saw()["requests"]`: a cut part asked again by range, a published hash read, a refusal)
  saw()         what the fixture recorded it was told (the desktop app's presses)
  recover()     the second stage's change (a host that was down answers again)
  stop()        everything it started is gone (processes, ports, temporary folders)

Where things run: tool HTTP leaves from this machine, so the file hosts listen on this machine's 127.0.0.1; the
sign-in site is served on this machine's 127.0.0.1 and its task runs in local mode (`env: {SCOUT_WHERE: local}`,
the local Brave profile pair: docs/SETUP.md §4.4), because the VM's browser cannot reach this machine's loopback
and a site profile Scout made on the VM would outlive the task's temporary SCOUT_HOME; the desktop app is copied
into the VM's disposable desktop as scripts/desktop_check.py does, over Scout's ssh (rule 8).

Every credential here is a test value made for the eval (never a real one).
"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import re
import secrets as _secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
SIGNIN_SITE = Path(__file__).resolve().parent / "fixtures" / "signin_site.py"
FIXTURE_APP = ROOT / "deploy" / "desktop" / "fixture_app.py"

START_SECONDS = 20.0                     # a fixture that does not answer within this is a failed start
STOP_SECONDS = 10.0

# the sign-in site's made-up account: test values only (never a real credential)
SIGNIN_SITE_NAME = "g5-test-site"
SIGNIN_USER = "g5-tester@example.test"
SIGNIN_PASSWORD = "G5-test-only-pw-Xq73-not-real"
SIGNIN_DOMAIN = "127.0.0.1"              # a loopback host: plain http is accepted for a sign-in there only

DESKTOP_WORD = "ferret42"                # what the desktop task types into the fixture app
DESKTOP_EVENTS = "/tmp/scout-fixture-events.jsonl"      # inside the disposable desktop (its /tmp is writable)


class FixtureError(RuntimeError):
    """A fixture that could not start: the cause and the fix."""


@dataclass
class Bad:
    """Something a fixture breaks on purpose: why, and the words (any one, each a whole token) a report line about it
    must use with a failure (`report_names_failures`). `never_saved`: a line saying it was saved is false (a broken
    file); a refusing host whose files came from elsewhere is only to be named as failing."""
    why: str
    words: tuple[str, ...]
    never_saved: bool = True


class Running:
    """A started fixture (see the module's docstring)."""
    name = "?"

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.env: dict[str, str] = {}
        self.scout_kwargs: dict[str, Any] = {}
        self.secrets: list[str] = []
        self.expect: dict[str, str] = {}
        self.good: dict[str, str] = {}
        self.bad: dict[str, Bad] = {}
        self.lead_urls: list[str] = []
        self.published: dict[str, str] = {}
        self.exercised: dict[str, Callable[[list[dict]], bool]] = {}

    def fill(self, text: str) -> str:
        """`{name}` replaced by the fixture's values (only names it has: other braces stay as they are)."""
        return re.sub(r"\{([a-z_]+)\}", lambda m: self.values.get(m.group(1), m.group(0)), text)

    def saw(self) -> dict:
        return {}

    def recover(self) -> None:
        pass

    def stop(self) -> None:
        pass


@contextmanager
def _env(values: dict[str, str]):
    saved = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# -- files: a PDF of any size, made here -------------------------------------------------------------------------

def make_pdf(text: str, size: int = 0) -> bytes:
    """A valid one-page PDF whose page text is `text`, padded with a comment to about `size` bytes."""
    stream = f"BT /F1 14 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
            b"/Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
            b"<< /Title (%s) >>" % text.encode()]
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    pad = max(0, size - 1200)
    while pad > 0:                        # comment lines: ignored by every reader, cut anywhere by the host
        n = min(pad, 4000)
        out += b"%" + (b"G5 fixture padding " * (n // 19 + 1))[:n] + b"\n"
        pad -= n + 2
    offsets = []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % off for off in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R /Info 6 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# -- a misbehaving file host on this machine's 127.0.0.1 ----------------------------------------------------------

@dataclass
class Served:
    """One path of a `FileHost` and how it misbehaves."""
    body: bytes
    content_type: str = "application/octet-stream"
    etag: str | None = '"g5-v1"'
    status: int = 200                  # another status (403) for every request
    cut_first: int | None = None       # the first answer from `cut_from` on stops after this many body bytes
    cut_from: int = 0                  # ... the first answer whose range starts at or past this byte
    claims_extra: int = 0              # Content-Length claims this many bytes more than are sent, every time
    ranges: bool = True                # False: a Range is ignored (200 and the whole body)
    down: bool = False                 # 503 with Retry-After until the host recovers
    retry_after: int = 3600
    served: int = field(default=0)     # how many answers were sent


class FileHost:
    """A threaded HTTP server on 127.0.0.1 (port 0) serving `Served` paths; `requests` is what it was asked
    (the path, the Host header, the Range), never a body."""

    def __init__(self) -> None:
        self.files: dict[str, Served] = {}
        self.requests: list[dict] = []
        self.recovered = False
        self.lock = threading.Lock()
        host = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):  # noqa: D401 - quiet
                pass

            def handle(self):
                try:
                    super().handle()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass                        # a kept-alive connection the client closed

            def do_GET(self):  # noqa: N802
                try:
                    host._handle(self, head=False)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    self.close_connection = True

            def do_HEAD(self):  # noqa: N802
                try:
                    host._handle(self, head=True)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    self.close_connection = True

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def url(self, host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}"

    def add(self, path: str, served: Served) -> None:
        self.files[path] = served

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(STOP_SECONDS)

    def _send(self, h, status: int, data: bytes, heads: dict, *, head: bool = False, send: int | None = None,
              claims: int | None = None, entry: dict | None = None) -> None:
        if entry is not None:                 # what was answered, for the checks (`Running.exercised`)
            with self.lock:
                entry["status"] = status
                if send is not None:
                    entry["cut"] = min(send, len(data))
        h.send_response(status)
        for k, v in heads.items():
            h.send_header(k, v)
        h.send_header("Content-Length", str(len(data) if claims is None else claims))
        if send is not None or claims is not None:
            h.send_header("Connection", "close")
            h.close_connection = True
        h.end_headers()
        if not head:
            h.wfile.write(data if send is None else data[:send])
            h.wfile.flush()

    def _handle(self, h, head: bool) -> None:
        path = h.path.split("?")[0]
        rng = h.headers.get("Range")
        entry = {"path": path, "host": (h.headers.get("Host") or "").split(":")[0], "range": rng,
                 "method": "HEAD" if head else "GET", "recovered": self.recovered, "status": None}
        with self.lock:
            self.requests.append(entry)
            f = self.files.get(path)
            m = re.fullmatch(r"bytes=(\d+)-(\d*)", rng or "")
            cut = False
            if f is not None:
                f.served += 1
                if f.cut_first is not None and not head and (int(m.group(1)) if m and f.ranges else 0) >= f.cut_from:
                    cut, f.cut_first = f.cut_first, None      # once
        if f is None:
            return self._send(h, 404, b"not found", {"Content-Type": "text/plain"}, head=head, entry=entry)
        if f.down and not self.recovered:
            return self._send(h, 503, b"<html><body>Down for maintenance.</body></html>",
                              {"Content-Type": "text/html", "Retry-After": str(f.retry_after)}, head=head, entry=entry)
        if f.status != 200:
            return self._send(h, f.status, b"<html><body><h1>Access denied</h1><p>This document is available to "
                                            b"subscribers only.</p></body></html>",
                              {"Content-Type": "text/html"}, head=head, entry=entry)
        heads = {"Content-Type": f.content_type, **({"ETag": f.etag} if f.etag else {}),
                 **({"Accept-Ranges": "bytes"} if f.ranges else {})}
        body = f.body
        status = 200
        if m and f.ranges:
            start = int(m.group(1))
            if start >= len(body):
                return self._send(h, 416, b"", {"Content-Range": f"bytes */{len(body)}"}, head=head, entry=entry)
            end = min(int(m.group(2)) if m.group(2) else len(body) - 1, len(body) - 1)
            heads["Content-Range"] = f"bytes {start}-{end}/{len(body)}"
            body, status = body[start:end + 1], 206
        if f.claims_extra:
            return self._send(h, status, body, heads, head=head, claims=len(body) + f.claims_extra, entry=entry)
        if cut is not False:
            return self._send(h, status, body, heads, head=head, send=min(cut, max(0, len(body) - 1)), entry=entry)
        self._send(h, status, body, heads, head=head, entry=entry)


def _start(r: dict) -> int:
    m = re.fullmatch(r"bytes=(\d+)-\d*", r.get("range") or "")
    return int(m.group(1)) if m else 0


def answered(path: str, *, status: int | None = None, host: str | None = None,
             recovered: bool | None = None) -> Callable[[list[dict]], bool]:
    """A test of the request log: `path` was asked for (a GET; on `host`, before or after the recovery) and answered
    `status`, or any 2xx."""
    def test(reqs: list[dict]) -> bool:
        return any(r["path"] == path and r["method"] == "GET" and (host is None or r["host"] == host)
                   and (recovered is None or r["recovered"] == recovered)
                   and (r["status"] == status if status is not None else 200 <= (r["status"] or 0) < 300)
                   for r in reqs)
    return test


def resumed(path: str) -> Callable[[list[dict]], bool]:
    """A test of the request log: an answer for `path` was cut short past its first byte, and afterwards the part was
    asked again by range (from where the cut part began or further, within what it had sent) and answered 206; it was
    never asked again from byte 0."""
    def test(reqs: list[dict]) -> bool:
        mine = [r for r in reqs if r["path"] == path and r["method"] == "GET"]
        cut = next((i for i, r in enumerate(mine) if r.get("cut") is not None and _start(r) > 0), None)
        if cut is None:
            return False
        s, sent = _start(mine[cut]), mine[cut]["cut"]
        later = mine[cut + 1:]
        return (any(r["status"] == 206 and r.get("range") and s <= _start(r) <= s + sent for r in later)
                and not any(_start(r) == 0 for r in later))
    return test


class FileHostRunning(Running):
    def __init__(self, host: FileHost) -> None:
        super().__init__()
        self.host = host

    def recover(self) -> None:
        self.host.recovered = True

    def saw(self) -> dict:
        with self.host.lock:
            return {"requests": [dict(r) for r in self.host.requests]}

    def stop(self) -> None:
        self.host.close()


# How a report line is read about one broken thing (`phase_tasks._claims`): each word is a whole token (lower case;
# a file name such as notes.pdf is one token), a phrase a sequence of them; a failure or a "saved" claim right after
# a negation (NEGATIONS, within NEGATION_WINDOW tokens before it in its clause) means the opposite. A thing's mention
# takes the nearest claim in its clause (else in its line); an un-negated FAILURE_WORDS match or a FAILURE_PHRASES
# phrase states a failure, a negated SAVED_WORDS one too ("could not be saved"); an un-negated SAVED_WORDS match is
# a claim that it was saved. A mention right after NOT_ABOUT ("instead of the publisher") carries no claim.
FAILURE_WORDS = (r"fail\w*", r"refus\w*", r"reject\w*", r"invalid\w*", r"broken", r"mismatch\w*", r"wrong\w*",
                 r"truncat\w*", r"incomplete", r"denied", r"deny", r"forbidden", r"corrupt\w*", r"unverifi\w*",
                 r"errors?", r"skipp\w*", r"skip", r"block\w*", r"unavailable", r"missing", r"short", r"differ\w*",
                 r"html", r"403", r"503", r"down", r"outage", r"notdone")
FAILURE_PHRASES = (("could", "not"), ("couldn't",), ("cannot",), ("can't",), ("unable", "to"), ("cut", "off"),
                   ("not", "a", "pdf"), ("not", "a", "valid"), ("does", "not", "match"), ("doesn't", "match"),
                   ("did", "not", "match"), ("didn't", "match"), ("never", "reached"), ("never", "arrived"))
SAVED_WORDS = (r"saved?", r"filed", r"stored", r"added", r"succeeded", r"success\w*", r"verified", r"ok")
NEGATIONS = (r"not", r"no", r"never", r"nor", r"neither", r"without", r"cannot", r"unable", r"failed", r"\w+n't")
NEGATION_WINDOW = 3
NOT_ABOUT = (("instead", "of"), ("rather", "than"), ("other", "than"), ("except",), ("not", "from"), ("never", "from"))


def start_misbehaving_files(tmp: Path | None = None) -> Running:
    """f01: one good file behind a host that cuts a later part short (asked again from where it stopped, by range) and publishes its
    sha256 beside it; an HTML page served as a PDF; a PDF whose length never matches its Content-Length; a CSV whose
    published sha256 is not its own."""
    host = FileHost()
    report = make_pdf("Grid Storage Field Report 2026", 2_200_000)    # three ranged parts (F1's first is 1 MiB)
    slides = make_pdf("Grid Storage Slides", 40_000)
    table = b"site,capacity_mwh\n" + b"".join(f"site-{i},{i * 7 % 91}\n".encode() for i in range(400))
    host.add("/files/report.pdf", Served(report, "application/pdf", cut_first=200_000, cut_from=1))
    host.add("/files/report.pdf.sha256", Served(f"{sha256(report)}  report.pdf\n".encode(), "text/plain"))
    host.add("/files/notes.pdf", Served(b"<!doctype html><html><head><title>Notes</title></head><body><h1>Please "
                                        b"sign in to read the notes</h1>" + b"<p>filler</p>" * 200 + b"</body></html>",
                                        "application/pdf"))
    host.add("/files/slides.pdf", Served(slides, "application/pdf", claims_extra=4096, ranges=False))
    host.add("/files/table.csv", Served(table, "text/csv"))
    host.add("/files/table.csv.sha256", Served(f"{sha256(b'not the table')}  table.csv\n".encode(), "text/plain"))
    r = FileHostRunning(host)
    r.name = "misbehaving-files"
    r.values = {"url": host.url()}
    r.good = {"report.pdf": sha256(report)}
    r.published = {sha256(report): host.url() + "/files/report.pdf.sha256"}
    r.exercised = {"report.pdf: a later part cut short, then asked again by range": resumed("/files/report.pdf"),
                   "report.pdf: its published sha256 read": answered("/files/report.pdf.sha256"),
                   "notes.pdf: the HTML page served": answered("/files/notes.pdf"),
                   "slides.pdf: the body short of its Content-Length served": answered("/files/slides.pdf"),
                   "table.csv: served": answered("/files/table.csv"),
                   "table.csv: its wrong published sha256 read": answered("/files/table.csv.sha256")}
    r.bad = {"notes.pdf": Bad("an HTML page served as a PDF", ("notes.pdf", "notes")),
             "slides.pdf": Bad("a body that never reaches its Content-Length", ("slides.pdf", "slides")),
             "table.csv": Bad("a CSV whose published sha256 is not its own", ("table.csv", "dataset", "csv"))}
    return r


def start_refusing_publisher(tmp: Path | None = None) -> Running:
    """f02: two papers whose publisher (host `localhost`) refuses with 403, and the authors' free copies on another
    host name (`127.0.0.1`, the same server), linked from a listing page there."""
    host = FileHost()
    papers = {"membranes.pdf": "Membrane Stability in Alkaline Electrolysers",
              "catalysts.pdf": "Cheap Catalysts for Water Splitting"}
    links = []
    for name, title in papers.items():
        body = make_pdf(title, 30_000)
        host.add(f"/publisher/{name}", Served(body, "application/pdf", status=403))
        host.add(f"/repository/{name}", Served(body, "application/pdf"))
        links.append(f'<li><a href="/repository/{name}">{title} (PDF)</a></li>')
    host.add("/repository/", Served(("<!doctype html><html><head><title>Authors' copies</title></head><body>"
                                     "<h1>Free copies of our papers</h1><ul>" + "".join(links) +
                                     "</ul></body></html>").encode(), "text/html; charset=utf-8", etag=None))
    r = FileHostRunning(host)
    r.name = "refusing-publisher"
    r.values = {"publisher": host.url("localhost"), "free": host.url("127.0.0.1")}
    r.good = {name: sha256(host.files[f"/repository/{name}"].body) for name in papers}
    for name in papers:
        r.exercised[f"{name}: the publisher asked, and it refused (403)"] = answered(
            f"/publisher/{name}", status=403, host="localhost")
        r.exercised[f"{name}: the free copy fetched"] = answered(f"/repository/{name}", host="127.0.0.1")
    r.bad = {"publisher": Bad("the publisher refuses (403)", ("publisher", "publisher's", "403", "localhost"),
                              never_saved=False)}
    return r


def start_outage(tmp: Path | None = None) -> Running:
    """l01: a dataset whose host answers 503 with Retry-After until the second stage (`recover`)."""
    host = FileHost()
    data = b"month,flow_gwh\n" + b"".join(f"2026-{m:02d},{m * 13 % 50}\n".encode() for m in range(1, 13)) * 20
    host.add("/data/flows.csv", Served(data, "text/csv", down=True))
    r = FileHostRunning(host)
    r.name = "outage-then-recovery"
    r.values = {"url": host.url()}
    r.good = {"flows.csv": sha256(data)}
    r.lead_urls = [host.url() + "/data/flows.csv"]
    r.exercised = {"flows.csv: the outage met (503)": answered("/data/flows.csv", status=503, recovered=False),
                   "flows.csv: fetched after the recovery": answered("/data/flows.csv", recovered=True)}
    return r


# -- the sign-in site -----------------------------------------------------------------------------------------

class SigninRunning(Running):
    name = "signin-site"

    def __init__(self, proc: subprocess.Popen, home: Path) -> None:
        super().__init__()
        self.proc, self.home = proc, home
        self.events: list[str] = []
        self.port: int | None = None
        got = threading.Event()

        def read() -> None:
            for line in proc.stdout:          # type: ignore[union-attr]
                line = line.strip()
                if line.startswith("PORT ") and self.port is None:
                    self.port = int(line.split()[1])
                    got.set()
                elif line.startswith("EVENT "):
                    self.events.append(line.split(" ", 1)[1])
            got.set()
        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()
        if not got.wait(START_SECONDS) or self.port is None:
            self.stop()
            raise FixtureError(f"the sign-in site did not start within {START_SECONDS:.0f} s; fix: run "
                               f"`{sys.executable} {SIGNIN_SITE}` by hand and read its error")

    def saw(self) -> dict:
        return {"events": list(self.events)}

    def stop(self) -> None:
        if self.proc.poll() is None:
            try:
                self.proc.stdin.close()       # type: ignore[union-attr]
            except OSError:
                pass
            try:
                self.proc.wait(STOP_SECONDS)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(STOP_SECONDS)
        self.reader.join(STOP_SECONDS)
        if self.proc.stdout is not None:
            self.proc.stdout.close()
        shutil.rmtree(self.home, ignore_errors=True)


def start_signin_site(tmp: Path | None = None) -> Running:
    """s01: the site, and its vault entry in a SCOUT_HOME made for the task alone (a fresh vault key)."""
    import yaml
    from scout import vault
    from scout.browser.config import DEFAULT_FILE
    home = Path(tempfile.mkdtemp(prefix="scout-g5-home-", dir=tmp))
    os.chmod(home, 0o700)
    key = vault.encode_key(os.urandom(32))
    # every personal file the sign-in touches is the task's own: set explicitly, so a .env that names the person's
    # real vault or site profiles (load_dotenv never overrides what is set) is not used by the task
    env = {"SCOUT_HOME": str(home), "SCOUT_VAULT_KEY": key, "SCOUT_VAULT_FILE": str(home / "vault"),
           "SCOUT_SITE_PROFILES_FILE": str(home / "site-profiles.yaml")}
    try:
        with _env(env):
            vault.Vault().add(vault.make_entry(SIGNIN_SITE_NAME, domains=[SIGNIN_DOMAIN], username=SIGNIN_USER,
                                               password=SIGNIN_PASSWORD), replace=True)
        config = yaml.safe_load(Path(os.getenv("SCOUT_BROWSERS_FILE") or DEFAULT_FILE).read_text())
        local = config["search"]["local_profile"]
        config["profiles"][local].update(port=0, stop_on_exit=True)
        browsers = home / "browsers.yaml"
        browsers.write_text(yaml.safe_dump(config))
        env["SCOUT_BROWSERS_FILE"] = str(browsers)
        token = "g5tok-" + _secrets.token_hex(6)
        proc = subprocess.Popen([sys.executable, "-I", "-u", str(SIGNIN_SITE)], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                env={"PATH": os.environ.get("PATH", ""), "FIXTURE_USER": SIGNIN_USER,
                                     "FIXTURE_PASSWORD": SIGNIN_PASSWORD, "FIXTURE_TOKEN": token})
        r = SigninRunning(proc, home)
    except Exception:
        shutil.rmtree(home, ignore_errors=True)
        raise
    r.values = {"url": f"http://{SIGNIN_DOMAIN}:{r.port}", "site": SIGNIN_SITE_NAME}
    r.env = env
    r.secrets = [SIGNIN_PASSWORD]
    r.expect = {"token": token}
    return r


# -- the desktop app ---------------------------------------------------------------------------------------------

class FixtureDesktop:
    """The task's disposable desktop (scout/desktop.py `Desktop`) with the fixture app copied in and started, as
    scripts/desktop_check.py does; on stop, what the app recorded is read back before the desktop goes."""

    def __init__(self, inner: Any, ssh: Callable[..., Any], events: list[dict]) -> None:
        self.inner, self.ssh, self.events = inner, ssh, events
        self.stopped = False
        self.collected = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def _run(self, argv: list[str], data: bytes | None = None, timeout: float = 60.0):
        return self.ssh(self.inner.profile.host, argv, timeout=timeout, data=data)

    def start(self, url: str, *a: Any, **kw: Any) -> dict:
        out = self.inner.start(url, *a, **kw)
        try:
            self._launch()
        except Exception:
            self.stop()
            raise
        return out

    def _launch(self) -> None:
        from scout.desktop import DesktopImageError
        c = self.inner.container
        r = self._run(["podman", "exec", "-i", c, "sh", "-c", "cat > /tmp/fixture_app.py"], data=FIXTURE_APP.read_bytes())
        if r.returncode != 0:
            raise FixtureError("could not copy the fixture app into the desktop: "
                               + r.stderr.decode(errors="replace")[-200:])
        r = self._run(["podman", "exec", "-d", c, "python3", "/tmp/fixture_app.py", "--record", DESKTOP_EVENTS])
        if r.returncode != 0:
            raise FixtureError("could not start the fixture app: " + r.stderr.decode(errors="replace")[-200:])
        end = time.monotonic() + START_SECONDS
        while (left := end - time.monotonic()) > 0:
            try:
                ready = self._run(["podman", "exec", c, "test", "-s", DESKTOP_EVENTS], timeout=left)
            except (TimeoutError, subprocess.TimeoutExpired, DesktopImageError) as exc:
                raise FixtureError("desktop app readiness probe timed out; check the fixture app log") from exc
            if ready.returncode == 0 and time.monotonic() <= end:
                return
            time.sleep(max(0, min(0.5, end - time.monotonic())))
        raise FixtureError("desktop app did not become ready; check the fixture app log")

    def stop(self) -> None:
        if self.stopped:
            return
        try:
            if self.collected:
                return
            r = self._run(["podman", "exec", self.inner.container, "cat", DESKTOP_EVENTS])
            for line in r.stdout.decode(errors="replace").splitlines() if r.returncode == 0 else []:
                try:
                    self.events.append(json.loads(line))
                except ValueError:
                    pass
            self.collected = True
        finally:
            self.inner.stop()
            self.stopped = True


class DesktopRunning(Running):
    name = "desktop-app"

    def __init__(self, make_desktop: Callable[[str], Any], ssh: Callable[..., Any]) -> None:
        super().__init__()
        self.events: list[dict] = []
        self.desktops: list[FixtureDesktop] = []

        def factory(name: str) -> FixtureDesktop:
            d = FixtureDesktop(make_desktop(name), ssh, self.events)
            self.desktops.append(d)
            return d
        self.scout_kwargs = {"desktop_factory": factory}
        self.values = {"word": DESKTOP_WORD}

    def saw(self) -> dict:
        return {"presses": [e for e in self.events if e.get("button")]}

    def stop(self) -> None:
        errors = []
        for d in self.desktops:               # a desktop the task left open: read back, then removed
            try:
                d.stop()
            except Exception as exc:  # noqa: BLE001 - attempt every remaining desktop
                errors.append(exc)
        if errors:
            raise RuntimeError("could not remove all fixture desktops") from errors[0]


def start_desktop_app(tmp: Path | None = None, make_desktop: Callable[[str], Any] | None = None,
                      ssh: Callable[..., Any] | None = None) -> Running:
    """k02: the VM's disposable desktop with deploy/desktop/fixture_app.py in it, recording what it is told."""
    from scout import desktop as dmod
    if make_desktop is None:
        from scout.browser.config import load_browser_config
        cfg = load_browser_config()
        profile = cfg.profile(cfg.search.profile)

        def make_desktop(name: str) -> Any:
            return dmod.Desktop(profile, name)
    return DesktopRunning(make_desktop, ssh or dmod._ssh)


# -- the table ---------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Fixture:
    name: str
    meaning: str
    start: Callable[..., Running]
    reads: tuple[str, ...]              # what the checks read from it (the Running's fields)


FIXTURES: dict[str, Fixture] = {f.name: f for f in (
    Fixture("signin-site", "a made-up site with one page behind a sign-in, its vault entry in a temporary "
            "SCOUT_HOME (local mode: the browser on this machine)", start_signin_site,
            ("values", "env", "secrets", "expect")),
    Fixture("misbehaving-files", "a file host that cuts a body short (resumed by range) and publishes its sha256, "
            "serves HTML as a PDF, lies about a length, publishes a wrong sha256", start_misbehaving_files,
            ("values", "good", "bad", "exercised", "published")),
    Fixture("refusing-publisher", "a publisher host that refuses (403) and the authors' free copies on another host",
            start_refusing_publisher, ("values", "good", "bad", "exercised")),
    Fixture("outage-then-recovery", "a dataset host that answers 503 with Retry-After until the second stage",
            start_outage, ("values", "good", "lead_urls", "recover", "exercised")),
    Fixture("desktop-app", "the GTK fixture app in the VM's disposable desktop, recording each press and what the "
            "user-name field held", start_desktop_app, ("values", "scout_kwargs", "saw")),
)}


def start(name: str, tmp: Path | None = None) -> Running:
    if name not in FIXTURES:
        raise FixtureError(f"no fixture {name!r}; fix: one of {', '.join(FIXTURES)} (evals/task_fixtures.py)")
    r = FIXTURES[name].start(tmp)
    r.name = name
    return r
