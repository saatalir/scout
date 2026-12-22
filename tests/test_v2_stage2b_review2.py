"""Version 2, Stage 2, group B: the second review's fixes R0-R12 for S4 (approvals) and S6 (hand-offs). Offline: a
local headless browser with routed pages, a fake vision model, a scripted planner, local files."""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from timing import TEST_BROWSER_TIMEOUT

import scout.cli
from scout import campaign, handoffs, vision
from scout.agent import Scout
from scout.approvals import (Action, ApprovalPolicy, FormFacts, classify, needs_person, page_kinds, passive,
                             payment_frame)
from scout.browser.agent_tools import AT_POINT_JS, FORM_FACTS_JS, BrowserRunner, is_field
from scout.browser.page import locator_for
from scout.library import read_front_matter
from scout.resilience import RetryPolicy
from scout.task import TaskRecord
from test_browser_tools import Fake, eid
from test_phase1 import FakeLLM, call, handler, make_pdf
from test_v2_stage1 import stub_scout  # noqa: F401 - a fixture
from test_v2_stage1b import lines_pdf
from test_v2_stage2b import HANDOFF, TITLE, handed_over
from test_vision import Eyes, centre


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("SCOUT_PLAYBOOKS_DIR", str(tmp_path / "playbooks"))
    monkeypatch.setenv("SCOUT_AUTO_APPROVE_DOMAINS", "")


SECRET = "S3cret-Hunter2"
TYPED = "TypedName-42"


def page(title: str, body: str) -> str:
    return f"<!doctype html><html><head><title>{title}</title></head><body>{body}</body></html>"


def field(n: int) -> str:
    """An ordinary address-form field with five names (label, name, id, placeholder, aria-label)."""
    return (f'<label for="f{n}">Line {n}</label><input id="f{n}" name="line{n}" placeholder="line {n}" '
            f'aria-label="Address line {n}">')


BUTTON = 'style="width:200px;height:40px"'
PAGES = {
    # R0/R2: 17 ordinary fields, the card field last; no payment word anywhere else
    "/long-checkout": page("Checkout", '<form method="post" action="/next">' + "".join(field(n) for n in range(17))
                           + '<input id="last" name="x18" autocomplete="cc-number">'
                           '<button id="go">Continue</button></form>'),
    # R0: a card field in one form, a plain button outside it
    "/cc-page": page("Checkout", '<form method="post" action="/next"><input id="num" name="num" '
                     'autocomplete="cc-number"><label><input type="checkbox" id="gift" name="gift"> Gift wrap</label>'
                     '</form><button type="button" id="cont" aria-label="Continue" ' + BUTTON +
                     ' onclick="document.title=\'Sent\'">&rarr;</button>'
                     '<a id="rc" href="/receipt.pdf" download>Receipt</a>'),
    # R0: a payment provider's frame and a plain Continue
    "/stripe": page("Checkout", '<iframe src="https://js.stripe.com/v3/elements-inner-card.html" title="Card"></iframe>'
                    '<button type="button" id="cont" ' + BUTTON + ' onclick="document.title=\'Sent\'">Continue'
                    '</button>'),
    # R0: an identity page with no form and a plain Next
    "/passport": page("Verification", '<div><label for="pn">Document</label><input id="pn" name="passport_number">'
                      '</div><button type="button" id="next" ' + BUTTON + ' onclick="document.title=\'Sent\'">Next'
                      '</button>'),
    # R0: an article about payments and passports is no payment or identity page
    "/article": page("News", '<main><p>Payment by credit card number, passport number and IBAN: how they work.</p>'
                     '<a href="/about">About us</a></main>'),
    # R3: field values, a password above all, are never read
    "/login": page("Sign in", '<form method="post" action="/login"><label for="pw">Password</label>'
                   f'<input type="password" id="pw" name="pw" value="{SECRET}" aria-labelledby="pwl">'
                   '<span id="pwl">Your password</span>'
                   f'<input type="text" id="u" name="user" value="{TYPED}">'
                   f'<textarea id="t" name="note">{TYPED}</textarea>'
                   '<button id="b" aria-labelledby="pw">Sign in</button></form>'),
    # R5: a text area in a form
    "/comment": page("Comment", '<form method="post" action="/c"><textarea id="t" name="c" aria-label="Comment">'
                     '</textarea></form>'),
    # R6: a form on r.test that posts to another site
    "/cross-post": page("Find", '<form method="post" action="https://elsewhere.test/s"><input name="q">'
                        '<button id="b" ' + BUTTON + '>Go</button></form>'),
    # R7: a GET search form whose submit handler is set as a DOM property
    "/prop": page("Find", '<form method="get" action="/s"><input name="q" type="search"><button id="b">Search</button>'
                  '</form><script>document.forms[0].onsubmit = () => { document.title = "Sent"; };</script>'),
    "/prop-el": page("Find", '<form method="get" action="/s"><input name="q" type="search"><button id="b">Search'
                     '</button></form><script>document.getElementById("b").onclick = () => 1;</script>'),
    "/good": page("Find", '<form method="get" action="/s"><input name="q" type="search"><button id="b">Search</button>'
                  '</form>'),
    # R9: a checkbox that submits its order form
    "/checkbox-submit": page("Order", '<form method="post" action="/pay"><label><input type="checkbox" id="gw" '
                             'name="gift" onchange="this.form.requestSubmit()"> Gift wrap</label>'
                             '<button>Place order</button></form>'),
    "/checkbox-prop": page("Order", '<form method="post" action="/pay"><label><input type="checkbox" id="gw" '
                           'name="gift"> Gift wrap</label><button>Place order</button></form>'
                           '<script>document.getElementById("gw").onchange = function () '
                           '{ this.form.requestSubmit(); };</script>'),
    # R11: the page moves after it was read
    "/moving": page("Moving", "<main>Here</main>"),
}


