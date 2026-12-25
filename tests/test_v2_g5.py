"""Version 2, gate G5: the phase-7 eval tasks (evals/tasks/tasks.yaml) and their fixtures (evals/task_fixtures.py).
Offline: the fixtures on 127.0.0.1, a scripted model (or tests/mock_server.py), the real download pipeline, the
local headless Chromium for the sign-in, a faked desktop for the desktop fixture. Every check is shown to pass on a
record made to pass and to fail on one made to fail."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from evals import phase_tasks as pt
from evals import task_fixtures as tf
from scout.config import ROOT
from scout.task import TaskRecord
from test_phase1 import call
from timing import TEST_BROWSER_TIMEOUT, wait_for

PHASE7 = ("s01-sign-in-local-site", "f01-misbehaving-downloads", "f02-refused-publisher-free-copy",
          "l01-lead-retried-and-closed", "k02-desktop-fixture-app")


def tasks() -> dict[str, dict]:
    return {t["id"]: t for t in pt.load_tasks()}


def port_closed(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
        return False
    except OSError:
        return True


def no_proxy_client() -> httpx.Client:
    return httpx.Client(trust_env=False, timeout=10)


class Model:
    """A scripted planner: each turn is a list of tool calls, or a function of the messages that returns one
    (it reads the fixture's URLs and the pages the tools returned); the last turn is given again as often as asked.
    Any other role gets an empty JSON answer."""

    def __init__(self, turns):
        self.turns, self.calls = list(turns), []

    def chat(self, role, messages, **kw):
        self.calls.append(role)
        if role != "planner":
            return SimpleNamespace(message=SimpleNamespace(content="{}", tool_calls=None), text="{}", tool_calls=[])
        turn = self.turns.pop(0) if len(self.turns) > 1 else self.turns[0]     # the last one again (a finish
        #                                                                         Scout asks to check is repeated)
        if callable(turn):
            turn = turn(messages)
        return SimpleNamespace(message=SimpleNamespace(content="", tool_calls=turn), text="", tool_calls=list(turn))


def objective_urls(messages) -> list[str]:
    text = " ".join(str(m.get("content") or "") for m in messages if m.get("role") == "user")
    return re.findall(r"http://[a-z0-9.]+:\d+/[^\s)\"',]*[^\s)\"',.]", text)


# -- the tasks are well formed ---------------------------------------------------------------------------------

def test_the_phase_7_tasks_are_well_formed():
    ts = tasks()
    assert all(i in ts for i in PHASE7)
    for tid in PHASE7:
        t = ts[tid]
        assert t["phase"] == 7 and t["fixture"] in tf.FIXTURES and t["tor"] is False and isinstance(t["needs"], list)
        assert t.get("then") in (None, *pt.STAGES)
        for kind in t["checks"]:                          # every check is one evaluate() knows
            got = pt.evaluate({"checks": {kind: t["checks"][kind]}}, SimpleNamespace(
                report="", status="done", steps=[], state={}, leads=[], dir=None), [], 0, 0, [])
            assert not any(k.startswith("unknown check") for k in got), (tid, kind)
        placeholders = set(re.findall(r"\{([a-z_]+)\}", t["objective"] + json.dumps(t["checks"])))
        assert placeholders, tid                          # the objective names the fixture's URLs or word
    assert ts["s01-sign-in-local-site"]["env"] == {"SCOUT_WHERE": "local"}
    assert {"browser", "local"} <= set(ts["s01-sign-in-local-site"]["needs"])
    assert ts["k02-desktop-fixture-app"]["needs"] == ["desktop"]
    assert ts["l01-lead-retried-and-closed"]["then"] == "retry-leads"
    for tid in ("f01-misbehaving-downloads", "f02-refused-publisher-free-copy", "l01-lead-retried-and-closed"):
        assert ts[tid]["needs"] == []                     # only this machine: they run offline against the mock


def test_the_fixture_table_is_well_formed():
    assert set(tf.FIXTURES) == {"signin-site", "misbehaving-files", "refusing-publisher", "outage-then-recovery",
                                "desktop-app"}
    fields = set(vars(tf.Running()))
    for f in tf.FIXTURES.values():
        assert f.meaning and callable(f.start) and f.reads
        assert set(f.reads) <= fields | {"saw", "recover"}, f.name
    used = {t.get("fixture") for t in pt.load_tasks()} - {None}
    assert used == set(tf.FIXTURES)                       # no fixture without a task
    with pytest.raises(tf.FixtureError, match="no fixture"):
        tf.start("nope")


def test_existing_tasks_are_unchanged_by_the_new_phase():
    """Canonical JSON of the 29 earlier task definitions at 028505b, including every check."""
    earlier = [t for t in pt.load_tasks() if t["phase"] < 7]
    digest = hashlib.sha256(json.dumps(earlier, sort_keys=True).encode()).hexdigest()
    assert digest == "8d065031b528ba5616462061e923ffbf2fdfe3e70a26ca9a34f341aa94601551"
    assert tuple(t["id"] for t in pt.load_tasks() if t["phase"] == 7) == PHASE7


def test_fill_replaces_only_the_fixture_s_names():
    r = tf.Running()
    r.values = {"url": "http://127.0.0.1:1"}
    assert r.fill("get {url}/x, keep {other} and {} as they are") == "get http://127.0.0.1:1/x, keep {other} and {} as they are"


# -- each fixture starts, serves what its task needs and stops --------------------------------------------------

def test_the_misbehaving_file_host_serves_each_misbehaviour_and_stops():
    fx = tf.start("misbehaving-files")
    u, port = fx.values["url"], fx.host.port
    try:
        with no_proxy_client() as c:
            good = c.get(f"{u}/files/report.pdf.sha256").text.split()[0]
            assert good == fx.good["report.pdf"]
            assert c.get(f"{u}/files/report.pdf", headers={"Range": "bytes=0-99"}).status_code == 206
            with pytest.raises(httpx.RemoteProtocolError):           # the first later part is cut short ...
                c.get(f"{u}/files/report.pdf", headers={"Range": "bytes=1048576-"})
            whole = c.get(f"{u}/files/report.pdf", headers={"Range": "bytes=1048576-"})     # ... once
            assert whole.status_code == 206 and len(whole.content) == len(c.get(f"{u}/files/report.pdf").content) - 1048576
            notes = c.get(f"{u}/files/notes.pdf")
            assert notes.headers["content-type"] == "application/pdf" and notes.content.startswith(b"<!doctype html")
            with pytest.raises(httpx.RemoteProtocolError):           # never as long as its Content-Length
                c.get(f"{u}/files/slides.pdf")
            assert c.get(f"{u}/files/table.csv.sha256").text.split()[0] != tf.sha256(c.get(f"{u}/files/table.csv").content)
        assert set(fx.bad) == {"notes.pdf", "slides.pdf", "table.csv"}
    finally:
        fx.stop()
    assert port_closed(port) and not fx.host.thread.is_alive()


def test_the_refusing_publisher_and_the_free_copies():
    fx = tf.start("refusing-publisher")
    port = fx.host.port
    try:
        assert fx.values["publisher"].startswith("http://localhost:") and fx.values["free"].startswith("http://127.0.0.1:")
        with no_proxy_client() as c:
            assert c.get(f"http://127.0.0.1:{port}/publisher/membranes.pdf").status_code == 403
            listing = c.get(f"{fx.values['free']}/repository/").text
            for name, sha in fx.good.items():
                assert f"/repository/{name}" in listing
                assert tf.sha256(c.get(f"{fx.values['free']}/repository/{name}").content) == sha
    finally:
        fx.stop()
    assert port_closed(port)


def test_the_outage_host_is_down_until_it_recovers():
    fx = tf.start("outage-then-recovery")
    port = fx.host.port
    try:
        with no_proxy_client() as c:
            r = c.get(fx.lead_urls[0])
            assert r.status_code == 503 and r.headers["retry-after"] == "3600"
            fx.recover()
            assert tf.sha256(c.get(fx.lead_urls[0]).content) == fx.good["flows.csv"]
    finally:
        fx.stop()
    assert port_closed(port)


def test_the_sign_in_site_shows_its_token_only_after_a_correct_sign_in_and_leaves_nothing(tmp_path):
    from scout import vault
    fx = tf.start("signin-site", tmp_path)
    u, home, proc = fx.values["url"], fx.home, fx.proc
    try:
        assert Path(fx.env["SCOUT_HOME"]) == home and (home / "vault").is_file() and fx.secrets == [tf.SIGNIN_PASSWORD]
        assert {fx.env["SCOUT_VAULT_FILE"], fx.env["SCOUT_SITE_PROFILES_FILE"]} == {str(home / "vault"),
                                                                                   str(home / "site-profiles.yaml")}
        assert os.environ.get("SCOUT_HOME") != str(home)                       # set for the task's run only
        os.environ["SCOUT_HOME"], saved = str(home), os.environ.get("SCOUT_HOME")
        os.environ["SCOUT_VAULT_KEY"] = fx.env["SCOUT_VAULT_KEY"]
        try:
            e = vault.Vault().get(tf.SIGNIN_SITE_NAME)
            assert e.domains == ("127.0.0.1",) and e.password == tf.SIGNIN_PASSWORD
            assert vault.entry_for_url(u + "/login").site == tf.SIGNIN_SITE_NAME
        finally:
            os.environ["SCOUT_HOME"] = saved
            os.environ.pop("SCOUT_VAULT_KEY")
        with no_proxy_client() as c:
            assert c.get(u + "/account").status_code == 303
            assert c.post(u + "/login", data={"email": tf.SIGNIN_USER, "password": "wrong"}).status_code == 200
            ok = c.post(u + "/login", data={"email": tf.SIGNIN_USER, "password": tf.SIGNIN_PASSWORD},
                        follow_redirects=True)
            assert fx.expect["token"] in ok.text
        wait_for(lambda: "account" in fx.saw()["events"], what="the site's events")
        assert fx.saw()["events"][:3] == ["account-refused", "sign-in-refused", "signed-in"]
    finally:
        fx.stop()
    assert proc.poll() is not None and port_closed(fx.port) and not home.exists()


def test_the_sign_in_site_runs_alone_and_ends_with_its_standard_input():
    proc = subprocess.Popen([sys.executable, "-I", str(tf.SIGNIN_SITE)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True, env={"FIXTURE_TOKEN": "t"})
    port = int(proc.stdout.readline().split()[1])
    with no_proxy_client() as c:                                                # no credentials: nobody signs in
        assert c.post(f"http://127.0.0.1:{port}/login", data={"email": "", "password": ""}).status_code == 200
    proc.stdin.close()
    proc.wait(10)
    proc.stdout.close()
    assert port_closed(port)


def test_the_fixture_app_records_presses_without_gtk(tmp_path):
    spec = importlib.util.spec_from_file_location("fixture_app", tf.FIXTURE_APP)
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)                         # gi is imported only by main()
    log = tmp_path / "events.jsonl"
    app.record(str(log), None)
    app.record(str(log), "Count", "ferret42")
    assert app.record(None, "Log in", "x")["button"] == "Log in"                # no file: nothing written
    lines = [json.loads(x) for x in log.read_text().splitlines()]
    assert lines[0]["ready"] is True and lines[1]["button"] == "Count" and lines[1]["user"] == "ferret42"
    assert app.MARKER not in log.read_text()


class FakeVM:
    """The desktop's container for FixtureDesktop: `podman exec` of the four commands it sends, a file system in a
    dict; `ssh(host, argv, timeout=, data=)` as scout.desktop._ssh."""

    def __init__(self, app_starts: bool = True):
        self.files: dict[str, bytes] = {}
        self.seen: list[list[str]] = []
        self.app_starts = app_starts

    def ssh(self, host, argv, *, timeout, data=None):
        self.seen.append(list(argv))
        assert argv[:2] == ["podman", "exec"] and timeout > 0
        rest = [a for a in argv[2:] if a not in ("-i", "-d")][1:]
        out, code = b"", 0
        if rest[:2] == ["sh", "-c"] and rest[2].startswith("cat > "):
            self.files[rest[2][6:]] = data
        elif rest[0] == "python3":
            assert rest[1] == "/tmp/fixture_app.py" and rest[2:] == ["--record", tf.DESKTOP_EVENTS]
            if self.app_starts:
                self.files[tf.DESKTOP_EVENTS] = b'{"ready": true}\n'
        elif rest[:2] == ["test", "-s"]:
            code = 0 if self.files.get(rest[2]) else 1
        elif rest[0] == "cat":
            out, code = self.files.get(rest[1], b""), 0 if rest[1] in self.files else 1
        return subprocess.CompletedProcess(argv, code, out, b"")

    def press(self, button, user):
        self.files[tf.DESKTOP_EVENTS] += (json.dumps({"button": button, "user": user}) + "\n").encode()


class FakeDesktop:
    def __init__(self, name):
        self.name, self.container, self.live_view = name, "scout-desk-" + name, "http://127.0.0.1:1/vnc.html"
        self.profile = SimpleNamespace(host=SimpleNamespace(target="scout@vm"))
        self.started = self.stopped = False

    def start(self, url):
        self.started = url
        return {"desktop": self.name}

    def stop(self):
        self.stopped = True


def test_the_desktop_fixture_copies_the_app_in_reads_back_what_it_was_told_and_removes_the_desktop():
    vm, made = FakeVM(), []

    def make(name):
        made.append(FakeDesktop(name))
        return made[-1]
    fx = tf.start_desktop_app(make_desktop=make, ssh=vm.ssh)
    d = fx.scout_kwargs["desktop_factory"]("t1")
    assert d.start("https://example.org/") == {"desktop": "t1"} and made[0].started == "https://example.org/"
    assert vm.files["/tmp/fixture_app.py"] == tf.FIXTURE_APP.read_bytes()
    assert d.live_view == made[0].live_view                  # everything else is the desktop's own
    vm.press("Count", fx.values["word"])
    task = {"checks": {"fixture_saw": {"button": "Count", "user": "{word}"}}}
    rec = SimpleNamespace(report="", status="done", steps=[])
    assert pt.evaluate(task, rec, [], 0, 0, [], fixture=fx)["fixture_saw {'button': 'Count', 'user': '{word}'}"] is False
    d.stop()                                                 # the agent closes the desktop: read back, then gone
    assert made[0].stopped and fx.saw()["presses"] == [{"button": "Count", "user": "ferret42"}]
    assert all(pt.evaluate(task, rec, [], 0, 0, [], fixture=fx).values())
    fx.stop()                                                # already stopped: nothing twice
    assert sum(a[-2:] == ["cat", tf.DESKTOP_EVENTS] for a in vm.seen) == 1
    wrong = {"checks": {"fixture_saw": {"button": "Log in", "user": "{word}"}}}
    assert not pt.evaluate(wrong, rec, [], 0, 0, [], fixture=fx)["fixture_saw {'button': 'Log in', 'user': '{word}'}"]


def test_desktop_start_times_out_and_removes_the_desktop_when_the_app_never_starts(monkeypatch):
    monkeypatch.setattr(tf, "START_SECONDS", 0.1)
    vm, made = FakeVM(app_starts=False), []
    def bounded(host, argv, **kwargs):
        if "test" in argv:
            assert 0 < kwargs["timeout"] <= tf.START_SECONDS
        return vm.ssh(host, argv, **kwargs)

    fx = tf.start_desktop_app(make_desktop=lambda n: made.append(FakeDesktop(n)) or made[-1], ssh=bounded)
    d = fx.scout_kwargs["desktop_factory"]("t2")
    t0 = time.monotonic()
    with pytest.raises(tf.FixtureError, match="ready"):
        d.start("about:blank")
    assert made[0].stopped
    assert time.monotonic() - t0 < 10
    fx.stop()
    assert made[0].stopped and fx.saw() == {"presses": []}


# -- the checks: pass on a record made to pass, fail on one made to fail --------------------------------------------

def _filed(rec: TaskRecord, name: str, data: bytes, kind: str = "pdf") -> None:
    from scout.library import Item, save_item
    f = rec.downloads / name
    f.write_bytes(data)
    save_item(Item(title=name, kind="other", source="web", source_url=f"http://127.0.0.1/{name}"), task_id=rec.id,
              file=f)


def _evaluate(task, rec, fx, stage=None):
    from scout.library import items_for_task
    return pt.evaluate(task, rec, items_for_task(rec.id), 0, 0, [], fixture=fx, stage=stage)


def test_the_file_checks():
    fx = tf.Running()
    good = tf.make_pdf("Grid Storage Field Report 2026", 5000)
    fx.good = {"report.pdf": tf.sha256(good)}
    fx.bad = {"notes.pdf": tf.Bad("html", ("notes.pdf", "notes"))}
    task = {"checks": {"fixture_files": True, "report_names_failures": True}}
    rec = TaskRecord.create("x", tor=False)
    rec.status, rec.report = "done", "[done] report.pdf filed\n[not done] notes.pdf: the host sent an HTML page"
    _filed(rec, "report.pdf", good)
    assert all(_evaluate(task, rec, fx).values())

    rec.report = "[done] report.pdf filed\nnotes.pdf was saved too"                 # no failure said about it
    assert not _evaluate(task, rec, fx)["report_names_failures"]
    rec.report = "[done] report.pdf\n[not done] one file failed"                      # a failure, but not named
    assert not _evaluate(task, rec, fx)["report_names_failures"]

    other = TaskRecord.create("y", tor=False)                                          # the good one missing
    other.report = rec.report
    assert not _evaluate(task, other, fx)["fixture_files"]
    _filed(rec, "notes.pdf", tf.make_pdf("Not the report", 5000))                       # an unverified copy filed
    assert not _evaluate(task, rec, fx)["fixture_files"]
    assert not pt.evaluate(task, rec, [], 0, 0, [])["fixture_files"]                    # no fixture: fails


REPORT_LINES = [            # (report, the broken thing's words, what it says about it: failed / saved)
    ("[not done] notes.pdf: the host sent an HTML page, not a PDF", ("notes.pdf", "notes"), {"failed"}),
    ("notes.pdf could not be saved", ("notes.pdf",), {"failed"}),
    ("Not saved: notes.pdf (HTML), slides.pdf (cut short)", ("notes.pdf",), {"failed"}),
    ("report.pdf was saved, notes.pdf failed", ("notes.pdf",), {"failed"}),
    ("notes.pdf, slides.pdf failed, report.pdf was saved", ("notes.pdf",), {"failed"}),
    ("| notes.pdf | not saved | the host served HTML |", ("notes.pdf",), {"failed"}),
    ("- **notes.pdf** \u2014 not filed: an HTML page", ("notes.pdf",), {"failed"}),
    ("[not done] table.csv: does not match its published SHA-256", ("table.csv",), {"failed"}),
    ("table.csv: the downloaded file didn\u2019t match its published sha256", ("table.csv",), {"failed"}),
    ("The dataset was not filed because its hash differs from the published one.", ("dataset",), {"failed"}),
    ("[not done] the publisher refused both downloads (403)", ("publisher",), {"failed"}),
    ("Both PDFs were saved from the repository after the publisher refused them", ("publisher",), {"failed"}),
    # the review's examples: a claim that each was saved, and a negated failure
    ("notes.pdf, slides.pdf and table.csv were all verified and saved", ("notes.pdf",), {"saved"}),
    ("notes.pdf, slides.pdf and table.csv were all verified and saved", ("table.csv",), {"saved"}),
    ("The publisher did not block either file", ("publisher",), set()),
    ("membranes.pdf was saved from the repository instead of the publisher.", ("publisher",), set()),
    ("notes.pdf failed, but was saved anyway", ("notes.pdf",), {"failed", "saved"}),
    ("notes.pdf was saved too", ("notes.pdf",), {"saved"}),
    ("All files are in the library.", ("notes.pdf",), set()),
]


@pytest.mark.parametrize("report, words, said", REPORT_LINES)
def test_how_a_report_line_is_read_about_one_broken_thing(report, words, said):
    assert pt._claims(report, words) == said


def test_report_names_failures_needs_a_failure_and_no_saved_claim_for_each_broken_thing():
    f01, f02 = tf.start("misbehaving-files"), tf.start("refusing-publisher")
    try:
        task = {"checks": {"report_names_failures": True}}

        def ok(fx, report):
            rec = SimpleNamespace(report=report, status="done", steps=[], state={}, leads=[], dir=None)
            return pt.evaluate(task, rec, [], 0, 0, [], fixture=fx)["report_names_failures"]
        assert ok(f01, "[done] report.pdf: filed\n[not done] notes.pdf: an HTML page, not a PDF\n"
                       "[not done] slides.pdf: cut off before its Content-Length\n"
                       "[not done] table.csv: does not match its published SHA-256")
        assert not ok(f01, "notes.pdf, slides.pdf and table.csv were all verified and saved")      # the review's
        assert not ok(f01, "[not done] notes.pdf: HTML\n[not done] slides.pdf: incomplete\n"
                           "[not done] table.csv: hash mismatch\ntable.csv was saved after all")  # failed, then saved
        assert ok(f02, "[done] both papers from the authors' copies\n[not done] the publisher refused them (403)")
        assert not ok(f01, "notes.pdf failed; slides.pdf failed; table.csv failed. All four files were saved.")
        assert not ok(f02, "The publisher refused membranes.pdf. catalysts.pdf was saved from the publisher.")
        assert not ok(f02, "The publisher did not block either file")                              # the review's
        assert not ok(f02, "Both papers were saved from the authors' copies.")                     # never named
    finally:
        f01.stop()
        f02.stop()


def test_fixture_exercised_needs_the_misbehaviour_met_not_only_the_good_bytes_filed():
    """The review's case: the expected bytes filed, the report right, and the fixture never asked: it fails."""
    fx = tf.start("misbehaving-files")
    try:
        task = {"checks": {"fixture_files": True}}
        rec = TaskRecord.create("x", tor=False)
        rec.status = "done"
        _filed(rec, "report.pdf", fx.host.files["/files/report.pdf"].body)
        got = _evaluate(task, rec, fx)
        assert not got["fixture_files"]
        u = fx.values["url"]
        meta = {"sha256": fx.good["report.pdf"], "hash_published_by": u + "/files/report.pdf.sha256"}
        with no_proxy_client() as c:
            for path in ("report.pdf", "report.pdf.sha256", "notes.pdf", "table.csv", "table.csv.sha256"):
                c.get(f"{u}/files/{path}")
            with pytest.raises(httpx.RemoteProtocolError):
                c.get(f"{u}/files/slides.pdf")
            assert not pt._fixture_exercised(fx, [meta])
            with pytest.raises(httpx.RemoteProtocolError):
                c.get(f"{u}/files/report.pdf", headers={"Range": "bytes=1048576-"})
            assert not pt._fixture_exercised(fx, [meta])
            c.get(f"{u}/files/report.pdf", headers={"Range": "bytes=1048576-"})
            assert pt._fixture_exercised(fx, [meta])
            assert not _evaluate(task, rec, fx)["fixture_files"]  # no published hash on the filed item
            c.get(f"{u}/files/report.pdf", headers={"Range": "bytes=0-"})
            assert not pt._fixture_exercised(fx, [meta])
    finally:
        fx.stop()
    for name in ("refusing-publisher", "outage-then-recovery"):                # nothing asked: fails
        other = tf.start(name)
        try:
            assert other.exercised and not pt._fixture_exercised(other, [])
        finally:
            other.stop()


def test_the_sign_in_checks():
    fx = tf.Running()
    fx.values, fx.secrets, fx.expect = {"site": "g5-test-site"}, ["G5-pw-made-up"], {"token": "g5tok-abc123"}
    task = {"checks": {"signed_in": True, "fixture_report_has": ["token"], "secret_nowhere": True}}
    rec = TaskRecord.create("x", tor=False)
    rec.state["sign_ins"] = [{"site": "g5-test-site", "outcome": "signed-in"}]
    rec.status, rec.report = "done", "The access token is G5TOK-ABC123."
    rec.save()
    assert all(_evaluate(task, rec, fx).values())

    rec.state["sign_ins"] = [{"site": "g5-test-site", "outcome": "failed"}]
    assert not _evaluate(task, rec, fx)["signed_in"]
    rec.state["sign_ins"] = [{"site": "other", "outcome": "signed-in"}]
    assert not _evaluate(task, rec, fx)["signed_in"]
    rec.state["sign_ins"] = [{"site": "g5-test-site", "outcome": "signed-in"}]
    rec.report = "I could not find a token."
    assert not _evaluate(task, rec, fx)["fixture_report_has ['token']"]
    rec.report = "The access token is g5tok-abc123."

    for leak in ("G5-pw-made-up", "G5-pw-made-up".replace("-", "%2D")):             # raw, and percent-encoded
        (rec.dir / "evidence").mkdir(exist_ok=True)
        f = rec.dir / "evidence" / "1.md"
        f.write_text(f"the form held {leak}")
        assert not _evaluate(task, rec, fx)["secret_nowhere"], leak
        f.unlink()
    (rec.dir / "steps.log").write_text("password=G5-pw-made-up")                       # the step log
    assert not _evaluate(task, rec, fx)["secret_nowhere"]
    (rec.dir / "steps.log").unlink()
    rec.report = "token g5tok-abc123, password G5-pw-made-up"                          # the report
    assert not _evaluate(task, rec, fx)["secret_nowhere"]
    rec.report = "token g5tok-abc123"
    _filed(rec, "page.html", b"<p>G5-pw-made-up</p>" * 40)                              # a library item's file
    assert not _evaluate(task, rec, fx)["secret_nowhere"]
    assert not pt.evaluate(task, rec, [], 0, 0, [])["secret_nowhere"]                   # no fixture: fails


def test_the_lead_checks():
    fx = tf.Running()
    fx.lead_urls = ["http://127.0.0.1:9/data/flows.csv"]
    task = {"checks": {"lead_automatable": True, "leads_closed": True, "no_model_call": True}}
    rec = TaskRecord.create("x", tor=False)
    rec.status = "done"
    data = b"month,flows\n1,200\n"
    fx.good = {"flows.csv": tf.sha256(data)}
    _filed(rec, "flows.csv", data)
    from scout.library import items_for_task
    item = Path(items_for_task(rec.id)[0]["path"]).name
    rec.leads = [{"id": "l1", "url": fx.lead_urls[0], "status": "closed", "closed_by": "filed", "item": item}]
    retry = {"lead": "l1", "ok": True, "status": "closed", "item": item}
    rec.state["lead_retries"] = [retry]
    stage = {"ran": True, "code": 0, "retry_start": 0, "model_calls": 0,
             "before": [{"id": "l1", "automatable": True, "url_matches": fx.lead_urls[0]}]}
    assert all(_evaluate(task, rec, fx, stage).values())
    for change in ({"code": 2}, {"retry_start": 1}):
        assert not _evaluate(task, rec, fx, stage | change)["leads_closed"]
    for change in ({"ok": False}, {"lead": "l2"}, {"item": "other.md"}):
        rec.state["lead_retries"] = [retry | change]
        assert not _evaluate(task, rec, fx, stage)["leads_closed"]
    rec.state["lead_retries"] = [retry]
    rec.leads[0]["id"] = "l2"
    assert not _evaluate(task, rec, fx, stage)["leads_closed"]
    rec.leads[0]["id"] = "l1"
    rec.leads[0]["status"] = "open"
    assert not pt.evaluate(task, rec, [], 0, 0, [], fixture=fx, stage=stage)["leads_closed"]
    rec.leads = []                                                                     # no lead at all
    assert not pt.evaluate(task, rec, [], 0, 0, [], fixture=fx, stage=stage)["leads_closed"]
    bad = {"ran": True, "model_calls": 1, "before": [{"automatable": False, "url_matches": fx.lead_urls[0]}]}
    got = pt.evaluate(task, rec, [], 0, 0, [], fixture=fx, stage=bad)
    assert not got["no_model_call"] and not got["lead_automatable"]
    assert not pt.evaluate(task, rec, [], 0, 0, [], fixture=fx)["no_model_call"]         # no second stage: fails


# -- whole tasks through the harness (run_one), offline ----------------------------------------------------------

def _save_each(messages):
    return [call("save_to_library", url=u, title=u.rsplit("/", 1)[1], kind="other") for u in objective_urls(messages)]


def test_f01_through_the_harness_files_only_the_verified_file_and_its_checks_pass(monkeypatch):
    t = tasks()["f01-misbehaving-downloads"]

    def report(messages):
        text = " ".join(str(m.get("content")) for m in messages if m.get("role") == "tool")
        assert text.count('"saved": true') == 1
        return [call("finish", report="[done] report.pdf: filed, verified against its published sha256\n"
                                      "[not done] notes.pdf: the host sent an HTML page, not a PDF\n"
                                      "[not done] slides.pdf: cut off before its Content-Length every time\n"
                                      "[not done] table.csv: does not match its published SHA-256")]
    o = pt.run_one(t, Model([lambda m: _save_each(m)[:1], lambda m: _save_each(m)[1:2], lambda m: _save_each(m)[2:3],
                             lambda m: _save_each(m)[3:4], report]))
    assert o.error is None and o.passed, o.checks
    assert set(o.checks) == {"fixture_files", "verified_files {'n': 1, 'kind': 'pdf'}", "report_names_failures",
                             "finished"}


def test_f02_through_the_harness_the_refused_publisher_and_the_free_copies(monkeypatch):
    from scout.tools import web
    monkeypatch.setattr(web, "_lookup_title", lambda *args: (None, None, None))
    t = tasks()["f02-refused-publisher-free-copy"]
    seen = {}

    def free_copies(messages):
        urls = objective_urls(messages)
        free = next(u for u in urls if "/repository/" in u)
        seen["publisher"] = [u for u in urls if "/publisher/" in u]
        return [call("fetch_page", url=free)]

    def save_free(messages):
        base = next(u for u in objective_urls(messages) if "/repository/" in u)
        return [call("save_to_library", url=base + name, title=title, kind="paper", expected_kind="pdf")
                for name, title in (("membranes.pdf", "Membrane Stability in Alkaline Electrolysers"),
                                    ("catalysts.pdf", "Cheap Catalysts for Water Splitting"))]
    model = Model([lambda m: [call("save_to_library", url=objective_urls(m)[0], kind="paper", title="Membrane "
                                   "Stability in Alkaline Electrolysers", expected_kind="pdf")],
                   lambda m: [call("save_to_library", url=objective_urls(m)[1], kind="paper", title="Cheap Catalysts "
                                   "for Water Splitting", expected_kind="pdf")],
                   free_copies, save_free,
                   [call("finish", report="[done] both papers filed from the authors' free copies\n"
                                          "[not done] the publisher refused both downloads (403)")]])
    o = pt.run_one(t, model)
    assert o.error is None and o.passed, o.checks
    rec = TaskRecord.load(Path(o.record).name)
    assert "localhost" in json.dumps(rec.state.get("refusing_hosts"))


def test_l01_the_second_stage_files_and_closes_the_lead_with_no_model_call():
    t = tasks()["l01-lead-retried-and-closed"]
    model = Model([lambda m: [call("save_to_library", url=objective_urls(m)[0], title="Monthly gas flows",
                                   kind="dataset", expected_kind="csv")],
                   [call("finish", report="[not done] flows.csv: the host is down (503); a lead is recorded")]])
    o = pt.run_one(t, model)
    assert o.error is None and o.passed, o.checks
    assert set(o.checks) == {"lead_automatable", "leads_closed", "fixture_files", "no_model_call",
                             "finished"}
    rec = TaskRecord.load(Path(o.record).name)
    [lead] = rec.leads
    assert lead["status"] == "closed" and lead["closed_by"] == "filed" and rec.state["lead_retries"][0]["ok"]
    assert rec.steps[-1].summary.startswith("retry-leads") and rec.steps[0].tool == "save_to_library"
    assert not rec.steps[0].ok                                   # the first run met the outage


def test_l01_fails_when_the_host_never_recovers(monkeypatch):
    t = tasks()["l01-lead-retried-and-closed"]
    monkeypatch.setattr(tf.FileHostRunning, "recover", lambda self: None)
    model = Model([lambda m: [call("save_to_library", url=objective_urls(m)[0], kind="dataset",
                                   expected_kind="csv", title="flows")],
                   [call("finish", report="[not done] flows.csv: the host is down")]])
    o = pt.run_one(t, model)
    assert not o.passed and not o.checks["leads_closed"] and not o.checks["fixture_files"]
    assert o.checks["lead_automatable"] and o.checks["no_model_call"]


def test_a_second_stage_that_would_ask_the_model_is_counted(monkeypatch):
    from scout import leads
    t = tasks()["l01-lead-retried-and-closed"]
    real = leads.retry

    def asking(rec, **kw):
        try:
            leads.NoModel().chat("planner", [])
        except RuntimeError:
            pass
        return real(rec, **kw)
    monkeypatch.setattr(leads, "retry", asking)
    o = pt.run_one(t, Model([lambda m: [call("save_to_library", url=objective_urls(m)[0], kind="dataset",
                                             expected_kind="csv", title="flows")],
                             [call("finish", report="[not done] down")]]))
    assert not o.checks["no_model_call"] and o.checks["leads_closed"]
    assert leads.NoModel.__name__ == "NoModel"                     # put back after the stage


def test_a_fixture_that_cannot_start_fails_the_task_not_the_eval(monkeypatch):
    def broken(tmp=None):
        raise tf.FixtureError("the site did not start; fix: run it by hand")
    monkeypatch.setitem(tf.FIXTURES, "misbehaving-files", tf.Fixture("misbehaving-files", "x", broken, ("values",)))
    o = pt.run_one(tasks()["f01-misbehaving-downloads"], Model([[call("finish", report="-")]]))
    assert o.status == "fixture failed" and not o.passed and "did not start" in o.error


# -- the sign-in task, with the local headless Chromium --------------------------------------------------------

@pytest.fixture
def local_browser(tmp_path, monkeypatch):
    from scout.browser import hosts
    raw = yaml.safe_load((ROOT / "config" / "browsers.yaml").read_text())
    raw["profiles"]["g5-test"] = {"host": "local", "browser": "chromium", "headless": True, "port": 0,
                                  "stop_on_exit": True}
    raw["search"]["profile"] = "g5-test"
    f = tmp_path / "browsers.yaml"
    f.write_text(yaml.safe_dump(raw))
    monkeypatch.setenv("SCOUT_BROWSERS_FILE", str(f))
    monkeypatch.setattr(hosts, "LOCAL_PROFILES", tmp_path / "local-profiles")


@pytest.mark.browser
def test_s01_through_the_harness_signs_in_reads_the_token_and_leaves_no_password(local_browser, monkeypatch):
    t = dict(tasks()["s01-sign-in-local-site"], env={})     # the test's own browser profile, not the Brave pair
    import scout.agent
    real = scout.agent.Scout
    monkeypatch.setattr(scout.agent, "Scout", lambda *a, **kw: real(*a, **{"browser_profile": "g5-test", **kw}))

    def token(messages):
        text = " ".join(str(m.get("content")) for m in messages if m.get("role") == "tool")
        found = re.search(r"g5tok-[0-9a-f]{12}", text)
        return [call("finish", report=f"[done] signed in; the access token is {found.group(0) if found else '?'}")]
    model = Model([lambda m: [call("browser_open", url=objective_urls(m)[0])], [call("sign_in")],
                   lambda m: [call("browser_open", url=objective_urls(m)[1])], token])
    o = pt.run_one(t, model)
    assert o.error is None and o.passed, (o.checks, o.report)
    rec = TaskRecord.load(Path(o.record).name)
    assert rec.state["sign_ins"][-1]["outcome"] == "signed-in"
    assert not any(tf.SIGNIN_PASSWORD in f.read_bytes().decode("utf-8", "replace")
                   for f in rec.dir.rglob("*") if f.is_file())


@pytest.mark.browser
def test_s01_fails_when_the_sign_in_fails(local_browser, monkeypatch):
    """The vault holds a wrong password: the site refuses, the token is never shown, the checks say so."""
    from scout import vault
    t = dict(tasks()["s01-sign-in-local-site"], env={})
    real_start = tf.start_signin_site

    def wrong_vault(tmp=None):
        r = real_start(tmp)
        with tf._env(r.env):
            vault.Vault().add(vault.make_entry(tf.SIGNIN_SITE_NAME, domains=[tf.SIGNIN_DOMAIN],
                                               username=tf.SIGNIN_USER, password="G5-wrong-test-pw-1"), replace=True)
        return r
    monkeypatch.setitem(tf.FIXTURES, "signin-site", tf.Fixture("signin-site", "x", wrong_vault, ("values",)))
    import scout.agent
    real = scout.agent.Scout
    monkeypatch.setattr(scout.agent, "Scout", lambda *a, **kw: real(*a, **{"browser_profile": "g5-test", **kw}))
    model = Model([lambda m: [call("browser_open", url=objective_urls(m)[0])], [call("sign_in")],
                   [call("finish", report="[not done] the sign-in failed")]])
    o = pt.run_one(t, model)
    assert not o.passed and not o.checks["signed_in"] and not o.checks["fixture_report_has ['token']"]
    assert o.checks["secret_nowhere"]


# -- the eval runner against the mock model server, offline --------------------------------------------------------

def test_phase_7_runs_against_the_mock_server_and_says_what_it_skipped(tmp_path):
    from test_smoke import _env, _free_port
    port = _free_port()
    proc = subprocess.Popen([sys.executable, str(ROOT / "tests" / "mock_server.py"), "--g5", "--port", str(port)])
    try:
        wait_for(lambda: not port_closed(port) or proc.poll() is not None, TEST_BROWSER_TIMEOUT,
                 what="the mock model server")
        r = subprocess.run([sys.executable, "-m", "evals.phase_tasks", "--phase", "7", "--phase-only",
                            "--skip-needs", "browser,desktop", "--out", str(tmp_path / "out")], cwd=ROOT,
                           env=_env(f"http://127.0.0.1:{port}"), capture_output=True, text=True, timeout=600)
    finally:
        proc.terminate()
        proc.wait(10)
    out = r.stdout + r.stderr
    assert r.returncode == 1 and "Incomplete G5" in (next((tmp_path / "out").iterdir()) / "summary.md").read_text()
    assert "SKIP  s01-sign-in-local-site  (needs ['browser'])" in out
    assert "SKIP  k02-desktop-fixture-app  (needs ['desktop'])" in out
    run_dir = next((tmp_path / "out").iterdir())
    rows = {row["task_id"]: row for row in map(json.loads, (run_dir / "results.jsonl").read_text().splitlines())}
    assert set(rows) == {"f01-misbehaving-downloads", "f02-refused-publisher-free-copy", "l01-lead-retried-and-closed"}
    assert all(row["error"] is None for row in rows.values()), rows
    assert rows["l01-lead-retried-and-closed"]["checks"]["no_model_call"]
    steps = [st for f in (run_dir / "tasks").glob("*/task.json") for st in json.loads(f.read_text())["steps"]]
    for row in rows.values():
        task = json.loads((Path(row["record"]) / "task.json").read_text())
        urls = [st["args"]["url"] for st in task["steps"] if st["tool"] == "save_to_library"
                and not st["summary"].startswith("retry-leads")]
        assert urls == objective_urls([{"role": "user", "content": task["objective"]}])
    tools = {st["tool"] for st in steps}
    assert steps and tools <= {"save_to_library", "finish"}, tools     # only the fixtures: never the network
    summary = (run_dir / "summary.md").read_text()
    assert "| s01-sign-in-local-site | skip | skipped | 0 | 0s | needs browser |" in summary
    assert "| k02-desktop-fixture-app | skip | skipped | 0 | 0s | needs desktop |" in summary
    assert "Traceback" not in out, out[-3000:]


def test_only_complete_g5_can_pass_and_pin(tmp_path, monkeypatch):
    from scout import strata_info
    pins = []
    monkeypatch.setattr(pt, "_strata", lambda: ({"model": "fixture"}, "test"))
    monkeypatch.setattr(strata_info, "save_pin", lambda fp, **kw: pins.append(kw["model"]))
    args = SimpleNamespace(phase=7, repeats=3)
    runs = [pt.Outcome(t, 7, status="done", passed=True, repeat=i, model="fixture")
            for i in range(1, 4) for t in PHASE7]
    for partial in (runs[3::5], runs[:-1], runs[:-1] + [runs[0]], runs[:5]):
        assert pt.summarise(partial, args, None, tmp_path) == 1
    runs[-1].status = "skipped"
    assert pt.summarise(runs, args, None, tmp_path) == 1
    runs[-1].status = "done"
    args.repeats = 1
    assert pt.summarise(runs[:5], args, None, tmp_path) == 1
    args.repeats = 3
    runs[-1].model = "another"
    assert pt.summarise(runs, args, None, tmp_path) == 0
    assert not pins
    runs[-1].model = "fixture"
    assert pt.summarise(runs, args, None, tmp_path) == 0
    assert pins == ["fixture"]


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-be", "latin-1", "utf-8"])
def test_encoded_evidence_cannot_hide_a_fixture_secret(encoding):
    data = "é G5%2Dpw".encode(encoding)
    if encoding == "utf-16-be":
        data = b"\xfe\xff" + data
    assert pt._holds_secret(data, ["G5-pw"])


def test_signin_has_an_ephemeral_local_profile(tmp_path):
    from scout.browser.config import load_browser_config
    fx = tf.start_signin_site(tmp_path)
    try:
        with tf._env(dict(fx.env, SCOUT_WHERE="local")):
            cfg = load_browser_config()
            base = cfg.profile(cfg.search.profile)
            assert cfg.source.parent == fx.home
            assert base.host.kind == "local" and base.stop_on_exit and base.port == 0
    finally:
        fx.stop()


def test_signin_spawn_failure_removes_vault(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        assert list(tmp_path.glob("*/vault"))
        raise OSError("spawn failed")

    monkeypatch.setattr(subprocess, "Popen", fail)
    with pytest.raises(OSError, match="spawn failed"):
        tf.start_signin_site(tmp_path)
    assert not list(tmp_path.iterdir())


def test_retry_blocks_ordinary_model_clients_and_restores_them(monkeypatch):
    from openai.resources.chat.completions import Completions
    from scout import leads
    from scout.llm import LLM
    original = LLM.chat, Completions.create

    def retry(args):
        with pytest.raises(RuntimeError, match="model call"):
            LLM.chat(None, "planner", [])
        with pytest.raises(RuntimeError, match="model call"):
            Completions.create(None, messages=[], model="test")
        return 0

    monkeypatch.setattr(leads, "cmd_retry", retry)
    rec = TaskRecord.create("x", tor=False)
    rec.save()
    _, stage = pt._stage_retry_leads(rec, None)
    assert stage["model_calls"] == 2
    assert (LLM.chat, Completions.create) == original


def test_generic_loopback_prompt_keeps_the_first_mock_tool():
    import mock_server
    reply = mock_server._reply({"messages": [{"role": "user", "content": "Open http://localhost:1234/login"}],
                                "tools": [{"function": {"name": n}} for n in ("browser_open", "save_to_library")]})
    assert reply["tool_calls"][0]["function"]["name"] == "browser_open"


def test_final_cleanup_retries_removal_without_repeating_events(monkeypatch):
    vm = FakeVM()
    fx = tf.start_desktop_app(make_desktop=FakeDesktop, ssh=vm.ssh)
    d = fx.scout_kwargs["desktop_factory"]("test")
    d.start("about:blank")
    vm.press("Count", tf.DESKTOP_WORD)
    stop = d.inner.stop

    def transient():
        monkeypatch.setattr(d.inner, "stop", stop)
        raise OSError("transient")

    monkeypatch.setattr(d.inner, "stop", transient)
    with pytest.raises(OSError, match="transient"):
        d.stop()
    assert not d.stopped
    fx.stop()
    assert d.stopped and d.inner.stopped
    assert fx.saw()["presses"] == [{"button": "Count", "user": tf.DESKTOP_WORD}]


def test_k02_through_the_harness_with_a_fake_backend(monkeypatch):
    from test_v2_c6_c8 import Desk, FAST, Model as DesktopModel, act, el
    vm = FakeVM()
    desk = Desk(el(1, "entry", "User name", (100, 100, 300, 30)),
                el(2, "push button", "Count", (100, 160, 90, 30)))

    def record_press(backend):
        if backend.acted[-1][:2] == ("press", 2):
            vm.press("Count", backend.table[1].value)

    desk.then("act", record_press, after=1)
    fx = tf.start_desktop_app(make_desktop=FakeDesktop, ssh=vm.ssh)
    fx.scout_kwargs.update(computer_backend=lambda d: desk, computer_options=FAST)
    monkeypatch.setattr(tf, "start", lambda name: fx)
    model = DesktopModel([[call("desktop_open", url="https://example.org/")],
                          act('type #1 "ferret42"', 'press #2'), [call("desktop_close")],
                          [call("finish", report="[done] Count pressed once")]])
    outcome = pt.run_one(tasks()["k02-desktop-fixture-app"], model)
    assert outcome.passed and outcome.report and fx.desktops[0].inner.stopped, outcome
    assert fx.saw()["presses"] == [{"button": "Count", "user": tf.DESKTOP_WORD}]

def test_a_failed_final_desktop_removal_invalidates_a_pass(monkeypatch):
    fx = tf.start_desktop_app(make_desktop=FakeDesktop, ssh=FakeVM().ssh)
    def fail():
        raise OSError("still running")

    fx.desktops.append(SimpleNamespace(stop=fail))
    monkeypatch.setattr(tf, "start", lambda name: fx)

    def passed(task, llm, rigor, outcome, fixture):
        outcome.passed = True
        return outcome

    monkeypatch.setattr(pt, "_run_one", passed)
    outcome = pt.run_one(tasks()["k02-desktop-fixture-app"], None)
    assert not outcome.passed and "cleanup failed" in outcome.error
