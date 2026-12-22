"""Version 2, Stage 2, group B: the third review's fixes for S4 (approvals) and S6 (hand-offs). Offline: a local
headless browser with routed pages (made-up hosts, served by the test), a fake vision model, a scripted planner."""

from __future__ import annotations

import json
import time
from contextlib import contextmanager

import httpx
import pytest

import scout.cli
from scout import vision
from scout.agent import Scout
from scout.approvals import Action, ApprovalPolicy, classify, page_kinds
from scout.browser.agent_tools import AT_POINT_JS, FORM_FACTS_JS, BrowserRunner
from scout.resilience import RetryPolicy
from scout.task import TaskRecord
from test_browser_tools import Fake, eid
from test_phase1 import call, handler
from test_v2_stage1 import paused_task, stub_scout  # noqa: F401 - a fixture
from test_v2_stage2b_review2 import by_dom_id, ctl, gate, lookup, open_page, title, vtools
from test_vision import Eyes, centre


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("SCOUT_PLAYBOOKS_DIR", str(tmp_path / "playbooks"))
    monkeypatch.setenv("SCOUT_AUTO_APPROVE_DOMAINS", "")


def page(title_: str, body: str) -> str:
    return f"<!doctype html><html><head><title>{title_}</title></head><body>{body}</body></html>"


BUTTON = 'style="width:200px;height:40px"'
CONTINUE = f'<button type="button" id="cont" {BUTTON} onclick="document.title=\'Sent\'">Continue</button>'
SECRETS = ("SECRET-CE-2", "SECRET-WRAP-CE-4", "SECRET-IMG-5")
PAGES = {
    # S1: a payment page whose only listener is on the document: Enter or Space with the focus on body sends it
    "/body-pay": page("Checkout", '<form method="post" action="/pay"><input id="cc" name="cc" autocomplete="cc-number">'
                      '</form><script>document.addEventListener("keydown", e => { if (e.key === "Enter" || '
                      'e.key === " ") document.title = "Sent"; }); document.addEventListener("click", e => { '
                      'if (e.target === document.body || e.target === document.documentElement) '
                      'document.title = "Sent"; });</script>'),
    # S2: a frame whose src redirects to a payment provider; a payment provider's frame inside a cross-origin frame
    "/redirect-frame": page("Checkout", '<iframe src="https://r.test/redir" title="Card"></iframe>' + CONTINUE),
    "/nested-frame": page("Checkout", '<iframe src="https://elsewhere.test/outer" title="Pay"></iframe>' + CONTINUE),
    "/outer": page("Outer", '<iframe src="https://js.stripe.com/v3/elements-inner-card.html"></iframe>'),
    # S3: aria-labelledby inside an open shadow root and inside a same-origin frame
    "/shadow-label": page("Checkout", '<div id="host"></div>' + CONTINUE +
                          '<script>const r = document.getElementById("host").attachShadow({mode: "open"});'
                          'r.innerHTML = \'<span id="l">Card number</span><input name="x1" aria-labelledby="l">\';'
                          '</script>'),
    "/frame-label": page("Checkout", '<iframe src="https://r.test/inner-label"></iframe>' + CONTINUE),
    "/inner-label": page("Inner", '<span id="l">Card number</span><input name="x1" aria-labelledby="l">'),
    # S3: a relative frame src inside a same-origin frame resolves against that frame's base, not the top page's
    "/frame-base": page("Checkout", '<iframe src="https://r.test/inner-base"></iframe>' + CONTINUE),
    "/inner-base": ('<!doctype html><html><head><base href="https://js.stripe.com/"></head><body>'
                    '<iframe src="v3/card"></iframe></body></html>'),
    # S4: dropdowns on a payment page: one that submits its form on change, one that does not
    "/select-inline": page("Checkout", '<form method="post" action="/pay"><input name="cc" autocomplete="cc-number">'
                           '<select id="s" name="ship" onchange="this.form.requestSubmit()"><option>Standard</option>'
                           '<option>Express</option></select></form>'),
    "/select-prop": page("Checkout", '<form method="post" action="/pay"><input name="cc" autocomplete="cc-number">'
                         '<select id="s" name="ship"><option>Standard</option><option>Express</option></select></form>'
                         '<script>document.getElementById("s").oninput = function () '
                         '{ this.form.requestSubmit(); };</script>'),
    "/select-htmx": page("Checkout", '<form method="post" action="/pay"><input name="cc" autocomplete="cc-number">'
                         '<select id="s" name="ship" hx-post="/pay" hx-trigger="change"><option>Standard</option>'
                         '<option>Express</option></select></form>'),
    "/select-plain": page("Checkout", '<form method="post" action="/pay"><input name="cc" autocomplete="cc-number">'
                          '<select id="s" name="ship"><option>Standard</option><option>Express</option></select>'
                          '</form>'),
    "/select-free": page("Find", '<form method="get" action="/s"><select id="s" name="sort" '
                         'onchange="document.title=\'Sorted\'"><option>Newest</option><option>Oldest</option></select>'
                         '</form>'),
    # S5, S6: text inside editable areas and an image button's value are never read (outside <main>, so the page
    # model's text does not carry them either)
    "/secrets": page("Profile", '<main><h1>Profile</h1></main><aside>'
                     f'<button type="button" id="b" aria-labelledby="bl" {BUTTON} onclick="document.title=\'Shown\'">'
                     '&rarr;</button>'
                     '<div id="bl">Show note <span contenteditable="true" aria-label="Private note">SECRET-CE-2</span>'
                     '</div><form method="post" action="/save"><label id="wrap">Nickname <input id="n" name="nick"> '
                     '<span contenteditable="true" aria-label="Extra">SECRET-WRAP-CE-4</span></label>'
                     f'<input type="image" id="img" alt="Save profile" title="Save profile" value="SECRET-IMG-5" '
                     f'{BUTTON}>'
                     '</form></aside>'),
    # W1: a patent office's search by document number is a lookup, not an identity page
    "/patent": page("Patents", '<form method="get" action="/search"><label for="dn">Document number</label>'
                    '<input id="dn" name="docnum"><button id="go">Search</button></form>'),
    "/upload-doc": page("Upload", '<form method="post" action="/up"><input type="file" id="f" name="doc" '
                        'aria-label="Upload document"><button id="go">Send</button></form>'),
    "/upload-passport": page("Upload", '<form method="post" action="/up"><input type="file" id="f" name="doc" '
                             'aria-label="Upload your passport"><button id="go">Send</button></form>'),
}


