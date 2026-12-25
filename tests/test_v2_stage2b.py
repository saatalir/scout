"""Version 2, Stage 2, group B (docs/V2.md §4): S4 approvals (action classes under each mode; a task's own mode
decides on every run) and S6 the hand-off contract. Offline: a local headless browser with routed pages, a scripted
model, local files."""

from __future__ import annotations

import json
from contextlib import contextmanager

import httpx
import pytest

import scout.cli
from scout.agent import Scout
from scout.approvals import ACTION_CLASSES, Action, ApprovalPolicy, FormFacts, classify
from scout.resilience import RetryPolicy
from scout.task import TaskRecord
from test_browser_tools import Fake, eid
from test_phase1 import call, handler
from test_v2_stage1 import paused_task, stub_scout  # noqa: F401 - stub_scout is a fixture


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))


# -- S4: the classes through the policy ------------------------------------------------------------------------

GET_SEARCH = FormFacts(method="get", search=True, input_types=("search", "submit"), names=("/search",),
                       fields=("q",), scripted=False, submitter=True, action_url="https://example.org/search")
POST_FORM = FormFacts(method="post", search=False, input_types=("submit",), names=("/account/delete",),
                      scripted=False)
ACTIONS = {
    "payment": Action("Place order", "https://shop.example/cart", names=("Place order",), form=POST_FORM),
    "identity": Action("Upload your passport", "https://bank.example/kyc", names=("Upload",), form=POST_FORM),
    "unchecked-command": Action("press enter on terminal", kind="unchecked-command"),        # V2 C3's gate
    "destructive-command": Action("type 'rm -rf src' on terminal", kind="destructive-command"),  # V2 C3's gate
    "risk-unclear": Action("press the unnamed control (the risk question could not be answered)", None,
                           kind="risk-unclear"),
    "sign-in": Action("Sign in to example.org", "https://example.org/login", kind="sign-in"),
    "sign-up": Action("Sign up on example.org", "https://example.org/join", names=("Create account",),
                      form=POST_FORM, kind="sign-up"),
    "no-change": Action("Search for hydrogen", "https://example.org/", names=("Search",), form=GET_SEARCH),
    "irreversible": Action("Delete the account", "https://example.org/account", names=("Delete account",),
                           form=POST_FORM),
}
# class -> mode -> (approved, the person asked)
EXPECTED = {
    "payment": {"auto": (True, True), "ask": (True, True), "deny": (False, False)},
    "identity": {"auto": (True, True), "ask": (True, True), "deny": (False, False)},
    "unchecked-command": {"auto": (True, True), "ask": (True, True), "deny": (False, False)},
    "destructive-command": {"auto": (True, True), "ask": (True, True), "deny": (False, False)},
    "risk-unclear": {"auto": (True, True), "ask": (True, True), "deny": (False, False)},       # V2 C7
    "sign-in": {"auto": (True, False), "ask": (True, False), "deny": (True, False)},
    "sign-up": {"auto": (True, False), "ask": (True, True), "deny": (False, False)},       # S5: like irreversible
    "no-change": {"auto": (True, False), "ask": (True, False), "deny": (True, False)},
    "irreversible": {"auto": (True, False), "ask": (True, True), "deny": (False, False)},
}


def test_the_table_has_every_class_in_order():
    assert [c.name for c in ACTION_CLASSES] == ["payment", "identity", "unchecked-command", "destructive-command",
                                                 "risk-unclear", "sign-in", "sign-up", "no-change", "irreversible"]
    assert all(set(c.rule) == {"auto", "ask", "deny"} for c in ACTION_CLASSES)


@pytest.mark.parametrize("cls", list(ACTIONS))
@pytest.mark.parametrize("mode", ["auto", "ask", "deny"])
def test_each_class_under_each_mode(cls, mode):
    asked = []
    d = ApprovalPolicy(mode).decide(ACTIONS[cls], None, lambda s: asked.append(s) or True)
    assert d.cls == cls == classify(ACTIONS[cls]).name
    assert (d.approved, bool(asked)) == EXPECTED[cls][mode]