async def routes(context):
    async def serve(route):
        path = "/" + route.request.url.split("/", 3)[3].split("?")[0]
        body = PAGES.get(path, page("Done", "<main>Done</main>"))
        await route.fulfill(status=200, content_type="text/html", body=body)

    async def blank(route):
        await route.fulfill(status=200, content_type="text/html", body="<html><body><input name='n'></body></html>")
    await context.route("https://r.test/**", serve)
    await context.route("https://elsewhere.test/**", serve)
    await context.route("https://js.stripe.com/**", blank)


@pytest.fixture
def runner():
    r = BrowserRunner("local-test", setup=routes)
    yield r
    r.close()


def open_page(runner, path: str):
    runner.call("browser_open", {"url": f"https://r.test{path}"}, approve=lambda a: pytest.fail("no gate on open"))


def by_dom_id(runner, dom_id: str):
    """The page-model element whose DOM id is `dom_id`."""
    for e in runner.view.elements:
        loc = locator_for(runner.page, e.id)
        if runner.run(loc.first.evaluate("(n) => n.id")) == dom_id:
            return e
    raise AssertionError(dom_id)


def gate(mode: str, asked: list, answer: bool = False):
    policy = ApprovalPolicy.from_env(mode)
    return lambda action: policy.decide(action, None, lambda s: asked.append(s) or answer).approved


def vtools(runner, css: str, label: str, approve):
    spot = centre(runner, css)
    return vision.VisionTools(llm=Eyes(where=lambda p: {**spot, "label": label}), screen=runner.screen,
                              approve=approve, actions=[], coords="pixels")


def title(runner) -> str:
    return runner.screen().state()["title"]


# -- R0: a payment or identity PAGE sends every committing click to the person -------------------------------------

def test_a_long_checkout_form_with_the_card_field_last_is_a_payment(runner):
    """R2's case: before, the field list was cut at 80 strings and the card field fell off."""
    open_page(runner, "/long-checkout")
    el = by_dom_id(runner, "go")
    a = runner._action(el.id, el, "Continue")
    assert len(a.form.fields) > 80 and "cc-number" in a.form.fields      # R2: no cap
    assert a.page_payment is True and classify(a).name == "payment"
    asked = []
    out = runner.call("click_submit", {"element_id": el.id, "action_summary": "Continue"}, approve=gate("auto", asked))
    assert out["decision"] == "denied" and len(asked) == 1 and title(runner) == "Checkout"