async def routes(context):
    async def serve(route):
        path = "/" + route.request.url.split("/", 3)[3].split("?")[0]
        if path == "/redir":
            await route.fulfill(status=302, headers={"location": "https://js.stripe.com/v3/elements-inner-card.html"})
            return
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


def frames_loaded(runner, host: str) -> None:
    for _ in range(100):
        if any(host in (f.url or "") for f in runner.page.frames):
            return
        time.sleep(0.05)
    raise AssertionError(f"no frame from {host}")


# -- S1: page facts with the focus on the page itself ---------------------------------------------------------------

def test_enter_and_space_with_body_focus_on_a_payment_page_ask_the_person(runner):
    open_page(runner, "/body-pay")
    runner.run(runner.page.evaluate("document.activeElement && document.activeElement.blur()"))
    focus = runner.screen().focused()
    assert focus["tag"] == "body" and focus["page"]["controls"]          # not None: the page's facts come along
    asked = []
    vt = vision.VisionTools(llm=Eyes(), screen=runner.screen, approve=gate("auto", asked), actions=[],
                            coords="pixels")
    for key in ("enter", "space"):
        out = vt.call("vision_key", {"key": key})
        assert out["decision"] == "denied" and title(runner) == "Checkout", key
    assert len(asked) == 2
    # typing with no field focused is still refused
    out = vt.call("vision_type", {"text": "hello"})
    assert "cannot tell which field has focus" in out["error"]
    # a click on the page itself uses the page's facts
    vt = vision.VisionTools(llm=Eyes(where=lambda p: {"x": 600, "y": 500, "label": ""}), screen=runner.screen,
                            approve=gate("auto", asked), actions=[], coords="pixels")
    assert runner.screen().at(600, 500)["tag"] in ("body", "html")
    out = vt.call("vision_click", {"target": "the empty page"})
    assert out["decision"] == "denied" and len(asked) == 3 and title(runner) == "Checkout"


# -- S2: every frame the browser knows of ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", ["/redirect-frame", "/nested-frame"])
def test_a_payment_frame_the_page_cannot_see_still_makes_a_payment_page(runner, path):
    open_page(runner, path)
    frames_loaded(runner, "js.stripe.com")
    js = runner.run(runner.page.locator("#cont").evaluate(FORM_FACTS_JS))
    assert "js.stripe.com" not in js["page"]["frames"]                  # the page's own JS cannot see it
    asked = []
    out = runner.call("browser_click", {"element_id": by_dom_id(runner, "cont").id}, approve=gate("auto", asked))
    assert out["decision"] == "denied" and len(asked) == 1 and title(runner) == "Checkout"
    out = vtools(runner, "#cont", "Continue", gate("auto", asked)).call("vision_click", {"target": "Continue"})
    assert out["decision"] == "denied" and len(asked) == 2 and title(runner) == "Checkout"