@pytest.mark.parametrize("cls", ["payment", "identity", "irreversible"])
def test_with_no_person_there_an_action_that_needs_one_is_denied(cls):
    mode = "ask" if cls == "irreversible" else "auto"
    d = ApprovalPolicy(mode).decide(ACTIONS[cls], None, lambda s: False)       # no terminal: _yes says no
    assert not d.approved and d.gate == {"payment": "approval-payment", "identity": "approval-identity",
                                         "irreversible": "approval-person"}[cls]


@pytest.mark.parametrize("action", [
    Action("Search", names=("Search",), form=FormFacts(method="get", input_types=("text",), scripted=None)),
    Action("Search", names=("Search",), form=FormFacts(method=None, search=None, input_types=("text",),
                                                       scripted=False)),
    Action("Search", names=("Search",), form=FormFacts(method="get", input_types=None, scripted=False)),
    Action("Search", names=("Search",)),                                                  # no form known
    Action("Search", names=("Search",), form=FormFacts(method="get", input_types=("text",), scripted=True)),
    Action("Go", names=("Delete",), form=FormFacts(method="get", input_types=("text",), scripted=False)),
    Action("Go", names=("Go",), form=FormFacts(method="get", input_types=("text",), names=("Send message",),
                                               scripted=False)),
    Action("Go", names=("Go",), form=FormFacts(method="get", input_types=("text",), names=("/comments/post",),
                                               scripted=False)),
    Action("Log in", names=("Go",), form=FormFacts(method="get", input_types=("text", "password"), scripted=False)),
    Action("Go", names=("Go",), form=FormFacts(method="post", search=False, input_types=("text",), scripted=False)),
    Action("Go", names=("Submit",), form=FormFacts(method="get", input_types=("text",), scripted=False)),
])
def test_unknown_or_changing_facts_never_make_an_action_change_nothing(action):
    assert classify(action).name == "irreversible"
    assert not ApprovalPolicy("deny").decide(action, None).approved


def test_a_search_form_that_posts_is_irreversible():
    """F3: a search form must also be an explicit GET to change nothing (a POST search can change things)."""
    a = Action("Search the catalogue", "https://example.org/", names=("Search",),
               form=FormFacts(method="post", search=True, input_types=("search",), scripted=False, submitter=True,
                              action_url="https://example.org/search"))
    assert classify(a).name == "irreversible"


@pytest.mark.parametrize("text, cls", [
    ("Pay 25 EUR", "payment"), ("Buy now", "payment"), ("Proceed to checkout", "payment"),
    ("Order now", "payment"), ("Subscribe and pay", "payment"), ("Donate 5 EUR", "payment"),
    ("Update billing address", "payment"), ("Save card", "payment"),
    ("Verify your identity", "identity"), ("Take a selfie", "identity"), ("Upload driving licence", "identity"),
    ("Enter your social security number", "identity"), ("Add national insurance number", "identity"),
    ("Sort order: newest first", "irreversible"), ("Submit the form in order to continue", "irreversible"),
])
def test_payment_and_identity_words(text, cls):
    assert classify(Action(text)).name == cls


def test_card_number_fields_make_a_payment_and_a_page_address_does_not():
    card = FormFacts(method="post", input_types=("text",), fields=("cc-number",), scripted=False)
    assert classify(Action("Continue", names=("Continue",), form=card)).name == "payment"
    search = Action('Click "Search" on https://shop.example/checkout/pay', "https://example.org/checkout/pay",
                    names=("Search",), form=GET_SEARCH)
    assert classify(search).name == "no-change"


def test_the_default_mode_is_auto(monkeypatch):
    monkeypatch.setenv("SCOUT_APPROVALS", "")
    assert ApprovalPolicy.from_env().mode == "auto" and ApprovalPolicy().mode == "auto"