def test_a_plain_continue_on_a_page_with_a_card_field_asks_the_person(runner):
    open_page(runner, "/cc-page")
    asked = []
    out = runner.call("browser_click", {"element_id": by_dom_id(runner, "cont").id}, approve=gate("auto", asked))
    assert out["decision"] == "denied" and len(asked) == 1 and title(runner) == "Checkout"
    vt = vtools(runner, "#cont", "Continue", gate("auto", asked))
    out = vt.call("vision_click", {"target": "the Continue arrow"})
    assert out["decision"] == "denied" and len(asked) == 2 and title(runner) == "Checkout"
    runner.run(runner.page.focus("#cont"))
    for key in ("space", "enter"):
        out = vt.call("vision_key", {"key": key})
        assert out["decision"] == "denied" and title(runner) == "Checkout"
    assert len(asked) == 4
    # a pure field interaction stays free: ticking a box with no script of its own
    out = runner.call("browser_click", {"element_id": by_dom_id(runner, "gift").id},
                      approve=lambda a: pytest.fail("gated"))
    assert "decision" not in out and "error" not in out


def test_a_payment_providers_frame_makes_a_payment_page(runner):
    open_page(runner, "/stripe")
    asked = []
    out = runner.call("browser_click", {"element_id": by_dom_id(runner, "cont").id}, approve=gate("auto", asked))
    assert out["decision"] == "denied" and asked and title(runner) == "Checkout"
    out = vtools(runner, "#cont", "Continue", gate("auto", asked)).call("vision_click", {"target": "Continue"})
    assert out["decision"] == "denied" and len(asked) == 2 and title(runner) == "Checkout"


def test_an_identity_page_sends_next_to_the_person(runner):
    open_page(runner, "/passport")
    asked = []
    out = runner.call("browser_click", {"element_id": by_dom_id(runner, "next").id}, approve=gate("auto", asked))
    assert out["decision"] == "denied" and asked and title(runner) == "Verification"
    el = by_dom_id(runner, "next")
    a = runner._action(el.id, el, "Next")
    assert a.page_identity is True and classify(a).name == "identity"


def test_an_article_about_payments_is_no_payment_page(runner):
    open_page(runner, "/article")
    el = next(e for e in runner.view.elements if e.name == "About us")
    a = runner._action(el.id, el, "About us")
    assert (a.page_payment, a.page_identity) == (False, False)
    out = runner.call("browser_click", {"element_id": el.id}, approve=lambda a: pytest.fail("gated"))
    assert "decision" not in out and out["title"] == "Done"


def ctl(*names: str, autocomplete: str = "", type_: str = "text") -> dict:
    return {"type": type_, "autocomplete": autocomplete, "names": list(names)}


@pytest.mark.parametrize("facts, kinds", [
    ({"controls": [ctl("Number", autocomplete="cc-number")], "frames": []}, (True, False)),
    ({"controls": [ctl("billing cc-exp", autocomplete="section-a billing cc-exp")], "frames": []}, (True, False)),
    ({"controls": [ctl("cardNumber")], "frames": []}, (True, False)),
    ({"controls": [ctl("CVC")], "frames": []}, (True, False)),
    ({"controls": [ctl("Name on card")], "frames": []}, (True, False)),
    ({"controls": [ctl("IBAN")], "frames": []}, (True, False)),
    ({"controls": [ctl("Kartennummer")], "frames": []}, (True, False)),
    ({"controls": [], "frames": ["m.stripe.network"]}, (True, False)),
    ({"controls": [], "frames": ["checkoutshopper-live.adyen.com"]}, (True, False)),
    ({"controls": [ctl("passport_number")], "frames": []}, (False, True)),
    ({"controls": [ctl("Αριθμός ταυτότητας")], "frames": []}, (False, True)),
    ({"controls": [ctl("Date of birth"), ctl("Document type")], "frames": []}, (False, True)),
    ({"controls": [ctl("Upload", type_="file"), ctl("Photo of your ID")], "frames": []}, (False, True)),
    ({"controls": [ctl("Selfie", type_="file")], "frames": []}, (False, True)),
    # a sign-up form with a birth date and a password named "pass" is no identity page; nor is a search box
    ({"controls": [ctl("Email"), ctl("pass", type_="password"), ctl("Date of birth"), ctl("User id")],
      "frames": []}, (False, False)),
    ({"controls": [ctl("Search payments")], "frames": ["www.youtube.com", "stripe.com.evil.test"]}, (False, False)),
    (None, (None, None)),
])
def test_page_kinds(facts, kinds):
    assert page_kinds(facts) == kinds