def test_frames_merge_into_facts_the_js_could_not_give():
    from scout.browser.agent_tools import with_frames

    class Frame:
        def __init__(self, url):
            self.url = url

    class Page:
        main_frame = Frame("https://shop.test/")
        frames = [main_frame, Frame("https://checkout.stripe.com/x"), Frame("about:blank")]
    assert with_frames({}, Page())["page"] == {"frames": ["checkout.stripe.com"]}
    assert page_kinds(with_frames({}, Page())["page"]) == (True, None)
    merged = with_frames({"page": {"controls": [], "frames": ["a.test"]}}, Page())["page"]
    assert merged["frames"] == ["a.test", "checkout.stripe.com"] and page_kinds(merged) == (True, False)


# -- S3: ids in their own root; relative frame sources against their own base --------------------------------------

@pytest.mark.parametrize("path, frame", [("/shadow-label", None), ("/frame-label", "inner-label")])
def test_labelled_by_inside_a_shadow_root_or_a_frame_makes_a_payment_page(runner, path, frame):
    open_page(runner, path)
    if frame:
        frames_loaded(runner, frame)
        runner.run(runner.page.frame_locator("iframe").locator("input").wait_for())
    el = by_dom_id(runner, "cont")
    a = runner._action(el.id, el, "Continue")
    assert a.page_payment is True and classify(a).name == "payment"
    asked = []
    out = runner.call("browser_click", {"element_id": el.id}, approve=gate("auto", asked))
    assert out["decision"] == "denied" and asked and title(runner) == "Checkout"


def test_a_relative_frame_src_resolves_against_its_own_document(runner):
    open_page(runner, "/frame-base")
    runner.run(runner.page.frame_locator("iframe").locator("iframe").wait_for(state="attached"))
    js = runner.run(runner.page.locator("#cont").evaluate(FORM_FACTS_JS))
    assert "js.stripe.com" in js["page"]["frames"]


# -- S4: a dropdown with its own script is judged like a click -------------------------------------------------------

@pytest.mark.parametrize("path", ["/select-inline", "/select-prop", "/select-htmx"])
def test_a_scripted_dropdown_on_a_payment_page_asks_the_person(runner, path):
    open_page(runner, path)
    asked = []
    out = runner.call("browser_select", {"element_id": by_dom_id(runner, "s").id, "option": "Express"},
                      approve=gate("auto", asked))
    assert out["decision"] == "denied" and len(asked) == 1 and '"Express"' in asked[0]
    assert title(runner) == "Checkout"
    assert runner.run(runner.page.evaluate("document.getElementById('s').value")) == "Standard"


@pytest.mark.parametrize("path", ["/select-plain", "/select-free"])
def test_a_plain_dropdown_or_one_off_a_payment_page_stays_free(runner, path):
    open_page(runner, path)
    out = runner.call("browser_select", {"element_id": by_dom_id(runner, "s").id, "option": "Express"
                                         if path == "/select-plain" else "Oldest"},
                      approve=lambda a: pytest.fail("gated"))
    assert "decision" not in out and "error" not in out


# -- S5, S6: no text from inside a field, no image button's value ---------------------------------------------------

def no_secret(*things) -> None:
    text = json.dumps(things, default=lambda o: o.__dict__ if hasattr(o, "__dict__") else str(o))
    assert not any(s in text for s in SECRETS), text