def test_the_payments_setting_is_retired_with_a_note(stub_scout, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("SCOUT_AUTO_APPROVE_PAYMENTS", "yes")
    rec = paused_task(approvals="auto")
    assert scout.cli.main(["resume", rec.id]) == 0
    assert "SCOUT_AUTO_APPROVE_PAYMENTS no longer has any effect" in capsys.readouterr().out
    assert scout.cli.main(["run", "--no-tor", "find papers"]) == 0
    assert "SCOUT_AUTO_APPROVE_PAYMENTS no longer has any effect" in capsys.readouterr().out
    assert ApprovalPolicy.from_env("auto").decide("Pay 25 EUR", None, lambda s: False).approved is False


# -- S4: the resume rule -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("stored, setting", [("auto", "deny"), ("deny", "auto"), ("ask", "auto"), ("auto", "ask")])
def test_a_resumed_task_uses_its_own_mode_whatever_the_setting(stub_scout, monkeypatch, stored, setting):  # noqa: F811
    monkeypatch.setenv("SCOUT_APPROVALS", setting)
    for extra in ([], ["--unattended"]):
        rec = paused_task(approvals=stored)
        assert scout.cli.main(["resume", rec.id, *extra]) == 0
        assert TaskRecord.load(rec.id).approvals == stored
    assert [m["approvals"].mode for m in stub_scout.made] == [stored, stored]


def test_a_new_task_takes_the_setting_and_a_flag_over_it(stub_scout, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SCOUT_APPROVALS", "")
    assert scout.cli.main(["run", "--no-tor", "find papers"]) == 0
    assert scout.cli.main(["run", "--no-tor", "--approvals", "deny", "find papers"]) == 0
    first, second = (TaskRecord.load(m["id"]) for m in stub_scout.made)
    assert (first.approvals, second.approvals) == ("auto", "deny")
    assert scout.cli.main(["resume", first.id, "--approvals", "ask"]) == 2      # Q1: fixed per task


def test_an_old_record_without_a_mode_takes_the_setting_when_it_runs(stub_scout, monkeypatch):  # noqa: F811
    rec = paused_task(approvals=None)
    monkeypatch.setenv("SCOUT_APPROVALS", "deny")
    assert scout.cli.main(["resume", rec.id]) == 0
    assert stub_scout.made[0]["approvals"].mode == "deny" and TaskRecord.load(rec.id).approvals == "deny"


# -- S4: through click_submit on a local page --------------------------------------------------------------------

SEARCH = """<!doctype html><html><head><title>Catalogue</title></head><body>
<form role="search" method="get" action="/results"><label for="q">Query</label><input id="q" name="q" type="search">
<button type="submit">Search</button></form></body></html>"""
ACCOUNT = """<!doctype html><html><head><title>Your account</title></head><body>
<form method="post" action="/account/delete"><button type="submit">Delete account</button></form></body></html>"""
CART = """<!doctype html><html><head><title>Cart</title></head><body>
<form method="post" action="/cart/done"><button type="submit">Place order</button></form></body></html>"""
DONE = "<html><head><title>{t}</title></head><body><main>{t}</main></body></html>"


async def routes(context):
    async def serve(route):
        req = route.request
        path = req.url.split("shop.test", 1)[1].split("?")[0]
        page = {("GET", "/search"): SEARCH, ("GET", "/account"): ACCOUNT, ("GET", "/cart"): CART,
                ("GET", "/results"): DONE.format(t="Results for " + req.url.split("q=")[-1]),
                ("POST", "/account/delete"): DONE.format(t="Account deleted"),
                ("POST", "/cart/done"): DONE.format(t="Order placed")}.get((req.method, path))
        if page is None:
            await route.fulfill(status=404, body="not found")
        else:
            await route.fulfill(status=200, content_type="text/html", body=page)
    await context.route("https://shop.test/**", serve)


def run_page(path: str, button: str, summary: str, mode: str, ask, *, typed: str | None = None) -> TaskRecord:
    script = [[call("browser_open", url=f"https://shop.test{path}")]]
    if typed:
        script.append(lambda m: [call("browser_type", element_id=eid(m, '"Query"'), text=typed)])
    script += [lambda m: [call("click_submit", element_id=eid(m, f'"{button}"'), action_summary=summary)],
               [call("finish", report="[done]")], [call("finish", report="[done]")]]

    @contextmanager
    def client(tor=False):
        with httpx.Client(transport=httpx.MockTransport(handler)) as c:
            yield c
    rec = TaskRecord.create("Use the shop.", tor=False)
    return Scout(rec, llm=Fake(script), client_factory=client, browser_profile="local-test", browser_setup=routes,
                 ask_approval=ask, approvals=ApprovalPolicy(mode), verify=False,
                 model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None)).run()


def submitted(rec: TaskRecord) -> str:
    return next(s for s in rec.steps if s.tool == "click_submit").summary


def never(summary):
    pytest.fail(f"the person was asked: {summary}")


@pytest.mark.parametrize("mode", ["ask", "deny"])
def test_a_get_search_form_submits_with_no_approval(mode):
    rec = run_page("/search", "Search", "Search the catalogue for hydrogen", mode, never, typed="hydrogen")
    assert "Results for hydrogen" in submitted(rec)
    [a] = rec.state["approvals"]
    assert a["approved"] and a["class"] == "no-change" and a["by"] == "not needed (no-change)"


@pytest.mark.parametrize("mode, approved, asked_person", [("auto", True, False), ("ask", True, True),
                                                          ("deny", False, False)])
def test_delete_account_follows_the_mode(mode, approved, asked_person):
    asked = []
    rec = run_page("/account", "Delete account", "Delete the account", mode, lambda s: asked.append(s) or True)
    assert ("Account deleted" in submitted(rec)) == approved and bool(asked) == asked_person
    [a] = rec.state["approvals"]
    assert a["class"] == "irreversible" and a["approved"] == approved
    if mode == "deny":
        assert rec.denial_hints[0]["gate"] == "approval-deny-mode"


def test_place_order_asks_the_person_even_in_auto_mode():
    asked = []
    rec = run_page("/cart", "Place order", "Confirm the cart", "auto", lambda s: asked.append(s) or False)
    assert asked == ["Confirm the cart"] and "Order placed" not in submitted(rec)
    [a] = rec.state["approvals"]
    assert a["class"] == "payment" and not a["approved"]
    assert rec.denial_hints[0]["gate"] == "approval-payment"
    step = next(s for s in rec.steps if s.tool == "request_approval")
    assert "payment" in step.summary
    json.dumps(rec.state)                                                  # the record stays plain data


# -- S6: the hand-off contract -----------------------------------------------------------------------------------

from pathlib import Path                                         # noqa: E402

from scout import campaign, handoffs, liveness                   # noqa: E402
from scout.library import items_for_task, library_dir, read_front_matter   # noqa: E402
from test_phase1 import FakeLLM, make_pdf, mock_client           # noqa: E402
from test_v2_stage1b import lines_pdf                            # noqa: E402

TITLE = "Seasonal Hydrogen Storage"
HANDOFF = dict(reason="The PDF is behind a paywall: buy it and drop it here.", price="25 EUR",
               steps=["Click 'Buy PDF'", "Pay with the saved card", "Download the PDF"],
               expected_file={"kind": "pdf", "title": TITLE, "identifier": "10.1234/shs.2024", "edition": ""})


def handed_over(**args) -> TaskRecord:
    """A task that handed over with the given hand_to_human arguments (the browser was at a shop page)."""
    rec = TaskRecord.create("Get the paper on seasonal hydrogen storage.", tor=False)
    rec.state["browser_url"] = "https://shop.example.org/paper/42"
    rec.save()
    return Scout(rec, llm=FakeLLM([[call("hand_to_human", **args)]]), client_factory=mock_client).run()


def test_a_hand_off_is_structured_and_kept_in_the_record():
    rec = handed_over(**HANDOFF)
    [h] = rec.handoffs
    assert h["id"] == f"{rec.id}-h1" and h["status"] == "open" and h["closed"] is None
    assert h["url"] == "https://shop.example.org/paper/42"             # filled from the browser
    assert h["steps"] == HANDOFF["steps"] and h["price"] == "25 EUR"
    assert h["expected_file"] == {"kind": "pdf", "title": TITLE, "identifier": "10.1234/shs.2024"}
    drop = library_dir() / "human-drop" / h["id"]
    assert drop.is_dir() and h["drop"] == str(drop)
    for text in ("25 EUR", "Pay with the saved card", "https://shop.example.org/paper/42", str(drop), TITLE):
        assert text in rec.report
    assert rec.status == "needs_human" and rec.pause_reason == "handoff"
    assert TaskRecord.load(rec.id).handoffs == rec.handoffs


def test_a_hand_off_without_a_file_has_no_drop_folder_and_an_explicit_url_wins():
    rec = handed_over(reason="Solve the CAPTCHA", url="https://other.example.org/check")
    [h] = rec.handoffs
    assert "drop" not in h and h["url"] == "https://other.example.org/check" and "expected_file" not in h
    assert not (library_dir() / "human-drop" / h["id"]).exists()


def test_malformed_fields_are_left_out_not_fatal():
    rec = handed_over(reason="Sign in", url="javascript:alert(1)", steps=7, price=None, expected_file=False)
    [h] = rec.handoffs
    assert h["url"] == "https://shop.example.org/paper/42" and "steps" not in h and "price" not in h
    assert not handoffs.expects_file(h)


def test_a_dropped_correct_pdf_is_filed_closes_the_hand_off_and_the_task_resumes(capsys):
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    (Path(h["drop"]) / "My Download (1).pdf").write_bytes(make_pdf(TITLE))
    assert scout.cli.main(["handoffs"]) == 0
    out = capsys.readouterr().out
    assert "passed verification" in out and "No open hand-offs." in out
    after = TaskRecord.load(rec.id)
    [h] = after.handoffs
    assert h["status"] == "closed" and h["closed_by"] == "file" and h["closed"]
    assert after.status == "paused" and after.pause_reason is None and "handed_over" not in after.state
    [md] = after.files
    assert h["saved"] == [md]
    meta = read_front_matter(Path(md))
    assert meta["title"] == TITLE and meta["doi"] == "10.1234/shs.2024" and meta["handoff"] == h["id"]
    assert (Path(md).parent / meta["file"]).read_bytes() == make_pdf(TITLE)
    assert [e["path"] for e in items_for_task(rec.id)] == [str(Path(md).relative_to(library_dir()))]
    assert not any(Path(h["drop"]).iterdir())                          # it left the drop folder
    assert campaign.blocked_reason(after) is None                       # an unattended run no longer skips it
    # the next run is told once which file arrived, before its first turn
    llm = FakeLLM([[call("finish", report="[done] the paper is filed")]])
    done = Scout(after, llm=llm, client_factory=mock_client, verify=False).run()
    first = [m["content"] for m in llm.seen[0] if m["role"] == "user"]
    assert any("passed verification" in m and "Do not fetch it again" in m for m in first)
    assert "handoff_news" not in done.state and done.status == "done"
    assert "Hand-off " in done.report and "Closed" in done.report        # the report shows the hand-off


@pytest.mark.parametrize("name, body, why", [
    ("paper.pdf", b"<!doctype html><html><head><title>Sign in</title></head><body>" + b"x" * 400 + b"</body></html>",
     "HTML"),
    ("paper.pdf", make_pdf("Something else entirely about tides"), "expected title not found"),
])
def test_a_wrong_file_is_refused_moved_aside_and_the_hand_off_stays_open(capsys, name, body, why):
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    (Path(h["drop"]) / name).write_bytes(body)
    assert scout.cli.main(["handoffs", rec.id]) == 0
    out = capsys.readouterr().out
    assert "refused" in out and "1 open hand-off(s)." in out
    after = TaskRecord.load(rec.id)
    [h] = after.handoffs
    assert h["status"] == "open" and after.status == "needs_human" and not after.files
    [r] = h["refused"]
    assert why in r["reason"] and r["file"] == name
    refused = Path(h["drop"]) / "refused"
    assert (refused / name).read_bytes() == body                       # moved, never deleted
    assert why in (refused / f"{name}.reason.txt").read_text()
    assert [p.name for p in Path(h["drop"]).iterdir()] == ["refused"]


def test_the_edition_is_checked_against_the_files_own_text(tmp_path):
    rec = handed_over(reason="Buy the book", expected_file={"kind": "pdf", "edition": "second"})
    h = rec.handoffs[0]
    lines_pdf(Path(h["drop"]) / "book.pdf", "Hydrogen Engineering", "Third Edition")
    [ev] = handoffs.check(rec)
    assert not ev["ok"] and "3rd edition, not the 2nd" in ev["reason"]
    lines_pdf(Path(h["drop"]) / "book.pdf", "Hydrogen Engineering", "Second Edition")
    [ev] = handoffs.check(rec)
    assert ev["ok"] and rec.handoffs[0]["closed_by"] == "file"


def test_a_file_named_with_the_hand_off_id_in_the_drop_root_counts():
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    root = library_dir() / "human-drop"
    (root / f"{h['id']}0-other.pdf").write_bytes(make_pdf(TITLE))          # -h10, not -h1: not this hand-off
    (root / f"{h['id']} paper.pdf").write_bytes(make_pdf(TITLE))
    [ev] = handoffs.check(rec)
    assert ev["ok"] and ev["file"] == f"{h['id']} paper.pdf"
    assert (root / f"{h['id']}0-other.pdf").exists() and not (root / f"{h['id']} paper.pdf").exists()


def test_an_unsafe_file_name_never_reaches_a_path(tmp_path):
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    bad = Path(h["drop"]) / "escape%2F..%2F..; rm -rf *.pdf"
    bad.write_bytes(b"<html>" + b"x" * 400 + b"</html>")
    [ev] = handoffs.check(rec)
    moved = Path(ev["moved_to"])
    assert moved.parent == Path(h["drop"]) / "refused" and "/" not in moved.name and " " not in moved.name


def test_two_open_hand_offs_keep_the_task_waiting_until_both_are_closed():
    rec = handed_over(**HANDOFF)
    other = {**HANDOFF, "expected_file": {"kind": "pdf", "title": "Underground Salt Caverns"}}
    handoffs.make(rec, other)
    rec.save()
    first, second = rec.handoffs
    (Path(first["drop"]) / "a.pdf").write_bytes(make_pdf(TITLE))
    handoffs.check(rec)
    assert first["status"] == "closed" and second["status"] == "open" and rec.status == "needs_human"
    (Path(second["drop"]) / "b.pdf").write_bytes(make_pdf("Underground Salt Caverns"))
    handoffs.check(rec)
    assert second["status"] == "closed" and rec.status == "paused"
    assert len(rec.files) == 2 and TaskRecord.load(rec.id).status == "paused"


def test_a_hand_off_without_a_file_closes_by_a_persons_resume_and_one_with_a_file_stays_open():
    rec = handed_over(reason="Solve the CAPTCHA on the shop page")
    handoffs.make(rec, HANDOFF)                    # an earlier file hand-off still open (made here directly)
    rec.save()
    captcha, paper = rec.handoffs
    llm = FakeLLM([[call("finish", report="[partial] waiting for the PDF")]])
    out = Scout(TaskRecord.load(rec.id), llm=llm, client_factory=mock_client, verify=False).run()
    captcha, paper = out.handoffs
    assert captcha["status"] == "closed" and captcha["closed_by"] == "resume"
    assert paper["status"] == "open"
    told = " ".join(m["content"] for m in llm.seen[0] if m["role"] == "user")
    assert "has not arrived" in told and paper["id"] in told


def test_scout_handoffs_leaves_a_live_task_alone(monkeypatch, capsys):
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    (Path(h["drop"]) / "paper.pdf").write_bytes(make_pdf(TITLE))
    monkeypatch.setattr(liveness, "classify", lambda r: (liveness.LIVE, "pid 4242 on this host"))
    before = (rec.dir / "task.json").read_bytes()
    assert scout.cli.main(["handoffs"]) == 0
    out = capsys.readouterr().out
    assert "is live" in out and "left alone" in out and "1 open hand-off(s)." in out
    assert (rec.dir / "task.json").read_bytes() == before and (Path(h["drop"]) / "paper.pdf").exists()


def test_scout_handoffs_lists_the_open_ones(capsys):
    rec = handed_over(**HANDOFF)
    handed_over(reason="Solve the CAPTCHA")
    assert scout.cli.main(["handoffs"]) == 0
    out = capsys.readouterr().out
    for text in (rec.handoffs[0]["id"], "25 EUR", "Click 'Buy PDF' -> Pay with the saved card",
                 "https://shop.example.org/paper/42", rec.handoffs[0]["drop"], f'PDF "{TITLE}"',
                 "Solve the CAPTCHA", "2 open hand-off(s)."):
        assert text in out
    assert scout.cli.main(["list"]) == 0 and "[1 open hand-off]" in capsys.readouterr().out
    assert scout.cli.main(["show", rec.id]) == 0 and "Hand-offs (1):" in capsys.readouterr().out


def test_resume_checks_the_tasks_own_drop_folder_first(stub_scout, capsys):  # noqa: F811
    rec = handed_over(**HANDOFF)
    (Path(rec.handoffs[0]["drop"]) / "paper.pdf").write_bytes(make_pdf(TITLE))
    assert scout.cli.main(["resume", rec.id, "--unattended"]) == 0      # no longer waits for a person: it runs
    assert "passed verification" in capsys.readouterr().out and stub_scout.made


def test_old_records_without_hand_offs_load(tmp_path):
    rec = TaskRecord.create("q", tor=False)
    raw = json.loads((rec.dir / "task.json").read_text())
    del raw["handoffs"]
    (rec.dir / "task.json").write_text(json.dumps(raw))
    old = TaskRecord.load(rec.id)
    assert old.handoffs == [] and handoffs.check(old) == [] and handoffs.report_section(old) == ""


def test_the_tables_are_one_entry_per_case():
    assert [f.name for f in handoffs.FIELDS] == ["url", "steps", "price", "expected_file"]
    assert set(handoffs.CLOSINGS) == {"file", "resume"}
    props = handoffs.tool_properties()
    assert list(props) == ["reason", "url", "steps", "price", "expected_file"]
    with pytest.raises(ValueError):
        handoffs.close({"id": "x", "expected_file": {}}, "resume")       # a file hand-off closes only by a file
    with pytest.raises(ValueError):
        handoffs.close({"id": "x"}, "magic")


def test_file_closure_retries_desktop_cleanup_without_reopening_the_hand_off(monkeypatch):
    from scout.desktop import Desktop, desktop_name
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    kept = {"kept_for": h["id"], "name": desktop_name(rec.id), "tunnel_pid": 222, "tunnel_started": "start"}
    rec.state["desktop"] = kept
    rec.save()
    (Path(h["drop"]) / "work.pdf").write_bytes(make_pdf(TITLE))
    calls = []

    def release(task_id, identity, *, before_stop):
        calls.append((task_id, identity))
        if len(calls) == 1:
            raise OSError("VM unavailable")

    monkeypatch.setattr(Desktop, "release_kept", release)
    [event], why = handoffs.check_task(rec)
    assert event["ok"] and why and rec.status == "paused" and rec.state["desktop"] == kept
    assert not handoffs.open_ones(rec)
    assert handoffs.check_task(rec) == ([], None)
    assert calls == [(rec.id, kept)] * 2 and "desktop" not in TaskRecord.load(rec.id).state


def test_release_only_the_named_parked_desktop(monkeypatch):
    from scout.desktop import Desktop, desktop_name
    rec = handed_over(reason="Sign in")
    h = rec.handoffs[0]
    rec.state["desktop"] = {"kept_for": h["id"], "name": desktop_name(rec.id)}
    rec.save()
    calls = []
    monkeypatch.setattr(Desktop, "release_kept", lambda task, info: calls.append(task))
    assert scout.cli.main(["handoffs", "--release-desktop", rec.id]) == 2 and not calls
    assert scout.cli.main(["handoffs", "--release-desktop", h["id"]]) == 0 and calls == [rec.id]
    fresh = TaskRecord.load(rec.id)
    assert "desktop" not in fresh.state and handoffs.open_ones(fresh)