def test_the_frame_table():
    assert payment_frame("js.stripe.com") and payment_frame("www.paypal.com") and payment_frame("mollie.com")
    assert not payment_frame("notstripe.com") and not payment_frame("") and not payment_frame(None)


def test_a_passive_field_drops_the_page_and_the_form():
    a = Action("Tick", names=("Gift wrap",), form=FormFacts(fields=("card number",)), page_payment=True)
    assert needs_person(a) and not needs_person(passive(a))
    assert needs_person(passive(Action("Tick", names=("I authorise the payment",), page_payment=True)))


# -- R1: a download click goes through the same gate --------------------------------------------------------------

def test_a_download_on_a_payment_page_asks_first(runner):
    open_page(runner, "/cc-page")
    asked = []
    out = runner.call("browser_download", {"element_id": by_dom_id(runner, "rc").id}, approve=gate("auto", asked))
    assert out["decision"] == "denied" and len(asked) == 1


# -- R3: no field value is ever read -------------------------------------------------------------------------------

def test_no_password_or_field_value_is_ever_read(runner):
    open_page(runner, "/login")
    assert SECRET not in json.dumps([e.__dict__ for e in runner.view.elements]) + json.dumps(runner.view.for_model())
    for css in ("#pw", "#u", "#t", "#b"):
        facts = runner.run(runner.page.locator(css).evaluate(FORM_FACTS_JS))
        text = json.dumps(facts)
        assert SECRET not in text and TYPED not in text, (css, text)
        spot = centre(runner, css)
        at = runner.run(runner.page.evaluate(AT_POINT_JS, [spot["x"], spot["y"], False]))
        runner.run(runner.page.focus(css))
        focused = runner.run(runner.page.evaluate(AT_POINT_JS, [0, 0, True]))
        assert SECRET not in json.dumps([at, focused]) and TYPED not in json.dumps([at, focused]), css
    # the button labelled by the password field reads as its own text, never the field's value
    facts = runner.run(runner.page.locator("#b").evaluate(FORM_FACTS_JS))
    assert facts["names"] == ["Sign in"]


def test_no_password_reaches_the_record():
    @contextmanager
    def client(tor=False):
        with httpx.Client(transport=httpx.MockTransport(handler)) as c:
            yield c
    script = [[call("browser_open", url="https://r.test/login")],
              lambda m: [call("browser_click", element_id=eid(m, '"Your password"'))],
              lambda m: [call("click_submit", element_id=eid(m, '"Sign in"'), action_summary="Sign in")],
              [call("vision_key", key="enter")],
              [call("finish", report="[done]")], [call("finish", report="[done]")]]
    rec = Scout(TaskRecord.create("Use the site.", tor=False), llm=Fake(script), client_factory=client,
                browser_profile="local-test", browser_setup=routes, ask_approval=lambda s: False,
                approvals=ApprovalPolicy.from_env("ask"), verify=False,
                model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None)).run()
    stored = "".join(p.read_text(errors="replace") for p in rec.dir.rglob("*") if p.is_file())
    assert rec.state["approvals"] and SECRET not in stored


# -- R4: the move to live holds the task's lock ------------------------------------------------------------------

def drop(rec) -> Path:
    p = Path(rec.handoffs[0]["drop"]) / "paper.pdf"
    p.write_bytes(make_pdf(TITLE))
    return p


def test_a_resume_never_saves_a_stale_record_over_a_closed_hand_off(stub_scout, monkeypatch):  # noqa: F811
    """`scout handoffs` closes the hand-off while the resume asks the model server: the run starts from the record
    on disk, not from the one the resume read before."""
    rec = handed_over(**HANDOFF)

    def meanwhile():
        drop(rec)
        [ev] = handoffs.check_task(TaskRecord.load(rec.id))[0]            # another process: `scout handoffs`
        assert ev["ok"]
    monkeypatch.setattr(scout.cli, "startup_check", meanwhile)
    assert scout.cli.main(["resume", rec.id]) == 0
    after = TaskRecord.load(rec.id)
    assert after.handoffs[0]["status"] == "closed" and len(after.files) == 1 and after.status == "done"


