"""Version 2, Stage 2, group B: the review fixes F1-F14 for S4 (approvals) and S6 (hand-offs). Offline: a local
headless browser with routed pages, a fake vision model, a scripted planner, local files."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import threading
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from timing import TEST_BROWSER_TIMEOUT, quiet

import scout.cli
from scout import campaign, handoffs, liveness, vision
from scout.agent import Scout
from scout.approvals import Action, ApprovalPolicy, FormFacts, classify, needs_person, normalise
from scout.browser.agent_tools import BrowserRunner
from scout.library import Item, library_dir, read_front_matter, save_item
from scout.resilience import RetryPolicy
from scout.task import TaskRecord, task_lock
from scout.tools import web
from test_browser_tools import Fake, eid
from test_phase1 import FakeLLM, call, handler, make_pdf, mock_client
from test_v2_stage1 import paused_task, stub_scout  # noqa: F401 - stub_scout is a fixture
from test_v2_stage1b import lines_pdf
from test_v2_stage2b import HANDOFF, TITLE, handed_over, run_page
from test_vision import Eyes, centre


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("SCOUT_PLAYBOOKS_DIR", str(tmp_path / "playbooks"))
    monkeypatch.setenv("SCOUT_AUTO_APPROVE_DOMAINS", "")


# -- pages ---------------------------------------------------------------------------------------------------------

def page(title: str, body: str) -> str:
    return f"<!doctype html><html><head><title>{title}</title></head><body>{body}</body></html>"


PAGES = {
    # the reviewer's live case: a POST form whose only payment sign is the card field's autocomplete
    "/card": page("Payment", '<form method="post" action="/pay"><label for="cc">Card</label>'
                             '<input id="cc" name="cc" autocomplete="cc-number">'
                             '<button id="go" type="submit">Continue</button></form>'),
    "/plain": page("Basket", '<button type="button" id="pay" style="width:200px;height:40px" '
                             'onclick="document.title=\'Paid\'">Complete payment</button>'),
    "/ident": page("Account", '<button type="button" id="idv" style="width:200px;height:40px" '
                              'onclick="document.title=\'Checked\'">Verify your identity</button>'),
    "/spa": page("App", '<form id="f" action="/s"><input name="q" type="search"><button id="b">Search</button></form>'
                        "<script>document.getElementById('f').addEventListener('submit', e => "
                        "{ e.preventDefault(); document.title = 'Sent'; });</script>"),
    "/formmethod": page("Find", '<form method="get" action="/s" role="search"><input name="q" type="search">'
                                '<button id="b" formmethod="post">Search</button></form>'),
    "/cross-get": page("Find", '<form method="get" action="https://elsewhere.test/s"><input name="q">'
                               '<button id="b">Search</button></form>'),
    "/cross-post": page("Find", '<form method="post" action="https://elsewhere.test/s"><input name="q">'
                                '<button id="b">Go</button></form>'),
    "/type-button": page("Find", '<form method="get" action="/s"><input name="q">'
                                 '<button id="b" type="button">Search</button></form>'),
    "/js-action": page("Find", '<form method="get" action="javascript:void(0)"><input name="q">'
                               '<button id="b">Search</button></form>'),
    "/clobber": page("Find", '<form method="post" action="/s"><input name="method" value="get">'
                             '<input name="action" value="/x"><input name="elements"><input name="getAttribute">'
                             '<input name="id"><button id="b">Search</button></form>'),
    "/order-form": page("Order", '<form method="post" action="/order"><label><input type="checkbox" name="topping"> '
                                 'Mushrooms</label><label><input type="checkbox" name="auth"> I authorise the payment'
                                 '</label><button>Place order</button></form>'),
    "/good": page("Find", '<form method="get" action="/s"><input name="q" type="search">'
                          '<button id="b">Search</button></form>'),
}


async def routes(context):
    async def serve(route):
        path = "/" + route.request.url.split("/", 3)[3].split("?")[0]
        body = PAGES.get(path, page("Done", "<main>Done</main>"))
        await route.fulfill(status=200, content_type="text/html", body=body)
    await context.route("https://r.test/**", serve)
    await context.route("https://elsewhere.test/**", serve)


@pytest.fixture
def runner():
    r = BrowserRunner("local-test", setup=routes)
    yield r
    r.close()


def open_page(runner, path: str):
    runner.call("browser_open", {"url": f"https://r.test{path}"}, approve=lambda a: pytest.fail("no gate on open"))


def element(runner, name: str):
    return next(e for e in runner.view.elements if e.name == name)


def gate(mode: str, asked: list, answer: bool = False):
    """The approve callback as the agent wires it: the policy of `mode` decides; the person says `answer`."""
    policy = ApprovalPolicy.from_env(mode)
    return lambda action: policy.decide(action, None, lambda s: asked.append(s) or answer).approved


def eyes_on(runner, css: str, label: str) -> Eyes:
    spot = centre(runner, css)
    return Eyes(where=lambda p: {**spot, "label": label})


def vtools(runner, eyes, approve):
    return vision.VisionTools(llm=eyes, screen=runner.screen, approve=approve, actions=[], coords="pixels")


def title(runner) -> str:
    return runner.screen().state()["title"]


# -- F1: payment and identity reach the person in vision and on plain buttons ------------------------------------

def test_vision_click_on_a_card_form_asks_the_person_in_auto_mode(runner):
    open_page(runner, "/card")
    asked = []
    vt = vtools(runner, eyes_on(runner, "#go", "Continue"), gate("auto", asked))
    out = vt.call("vision_click", {"target": "the Continue button"})
    assert out["decision"] == "denied" and len(asked) == 1 and title(runner) == "Payment"


def test_enter_in_a_card_form_asks_the_person_in_auto_mode(runner):
    open_page(runner, "/card")
    asked = []
    vt = vtools(runner, eyes_on(runner, "#cc", "Card"), gate("auto", asked))
    runner.run(runner.page.focus("#cc"))
    out = vt.call("vision_key", {"key": "enter"})
    assert out["decision"] == "denied" and asked and title(runner) == "Payment"


@pytest.mark.parametrize("path, css, name, after", [("/plain", "#pay", "Complete payment", "Paid"),
                                                    ("/ident", "#idv", "Verify your identity", "Checked")])
def test_a_plain_button_that_pays_or_checks_identity_asks_the_person(runner, path, css, name, after):
    open_page(runner, path)
    asked = []
    out = runner.call("browser_click", {"element_id": element(runner, name).id}, approve=gate("auto", asked))
    assert out["decision"] == "denied" and len(asked) == 1 and title(runner) != after
    vt = vtools(runner, eyes_on(runner, css, name), gate("auto", asked))
    out = vt.call("vision_click", {"target": f"the {name} button"})
    assert out["decision"] == "denied" and len(asked) == 2 and title(runner) != after
    runner.run(runner.page.focus(css))                                  # Space presses a focused button
    out = vt.call("vision_key", {"key": "space"})
    assert out["decision"] == "denied" and len(asked) == 3 and title(runner) != after
    # the person says yes: it is clicked
    out = runner.call("browser_click", {"element_id": element(runner, name).id}, approve=gate("auto", [], True))
    assert out["decision"] == "approved" and title(runner) == after


def test_a_plain_payment_button_is_denied_in_deny_mode_without_asking(runner):
    open_page(runner, "/plain")
    asked = []
    out = runner.call("browser_click", {"element_id": element(runner, "Complete payment").id},
                      approve=gate("deny", asked))
    assert out["decision"] == "denied" and not asked and title(runner) == "Basket"


def test_an_ordinary_link_click_is_not_gated(runner):
    PAGES["/links"] = page("Links", '<a href="/about">About us</a>')
    try:
        open_page(runner, "/links")
        out = runner.call("browser_click", {"element_id": element(runner, "About us").id},
                          approve=lambda a: pytest.fail("gated"))
        assert "decision" not in out and out["title"] == "Done"
    finally:
        del PAGES["/links"]


# -- F2: one normaliser, word tables per language ----------------------------------------------------------------

PAYMENT_EXAMPLES = ["card_number", "credit_card", "cardNumber", "billing_address", "cc-name", "Continue with PayPal",
                    "Confirm €49.00", "Confirm order to ship", "Jetzt bezahlen", "Πληρωμή 25 EUR",
                    "Zahlungspflichtig bestellen", "Payer maintenant", "Finalizar compra", "Acquista ora", "Afrekenen"]
IDENTITY_EXAMPLES = ["passport_number", "national_id", "Upload government ID", "Personalausweis hochladen",
                     "Ανέβασμα διαβατηρίου", "Pièce d'identité", "Carta d'identità", "Documento de identidad"]


@pytest.mark.parametrize("text", PAYMENT_EXAMPLES)
def test_payment_wordings_and_languages(text):
    assert classify(Action("Continue", names=(text,))).name == "payment"


@pytest.mark.parametrize("text", [t for t in PAYMENT_EXAMPLES if "€" not in t])
def test_payment_words_in_a_forms_fields(text):
    form = FormFacts(method="post", input_types=("text",), fields=(text,), scripted=False)
    assert classify(Action("Continue", names=("Continue",), form=form)).name == "payment"


@pytest.mark.parametrize("text", IDENTITY_EXAMPLES)
def test_identity_wordings_and_languages(text):
    assert classify(Action("Continue", names=(text,))).name == "identity"
    form = FormFacts(method="post", input_types=("file",), fields=(text,), scripted=False)
    assert classify(Action("Continue", names=("Continue",), form=form)).name == "identity"


@pytest.mark.parametrize("text", ["Sort order: newest first", "Submit the form in order to continue",
                                  "Order by date", "Search",
                                  # a sort control (the live OpenAlex run of 2026-12-24)
                                  "Order: Best matches. Change the order", "Order: Most cited", "Reverse order",
                                  "Descending order"])
def test_other_uses_of_order_are_not_payments(text):
    assert classify(Action(text, names=(text,))).name == "irreversible"


@pytest.mark.parametrize("text", ["Place order", "Order now", "Complete your order", "Order",
                                  "Place order by phone", "Place the order most popular"])
def test_an_order_that_is_bought_still_is_a_payment(text):
    assert classify(Action(text, names=(text,))).name == "payment"


def test_an_amount_in_a_search_forms_fields_is_not_a_payment():
    form = FormFacts(method="get", input_types=("text",), fields=("Price up to €100",), scripted=False,
                     submitter=True, action_url="https://shop.test/s")
    assert classify(Action("Search", "https://shop.test/", names=("Search",), form=form)).name == "no-change"


def get_form(names: tuple[str, ...], action_url: str, button: str = "Go") -> Action:
    return Action("Go", "https://bank.test/konto", names=(button,),
                  form=FormFacts(method="get", input_types=("text", "submit"), names=names, scripted=False,
                                 submitter=True, action_url=action_url))


@pytest.mark.parametrize("action", [
    get_form(("/api/delete_account",), "https://bank.test/api/delete_account"),
    get_form(("/api/deleteAccount",), "https://bank.test/api/deleteAccount"),
    get_form(("/konto/loeschen",), "https://bank.test/konto/loeschen", button="Konto löschen"),
    get_form(("/konto/loeschen",), "https://bank.test/konto/loeschen", button="Weiter"),
    get_form(("/compte",), "https://bank.test/compte", button="Supprimer"),
    get_form(("/λογαριασμος",), "https://bank.test/x", button="Διαγραφή"),
])
def test_change_words_are_read_normalised_and_in_other_languages(action):
    assert classify(action).name == "irreversible"


def test_a_plain_search_box_still_changes_nothing():
    a = get_form(("/search",), "https://bank.test/search", button="Search")
    assert classify(a).name == "no-change" and not needs_person(a)


def test_the_normaliser():
    assert normalise("cardNumber_holder-name/x.y") == "card number holder name x y"
    assert normalise("Ανέβασμα ΔΙΑΒΑΤΗΡΊΟΥ") == "ανεβασμα διαβατηριου"
    assert normalise("Konto löschen") == "konto loschen"


# -- F3: no-change only on positive, explicit facts --------------------------------------------------------------

def facts(runner, path: str) -> Action:
    open_page(runner, path)
    el = element(runner, "Search") if path != "/cross-post" else element(runner, "Go")
    return runner._action(el.id, el, "Submit the search")


@pytest.mark.parametrize("path, fact", [
    ("/spa", "method"),               # no method attribute (and a JS submit listener): the DOM's "get" is no fact
    ("/formmethod", "method"),        # the button's formmethod=post wins over the form's get
    ("/cross-get", "host"),           # a GET to another site
    ("/type-button", "submitter"),    # <button type=button> submits nothing itself
    ("/js-action", "scripted"),       # javascript: action
])
def test_facts_that_do_not_prove_a_lookup(runner, path, fact):
    a = facts(runner, path)
    assert classify(a).name == "irreversible"
    f = a.form
    assert {"method": f.method != "get", "host": f.action_url.startswith("https://elsewhere.test/"),
            "submitter": f.submitter is False, "scripted": f.scripted is True}[fact]


def test_controls_named_like_form_properties_do_not_change_the_facts(runner):
    open_page(runner, "/clobber")                    # the page model reads it too (page.py)
    assert runner.view.forms[0]["method"] == "post"
    # more controls named like the form's own methods, added after the page was read
    runner.run(runner.page.evaluate(
        "() => { for (const n of ['hasAttribute', 'querySelectorAll', 'closest']) {"
        " const i = document.createElement('input'); i.name = n; document.forms[0].prepend(i); } }"))
    el = element(runner, "Search")
    f = runner._action(el.id, el, "Submit the search").form
    assert f.method == "post" and f.submitter is True and f.action_url == "https://r.test/s"
    assert f.input_types == ("text",) * 8 + ("button-submit",) and f.scripted is False


def test_a_real_get_form_on_the_page_changes_nothing(runner):
    a = facts(runner, "/good")
    assert a.form.method == "get" and a.form.submitter is True and a.form.action_url == "https://r.test/s"
    assert classify(a).name == "no-change"


def test_a_cross_site_post_is_denied_in_auto_mode_under_the_domain_limit(runner, monkeypatch):
    monkeypatch.setenv("SCOUT_AUTO_APPROVE_DOMAINS", "r.test")
    a = facts(runner, "/cross-post")
    d = ApprovalPolicy.from_env("auto").decide(a, None)
    assert not d.approved and d.gate == "approval-domain" and "elsewhere.test" in d.how
    same = Action("Go", "https://r.test/x", form=FormFacts(method="post", action_url="https://r.test/y"))
    assert ApprovalPolicy.from_env("auto").decide(same, None).approved


def test_unknown_input_types_stay_unknown():
    from scout.browser.agent_tools import form_facts
    assert form_facts({"method": "get"}).input_types is None
    assert form_facts({"method": "get", "input_types": []}).input_types == ()
    assert form_facts(None) is None


def test_facts_that_cannot_be_read_never_make_no_change(monkeypatch):
    async def gone(self, eid):
        return {}                                                     # the element is gone, the page errs
    monkeypatch.setattr(BrowserRunner, "_form_facts", gone)
    rec = run_page("/search", "Search", "Search the catalogue for hydrogen", "deny",
                   lambda s: pytest.fail("asked"), typed="hydrogen")
    [a] = rec.state["approvals"]
    assert a["class"] == "irreversible" and not a["approved"]


# -- F9: request_approval is told the page ----------------------------------------------------------------------

def test_request_approval_passes_the_browsers_page(monkeypatch):
    monkeypatch.setenv("SCOUT_AUTO_APPROVE_DOMAINS", "r.test")

    @contextmanager
    def client(tor=False):
        with httpx.Client(transport=httpx.MockTransport(handler)) as c:
            yield c
    script = [[call("browser_open", url="https://r.test/good")],
              [call("request_approval", action_summary="Send the enquiry form")],
              [call("finish", report="[done]")], [call("finish", report="[done]")]]
    rec = Scout(TaskRecord.create("Use the site.", tor=False), llm=Fake(script), client_factory=client,
                browser_profile="local-test", browser_setup=routes, ask_approval=lambda s: pytest.fail("asked"),
                approvals=ApprovalPolicy.from_env("auto"), verify=False,
                model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None)).run()
    [a] = rec.state["approvals"]
    assert a["url"] == "https://r.test/good" and a["approved"] and a["by"] == "auto"


# -- F4: the hand-off check is locked per task -------------------------------------------------------------------

def test_two_checks_of_one_dropped_file_leave_it_filed_and_the_task_paused(monkeypatch):
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    dropped = Path(h["drop"]) / "paper.pdf"
    dropped.write_bytes(make_pdf(TITLE))
    first, second = TaskRecord.load(rec.id), TaskRecord.load(rec.id)      # two checkers, both read it open
    monkeypatch.setattr(handoffs, "candidates", lambda h: [dropped])      # both saw the file listed
    [ev] = handoffs.check_task(first)[0]
    assert ev["ok"]
    assert handoffs.check_task(second) == ([], None)                       # read again inside the lock: closed
    assert second.handoffs[0]["status"] == "closed"                        # the caller's object is refreshed
    # a check working from an old record that finds the file gone changes nothing and saves nothing
    old = TaskRecord.load(rec.id)
    old.handoffs[0]["status"], old.status = "open", "needs_human"
    [ev] = handoffs.check(old)
    assert ev.get("unread")
    on_disk = TaskRecord.load(rec.id)
    assert on_disk.handoffs[0]["status"] == "closed" and on_disk.status == "paused" and len(on_disk.files) == 1


def test_a_task_that_becomes_live_before_the_lock_is_left_alone(monkeypatch):
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    (Path(h["drop"]) / "paper.pdf").write_bytes(make_pdf(TITLE))
    answers = iter([(liveness.FINISHED, "no run"), (liveness.LIVE, "pid 4242 on this host")])
    monkeypatch.setattr(liveness, "classify", lambda r: next(answers))
    before = (rec.dir / "task.json").read_bytes()
    events, why = handoffs.check_task(rec)
    assert events == [] and "live" in why
    assert (rec.dir / "task.json").read_bytes() == before and (Path(h["drop"]) / "paper.pdf").exists()


def test_the_task_lock_excludes_a_second_holder(tmp_path):
    folder = tmp_path / "t"
    got = threading.Event()

    def other():
        with task_lock(folder):
            got.set()
    with task_lock(folder):
        t = threading.Thread(target=other)
        t.start()
        quiet(0.3)
        assert not got.is_set()
    t.join(TEST_BROWSER_TIMEOUT)
    assert got.is_set()


def test_saves_from_two_writers_never_collide():
    rec = TaskRecord.create("q", tor=False)
    a, b = TaskRecord.load(rec.id), TaskRecord.load(rec.id)
    errors = []

    def save(r):
        try:
            for _ in range(150):
                r.save()
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=save, args=(r,)) for r in (a, b)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors and not list(rec.dir.glob("*.tmp")) and TaskRecord.load(rec.id).id == rec.id


def test_resume_checks_the_drop_folder_only_once_it_owns_the_campaign_session(stub_scout, monkeypatch,  # noqa: F811
                                                                            capsys):
    monkeypatch.setattr(campaign, "preflight", lambda rec, **kw: None)  # the model and the browser host answer
    rec = handed_over(**HANDOFF)
    campaign.configure(rec.state, minutes=60)
    rec.save()
    dropped = Path(rec.handoffs[0]["drop"]) / "paper.pdf"
    dropped.write_bytes(make_pdf(TITLE))
    # another session holds the task: a live process of this user's that is not this one (never the parent: a test
    # run whose parent has exited has pid 1 as its parent, which os.kill(1, 0) cannot signal: a "stale" lock)
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    try:
        (rec.dir / ".session.lock").write_text(str(other.pid))
        assert scout.cli.main(["resume", rec.id, "--unattended"]) == 0
        assert "another session" in capsys.readouterr().out and not stub_scout.made
        assert dropped.exists() and TaskRecord.load(rec.id).handoffs[0]["status"] == "open"
    finally:
        other.kill()
        other.wait()
    (rec.dir / ".session.lock").unlink()
    assert scout.cli.main(["resume", rec.id, "--unattended"]) == 0
    assert "passed verification" in capsys.readouterr().out and stub_scout.made
    assert not (rec.dir / ".session.lock").exists()                       # released after the run


# -- F5, F6: container kinds and long names keep their extension -------------------------------------------------

def epub_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip")
        z.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0"/>')
        z.writestr("OEBPS/chapter1.xhtml", "<html><body>" + "Hydrogen storage. " * 40 + "</body></html>")
    return buf.getvalue()


def test_an_epub_verifies_as_a_zip_and_keeps_its_name(tmp_path):
    dl = web.verify_bytes(epub_bytes(), "drop:x/book.epub", "", "book.epub", tmp_path, expected_kind="epub",
                          names=["book.epub"])
    assert dl.verified and dl.kind == "zip" and Path(dl.path).name == "book.epub"
    assert web.safe_name("book.epub", "zip") == "book.epub" and web.safe_name("book", "zip") == "book.zip"
    rec = handed_over(reason="Buy the e-book", expected_file={"kind": "epub", "title": "Hydrogen Book"})
    h = rec.handoffs[0]
    (Path(h["drop"]) / "book.epub").write_bytes(make_pdf("Hydrogen Book"))         # a PDF under .epub: refused
    [ev] = handoffs.check(rec)
    assert not ev["ok"] and "PDF" in ev["reason"]
    (Path(h["drop"]) / "book.epub").write_bytes(epub_bytes())
    [ev] = handoffs.check(rec)
    assert ev["ok"]
    meta = read_front_matter(Path(ev["item"]))
    assert meta["file"] == "book.epub"


def test_a_long_name_keeps_its_extension_and_the_edition_is_read():
    name = "a" * 121 + ".pdf"
    safe = web.safe_name(name, "pdf")
    assert len(safe) == 120 and safe.endswith(".pdf")
    rec = handed_over(reason="Buy the book", expected_file={"kind": "pdf", "edition": "second"})
    h = rec.handoffs[0]
    lines_pdf(Path(h["drop"]) / name, "Hydrogen Engineering", "Second Edition")
    [ev] = handoffs.check(rec)
    assert ev["ok"], ev


# -- F7: one shop page, two books --------------------------------------------------------------------------------

def test_two_books_from_one_page_are_both_filed_with_their_own_items():
    shop = "https://shop.example.org/books"
    rec = handed_over(reason="Buy book Alpha", url=shop, expected_file={"kind": "pdf", "title": "Book Alpha"})
    handoffs.make(rec, {"reason": "Buy book Beta", "url": shop, "expected_file": {"kind": "pdf", "title": "Book Beta"}})
    rec.save()
    first, second = rec.handoffs
    (Path(first["drop"]) / "a.pdf").write_bytes(make_pdf("Book Alpha"))
    (Path(second["drop"]) / "b.pdf").write_bytes(make_pdf("Book Beta"))
    events = handoffs.check(rec)
    assert [e["ok"] for e in events] == [True, True]
    assert first["status"] == second["status"] == "closed" and first["saved"] != second["saved"]
    a, b = (read_front_matter(Path(h["saved"][0])) for h in (first, second))
    assert (a["title"], b["title"]) == ("Book Alpha", "Book Beta")
    assert a["source_url"] == shop and "source_url" not in b and b["handoff_url"] == shop
    assert len(rec.files) == 2 and rec.status == "paused"


# -- F11: a link in the way, a malformed expected file -----------------------------------------------------------

def test_a_link_already_in_refused_is_never_replaced():
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    refused = Path(h["drop"]) / "refused"
    refused.mkdir()
    (refused / "paper.pdf").symlink_to(refused / "nowhere.pdf")            # a dangling link
    (Path(h["drop"]) / "paper.pdf").write_bytes(b"<html>" + b"x" * 400 + b"</html>")
    [ev] = handoffs.check(rec)
    assert not ev["ok"] and Path(ev["moved_to"]).name == "paper-2.pdf"
    assert (refused / "paper.pdf").is_symlink()


@pytest.mark.parametrize("value", [7, ["a.pdf"], 3.5])
def test_a_malformed_expected_file_is_left_out(value):
    rec = handed_over(reason="Get it", expected_file=value)
    [h] = rec.handoffs
    assert "expected_file" not in h and "drop" not in h and not handoffs.expects_file(h)
    assert not (library_dir() / "human-drop" / h["id"]).exists()


# -- F12: the retired-payments note --------------------------------------------------------------------------------

def test_the_retired_note_waits_for_a_task_and_valid_flags(stub_scout, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("SCOUT_AUTO_APPROVE_PAYMENTS", "yes")
    assert scout.cli.main(["resume", "no-such-task"]) == 2
    rec = paused_task(approvals="auto")
    assert scout.cli.main(["resume", rec.id, "--approvals", "ask"]) == 2
    captured = capsys.readouterr()
    assert "no longer has any effect" not in captured.out + captured.err
    assert scout.cli.main(["resume", rec.id]) == 0
    assert "no longer has any effect" in capsys.readouterr().out


# -- F13: the nudge, and a hand-off id for `scout handoffs` --------------------------------------------------------

def test_a_resume_while_the_file_has_not_arrived_says_so():
    rec = handed_over(**HANDOFF)
    llm = FakeLLM([[call("finish", report="[partial] waiting for the PDF")]])
    Scout(TaskRecord.load(rec.id), llm=llm, client_factory=mock_client, verify=False).run()
    told = " ".join(m["content"] for m in llm.seen[0] if m["role"] == "user")
    assert "has not arrived" in told and "has finished" not in told and rec.handoffs[0]["id"] in told


def test_scout_handoffs_takes_a_hand_off_id(capsys):
    rec = handed_over(**HANDOFF)
    other = handed_over(reason="Solve the CAPTCHA")
    hid = rec.handoffs[0]["id"]
    assert scout.cli.main(["handoffs", hid]) == 0
    out = capsys.readouterr().out
    assert hid in out and other.handoffs[0]["id"] not in out and "1 open hand-off(s)." in out
    (Path(rec.handoffs[0]["drop"]) / "paper.pdf").write_bytes(make_pdf(TITLE))
    assert scout.cli.main(["handoffs", hid]) == 0
    out = capsys.readouterr().out
    assert "passed verification" in out and "Closed" in out and "No open hand-offs." in out
    assert scout.cli.main(["handoffs", f"{rec.id}-h9"]) == 2


# -- F14: refusals and the kept/ folder ----------------------------------------------------------------------------

def test_a_symlink_is_refused_and_moved_aside(tmp_path):
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    real = tmp_path / "elsewhere.pdf"
    real.write_bytes(make_pdf(TITLE))
    (Path(h["drop"]) / "paper.pdf").symlink_to(real)
    [ev] = handoffs.check(rec)
    assert not ev["ok"] and "a link" in ev["reason"]
    assert Path(ev["moved_to"]).is_symlink() and real.exists() and rec.handoffs[0]["status"] == "open"


def test_a_file_over_the_size_limit_is_refused_unread(monkeypatch):
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    (Path(h["drop"]) / "paper.pdf").write_bytes(make_pdf(TITLE))
    monkeypatch.setattr(web, "MAX_BYTES", 100)
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("read"))
    [ev] = handoffs.check(rec)
    assert not ev["ok"] and "too large" in ev["reason"]


def test_a_passing_file_for_an_item_the_library_holds_with_another_file_is_kept(tmp_path):
    other = tmp_path / "other.pdf"
    other.write_bytes(make_pdf(TITLE + " (publisher copy)"))
    save_item(Item(title=TITLE, doi="10.1234/shs.2024", kind="paper"), task_id="earlier", file=other)
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    (Path(h["drop"]) / "paper.pdf").write_bytes(make_pdf(TITLE))
    [ev] = handoffs.check(rec)
    assert ev["ok"] and "kept" in ev["note"]
    kept = Path(h["drop"]) / "kept"
    assert (kept / "paper.pdf").read_bytes() == make_pdf(TITLE) and (kept / "paper.pdf.reason.txt").exists()
    assert rec.handoffs[0]["closed_by"] == "file" and not rec.files


def test_a_playbook_click_the_gate_denies_stops_the_playbook(runner):
    from scout.playbooks import parse_playbook, run_playbook
    open_page(runner, "/plain")
    pb = parse_playbook({"name": "pay", "steps": [{"click": "Complete payment"}, {"expect": "Paid"}]})
    out = run_playbook(pb, {}, call=lambda name, a: runner.call(name, a, approve=gate("auto", [])),
                       view=lambda: runner.view, sleep=lambda s: None)
    assert "approval was denied" in out["failed_step"]["error"] and out["completed"] == 0 and title(runner) == "Basket"


def test_a_field_in_an_order_form_is_judged_by_its_own_names(runner):
    """Ticking "Mushrooms" in an order form commits nothing (no gate); a box that authorises a payment asks."""
    open_page(runner, "/order-form")
    out = runner.call("browser_click", {"element_id": element(runner, "Mushrooms").id},
                      approve=lambda a: pytest.fail("gated"))
    assert "decision" not in out and "error" not in out
    asked = []
    out = runner.call("browser_click", {"element_id": element(runner, "I authorise the payment").id},
                      approve=gate("auto", asked))
    assert out["decision"] == "denied" and asked