def test_no_editable_text_or_image_value_is_read(runner):
    open_page(runner, "/secrets")
    no_secret([e.__dict__ for e in runner.view.elements], runner.view.for_model())
    for css in ("#b", "#n", "#img", "#wrap", "#bl"):
        no_secret(runner.run(runner.page.locator(css).evaluate(FORM_FACTS_JS)), css)
        spot = centre(runner, css)
        no_secret(runner.run(runner.page.evaluate(AT_POINT_JS, [spot["x"], spot["y"], False])), css)
    for css in ("#b", "#n", "#img"):
        runner.run(runner.page.focus(css))
        no_secret(runner.run(runner.page.evaluate(AT_POINT_JS, [0, 0, True])), css)
    for dom_id in ("b", "n", "img"):
        el = by_dom_id(runner, dom_id)
        no_secret(runner._action(el.id, el, "x").texts())
    assert runner.run(runner.page.locator("#b").evaluate(FORM_FACTS_JS))["names"] == ["Show note", "\u2192"]
    assert runner.run(runner.page.locator("#img").evaluate(FORM_FACTS_JS))["names"] == ["Save profile"]
    # every approval the gate is asked, from the browser tools and from vision
    asked: list[Action] = []
    runner.call("click_submit", {"element_id": by_dom_id(runner, "img").id, "action_summary": "Save"},
                approve=lambda a: asked.append(a) or False)
    for css, label in (("#wrap", "Nickname"), ("#b", "Show note")):
        vtools(runner, css, label, lambda a: asked.append(a) or False).call("vision_click", {"target": label})
    runner.run(runner.page.focus("#n"))
    vt = vision.VisionTools(llm=Eyes(), screen=runner.screen, approve=lambda a: asked.append(a) or False,
                            actions=[], coords="pixels")
    vt.call("vision_type", {"text": "a\nb"})
    vt.call("vision_key", {"key": "enter"})
    assert len(asked) >= 3
    no_secret([a.texts() for a in asked], [a.summary for a in asked])


def test_an_image_button_is_named_by_its_alt_never_its_value(runner):
    open_page(runner, "/secrets")
    facts = runner.run(runner.page.locator("#img").evaluate(FORM_FACTS_JS))
    assert "SECRET-IMG-5" not in json.dumps(facts) and facts["names"] == ["Save profile"]
    el = by_dom_id(runner, "img")
    assert "SECRET-IMG-5" not in json.dumps(runner._action(el.id, el, "Save").texts())
    assert "SECRET-IMG-5" not in json.dumps(el.__dict__)


def test_no_editable_text_reaches_the_task_folder():
    @contextmanager
    def client(tor=False):
        with httpx.Client(transport=httpx.MockTransport(handler)) as c:
            yield c
    summaries: list[str] = []
    script = [[call("browser_open", url="https://r.test/secrets")],
              lambda m: [call("browser_click", element_id=eid(m, '"Show note"'))],
              [call("browser_open", url="https://r.test/secrets")],
              lambda m: [call("click_submit", element_id=eid(m, '"Save profile"'), action_summary="Save the profile")],
              [call("vision_key", key="enter")],
              [call("finish", report="[done]")], [call("finish", report="[done]")]]
    rec = Scout(TaskRecord.create("Use the site.", tor=False), llm=Fake(script), client_factory=client,
                browser_profile="local-test", browser_setup=routes,
                ask_approval=lambda s: summaries.append(s) or False, approvals=ApprovalPolicy.from_env("ask"),
                verify=False, model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None)).run()
    stored = "".join(p.read_text(errors="replace") for p in rec.dir.rglob("*") if p.is_file())
    assert rec.state["approvals"] and summaries
    no_secret(stored, summaries)


# -- S7: a mode another process set meanwhile is never overwritten -------------------------------------------------

def test_resume_checks_the_flags_again_against_the_record_on_disk(stub_scout, monkeypatch, capsys):  # noqa: F811
    rec = paused_task(approvals=None)                    # an older record without a mode

    def meanwhile():                                     # another process runs the task and fixes its mode: deny
        other = TaskRecord.load(rec.id)
        other.approvals = "deny"
        other.save()
    monkeypatch.setattr(scout.cli, "startup_check", meanwhile)
    assert scout.cli.main(["resume", rec.id, "--approvals", "ask"]) == 2
    assert "conflicts" in capsys.readouterr().err and not stub_scout.made
    assert TaskRecord.load(rec.id).approvals == "deny"


def test_resume_takes_the_mode_another_process_set(stub_scout, monkeypatch):  # noqa: F811
    monkeypatch.setenv("SCOUT_APPROVALS", "auto")
    rec = paused_task(approvals=None)

    def meanwhile():
        other = TaskRecord.load(rec.id)
        other.approvals = "ask"
        other.save()
    monkeypatch.setattr(scout.cli, "startup_check", meanwhile)
    assert scout.cli.main(["resume", rec.id]) == 0
    assert stub_scout.made[0]["approvals"].mode == "ask" and TaskRecord.load(rec.id).approvals == "ask"


# -- W1: a bare document number or document upload is no identity page ----------------------------------------------