def test_a_hand_off_check_never_saves_over_a_run_that_started_meanwhile(stub_scout, monkeypatch):  # noqa: F811
    """`scout handoffs` holds the task's lock and has read the record when the resume wants to start: the resume
    waits for it, reads the record again, and the run's own saves are the last word."""
    rec = handed_over(**HANDOFF)
    inside, go, seen = threading.Event(), threading.Event(), {}
    real = handoffs.check

    def slow_check(r):
        if threading.current_thread().name == "checker":
            inside.set()
            go.wait(TEST_BROWSER_TIMEOUT)
            seen["run.json"] = (r.dir / "run.json").exists()
        return real(r)
    monkeypatch.setattr(handoffs, "check", slow_check)
    checker = threading.Thread(target=lambda: handoffs.check_task(TaskRecord.load(rec.id)), name="checker")

    def meanwhile():
        drop(rec)
        checker.start()
        assert inside.wait(TEST_BROWSER_TIMEOUT)
        threading.Timer(0.5, go.set).start()
    monkeypatch.setattr(scout.cli, "startup_check", meanwhile)
    assert scout.cli.main(["resume", rec.id]) == 0
    checker.join(TEST_BROWSER_TIMEOUT)
    after = TaskRecord.load(rec.id)
    assert seen["run.json"] is False                                     # the check ran before the run was live
    assert after.status == "done" and after.handoffs[0]["status"] == "closed" and len(after.files) == 1


def test_a_resume_stops_when_the_hand_off_check_finds_the_task_live(stub_scout, monkeypatch, capsys):  # noqa: F811
    rec = handed_over(**HANDOFF)
    monkeypatch.setattr(handoffs, "check_task", lambda r: ([], f"task {r.id} is live (pid 4242 on this host)"))
    assert scout.cli.main(["resume", rec.id]) == 1
    assert "live" in capsys.readouterr().err and not stub_scout.made
    assert scout.cli.main(["resume", rec.id, "--unattended"]) == 0 and not stub_scout.made


# -- R10: the session lock is released on every path, after the skip note --------------------------------------

def campaign_task(status: str = "paused") -> TaskRecord:
    rec = TaskRecord.create("q", tor=False)
    rec.status, rec.approvals = status, "ask"
    campaign.configure(rec.state, minutes=60)
    rec.save()
    return rec


def test_ctrl_c_in_the_startup_check_releases_the_session_lock(stub_scout, monkeypatch):  # noqa: F811
    rec = campaign_task()

    def interrupted():
        assert (rec.dir / ".session.lock").exists()
        raise KeyboardInterrupt
    monkeypatch.setattr(scout.cli, "startup_check", interrupted)
    with pytest.raises(KeyboardInterrupt):
        scout.cli.main(["resume", rec.id])
    assert not (rec.dir / ".session.lock").exists()


def test_a_skip_note_is_written_before_the_session_lock_is_released(stub_scout, monkeypatch):  # noqa: F811
    rec = campaign_task(status="needs_human")
    real, at_release = campaign.release_lock, []

    def release(folder):
        at_release.append(TaskRecord.load(rec.id).state["campaign"].get("skipped"))
        real(folder)
    monkeypatch.setattr(campaign, "release_lock", release)
    assert scout.cli.main(["resume", rec.id, "--unattended"]) == 0
    assert at_release and at_release[0] and "waits for a person" in at_release[0][-1]["reason"]
    assert not (rec.dir / ".session.lock").exists() and not stub_scout.made


# -- R5: Space with an unknown focus, a line break in any form ------------------------------------------------------

class BlindScreen:
    """A screen that cannot tell what has focus (like the desktop)."""
    name = "desktop"

    def __init__(self):
        self.keys = []

    def shot(self) -> bytes:
        return b"\x89PNG\r\n\x1a\n" + b"\x00" * 8 + b"IHDR" + b"\x00\x00\x01\x00\x00\x00\x01\x00" + bytes(len(self.keys))

    def key(self, k):
        self.keys.append(k)

    def focused(self):
        return None

    def at(self, x, y):
        return None

    def state(self):
        return {}


def test_space_with_an_unknown_focus_is_asked():
    scr, asked = BlindScreen(), []
    vt = vision.VisionTools(llm=Eyes(), screen=lambda: scr, approve=lambda a: asked.append(a) or False, actions=[],
                            coords="pixels")
    out = vt.call("vision_key", {"key": "space"})
    assert out["decision"] == "denied" and asked and scr.keys == []
    assert "changed" in vt.call("vision_key", {"key": "tab"}) and scr.keys == ["tab"]


def test_a_line_break_in_a_text_area_of_a_form_is_asked(runner):
    open_page(runner, "/comment")
    runner.run(runner.page.focus("#t"))
    asked = []
    vt = vision.VisionTools(llm=Eyes(), screen=runner.screen, approve=lambda a: asked.append(a) or False, actions=[],
                            coords="pixels")
    out = vt.call("vision_type", {"text": "first line\nsecond line"})
    assert out["decision"] == "denied" and asked
    assert runner.run(runner.page.evaluate("document.getElementById('t').value")) == ""


# -- R6: vision tells the gate where a form submits -----------------------------------------------------------------

def test_vision_on_a_cross_site_form_meets_the_domain_limit(runner, monkeypatch):
    monkeypatch.setenv("SCOUT_AUTO_APPROVE_DOMAINS", "r.test")
    open_page(runner, "/cross-post")
    policy, decisions = ApprovalPolicy.from_env("auto"), []

    def approve(action):
        decisions.append(policy.decide(action, None))
        return decisions[-1].approved
    out = vtools(runner, "#b", "Go", approve).call("vision_click", {"target": "the Go button"})
    assert out["decision"] == "denied" and decisions[0].gate == "approval-domain" and title(runner) == "Find"


# -- R7: no-change needs the same origin, no DOM handler, no change word in the action URL --------------------------

def lookup(action_url: str, button: str = "Search", page_url: str = "https://bank.test/konto") -> Action:
    return Action("Go", page_url, names=(button,),
                  form=FormFacts(method="get", input_types=("search", "button-submit"), names=(), scripted=False,
                                 submitter=True, action_url=action_url))


@pytest.mark.parametrize("action", [
    lookup("https://bank.test/account/logout"),
    lookup("https://bank.test/s?action=delete"),
    lookup("https://bank.test/abmelden"),
    lookup("https://bank.test/s", button="Log out"),
    lookup("https://bank.test/s", button="Sign out"),
    lookup("https://bank.test/s", button="Αποσύνδεση"),
    lookup("https://bank.test/s", button="Cerrar sesión"),
    lookup("https://bank.test:8443/s"),                       # another port
    lookup("http://bank.test/s"),                             # another scheme
])
def test_what_is_not_a_lookup(action):
    assert classify(action).name == "irreversible"


def test_a_lookup_on_the_same_origin_still_changes_nothing():
    assert classify(lookup("https://bank.test:443/s?q=a")).name == "no-change"


@pytest.mark.parametrize("path", ["/prop", "/prop-el"])
def test_a_handler_set_as_a_dom_property_is_a_script(runner, path):
    open_page(runner, path)
    el = by_dom_id(runner, "b")
    a = runner._action(el.id, el, "Search")
    assert a.form.scripted is True and classify(a).name == "irreversible"
    open_page(runner, "/good")
    el = by_dom_id(runner, "b")
    assert classify(runner._action(el.id, el, "Search")).name == "no-change"


# -- R8: words ---------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text", ["cc_exp_month", "ccNumber", "cc-holder name", "Bezahlvorgang abschließen",
                                  "Charge my card", "Enable autopay", "Prepayment", "Place your order by Friday",
                                  "Finalise order"])
def test_more_payment_wordings(text):
    assert classify(Action("Continue", names=(text,))).name == "payment"


@pytest.mark.parametrize("text", ["Confirm your identity", "Prove your identity"])
def test_more_identity_wordings(text):
    assert classify(Action("Continue", names=(text,))).name == "identity"