@pytest.mark.parametrize("facts, kinds", [
    ({"controls": [ctl("Document number")], "frames": []}, (False, False)),
    ({"controls": [ctl("Número de documento")], "frames": []}, (False, False)),
    ({"controls": [ctl("Documentnummer")], "frames": []}, (False, False)),
    ({"controls": [ctl("Upload document", type_="file")], "frames": []}, (False, False)),
    ({"controls": [ctl("Scan of the document", type_="file")], "frames": []}, (False, False)),
    ({"controls": [ctl("Upload your passport", type_="file")], "frames": []}, (False, True)),
    ({"controls": [ctl("Photo of your identity card", type_="file")], "frames": []}, (False, True)),
    ({"controls": [ctl("Proof of identity", type_="file")], "frames": []}, (False, True)),
    ({"controls": [ctl("Ausweis hochladen", type_="file")], "frames": []}, (False, True)),
    ({"controls": [ctl("Foto del pasaporte", type_="file")], "frames": []}, (False, True)),
    ({"controls": [ctl("ID document number")], "frames": []}, (False, True)),
    ({"controls": [ctl("Documento de identidad")], "frames": []}, (False, True)),
    # a bare "document" still pairs with a birth date
    ({"controls": [ctl("Date of birth"), ctl("Document type")], "frames": []}, (False, True)),
])
def test_identity_pages_need_an_identity_word(facts, kinds):
    assert page_kinds(facts) == kinds


def test_a_patent_search_by_document_number_changes_nothing(runner):
    open_page(runner, "/patent")
    el = by_dom_id(runner, "go")
    a = runner._action(el.id, el, "Search")
    assert a.page_identity is False and classify(a).name == "no-change"
    asked = []
    out = runner.call("click_submit", {"element_id": el.id, "action_summary": "Search"}, approve=gate("ask", asked))
    assert out["decision"] == "approved" and not asked


@pytest.mark.parametrize("path, identity", [("/upload-doc", False), ("/upload-passport", True)])
def test_an_upload_is_an_identity_upload_only_with_an_identity_word(runner, path, identity):
    open_page(runner, path)
    el = by_dom_id(runner, "go")
    assert runner._action(el.id, el, "Send").page_identity is identity


# -- W2: "order" in a query string sorts ----------------------------------------------------------------------------

@pytest.mark.parametrize("url", ["https://bank.test/s?q=a&order=asc", "https://bank.test/s?orderby=date",
                                 "https://bank.test/s?orderBy=date", "https://bank.test/s?sort_order=desc",
                                 "https://bank.test/s?sort=order"])
def test_order_in_a_query_string_changes_nothing(url):
    assert classify(lookup(url)).name == "no-change"


@pytest.mark.parametrize("url", ["https://bank.test/order?q=a", "https://bank.test/orders/order",
                                 "https://bank.test/s?step=place_order"])
def test_order_in_the_path_or_placing_an_order_still_changes_something(url):
    assert classify(lookup(url)).name == "irreversible"


# -- orchestrator: a sort control named "order" is no payment --------------------------------------------------------

@pytest.mark.parametrize("field_names", [("order",), ("orderby",), ("sort_order",), ("orders",), ("Order", "order")])
def test_a_sort_field_named_order_does_not_make_a_search_a_payment(field_names):
    from scout.approvals import Action, FormFacts, classify
    form = FormFacts(method="get", search=True, input_types=("search", "select-one", "submit"), names=("/search",),
                     fields=("q", *field_names), scripted=False, submitter=True,
                     action_url="https://example.org/search")
    a = Action("Search for hydrogen", "https://example.org/search", names=("Search",), form=form)
    assert classify(a).name == "no-change"


@pytest.mark.parametrize("names,fields", [(("Place order",), ("qty",)), (("Continue",), ("place your order",)),
                                          (("Order now",), ()), (("Continue",), ("cc-number",))])
def test_order_with_a_committing_verb_is_still_a_payment(names, fields):
    from scout.approvals import Action, FormFacts, classify
    form = FormFacts(method="post", input_types=("text", "submit"), names=("/cart",), fields=fields, scripted=False,
                     submitter=True, action_url="https://shop.example/cart")
    assert classify(Action("Continue", "https://shop.example/cart", names=names, form=form)).name == "payment"


def test_the_form_action_naming_an_order_still_counts():
    from scout.approvals import Action, FormFacts, classify
    form = FormFacts(method="post", input_types=("submit",), names=("/order",), fields=("qty",), scripted=False,
                     submitter=True, action_url="https://shop.example/order")
    assert classify(Action("Continue", "https://shop.example/cart", names=("Continue",), form=form)).name == "payment"