@pytest.mark.parametrize("text", ["Order by date", "Sort order", "In order to continue"])
def test_order_by_alone_is_still_no_payment(text):
    assert classify(Action(text, names=(text,))).name == "irreversible"


# -- R9: a field with its own script keeps its form's and page's context --------------------------------------------

def test_switch_and_option_roles_are_not_fields():
    assert not is_field("div", None, "switch") and not is_field("div", None, "option")
    assert is_field("div", None, "checkbox") and is_field("option", None)


@pytest.mark.parametrize("path", ["/checkbox-submit", "/checkbox-prop"])
def test_a_checkbox_that_submits_its_order_form_asks_the_person(runner, path):
    open_page(runner, path)
    asked = []
    out = runner.call("browser_click", {"element_id": by_dom_id(runner, "gw").id}, approve=gate("auto", asked))
    assert out["decision"] == "denied" and asked and title(runner) == "Order"
    out = vtools(runner, "#gw", "Gift wrap", gate("auto", asked)).call("vision_click", {"target": "Gift wrap box"})
    assert out["decision"] == "denied" and len(asked) == 2 and title(runner) == "Order"


# -- R11: the gate is told the page the browser is on now -----------------------------------------------------------

def test_request_approval_and_the_gate_use_the_live_page(runner):
    open_page(runner, "/moving")
    runner.run(runner.page.evaluate("() => history.pushState({}, '', '/moved')"))
    assert runner.view.url.endswith("/moving") and runner.current_url() == "https://r.test/moved"
    s = Scout(TaskRecord.create("q", tor=False), llm=FakeLLM([]), approvals=ApprovalPolicy.from_env("auto"),
              ask_approval=lambda s: pytest.fail("asked"))
    s._browser = runner
    try:
        out = s.call(None, "request_approval", {"action_summary": "Send the form"})
        assert out["decision"] == "approved" and s.rec.state["approvals"][-1]["url"] == "https://r.test/moved"
        assert s._gate(Action("Send")) and s.rec.state["approvals"][-1]["url"] == "https://r.test/moved"
    finally:
        s._browser = None


# -- R12: one title, two books; a reason file that is a link -----------------------------------------------------

@pytest.mark.parametrize("first, second", [
    ({"identifier": "ISBN 978-3-16-148410-0"}, {"identifier": "ISBN 978-0-306-40615-7"}),
    ({"edition": "first"}, {"edition": "second"}),
])
def test_one_shop_page_two_books_with_one_title(first, second):
    shop, book = "https://shop.example.org/books", "Hydrogen Book"
    rec = handed_over(reason="Buy it", url=shop, expected_file={"kind": "pdf", "title": book, **first})
    handoffs.make(rec, {"reason": "Buy the other", "url": shop, "expected_file": {"kind": "pdf", "title": book,
                                                                               **second}})
    rec.save()
    a, b = rec.handoffs
    lines_pdf(Path(a["drop"]) / "a.pdf", book, "First Edition")
    lines_pdf(Path(b["drop"]) / "b.pdf", book, "Second Edition")
    events = handoffs.check(rec)
    assert [e["ok"] for e in events] == [True, True], events
    assert a["saved"] != b["saved"] and not any(e.get("note") for e in events)
    ma, mb = (read_front_matter(Path(h["saved"][0])) for h in (a, b))
    assert ma["source_url"] == shop and mb["handoff_url"] == shop and "source_url" not in mb


def test_a_reason_file_that_is_a_link_is_never_written_through(tmp_path):
    rec = handed_over(**HANDOFF)
    h = rec.handoffs[0]
    refused = Path(h["drop"]) / "refused"
    refused.mkdir()
    target = tmp_path / "elsewhere.txt"
    (refused / "paper.pdf.reason.txt").symlink_to(target)               # a dangling link where the reason goes
    (Path(h["drop"]) / "paper.pdf").write_bytes(b"<html>" + b"x" * 400 + b"</html>")
    [ev] = handoffs.check(rec)
    assert not ev["ok"] and Path(ev["moved_to"]).name == "paper-2.pdf" and not target.exists()

