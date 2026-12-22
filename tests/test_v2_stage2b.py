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
                       fields=("q",), scripted=False)
POST_FORM = FormFacts(method="post", search=False, input_types=("submit",), names=("/account/delete",),
                      scripted=False)
ACTIONS = {
    "payment": Action("Place order", "https://shop.example/cart", names=("Place order",), form=POST_FORM),
    "identity": Action("Upload your passport", "https://bank.example/kyc", names=("Upload",), form=POST_FORM),
    "sign-in": Action("Sign in to example.org", "https://example.org/login", kind="sign-in"),
    "no-change": Action("Search for hydrogen", "https://example.org/", names=("Search",), form=GET_SEARCH),
    "irreversible": Action("Delete the account", "https://example.org/account", names=("Delete account",),
                           form=POST_FORM),
}
# class -> mode -> (approved, the person asked)
EXPECTED = {
    "payment": {"auto": (True, True), "ask": (True, True), "deny": (False, False)},
    "identity": {"auto": (True, True), "ask": (True, True), "deny": (False, False)},
    "sign-in": {"auto": (True, False), "ask": (True, False), "deny": (True, False)},
    "no-change": {"auto": (True, False), "ask": (True, False), "deny": (True, False)},
    "irreversible": {"auto": (True, False), "ask": (True, True), "deny": (False, False)},
}


def test_the_table_has_every_class_in_order():
    assert [c.name for c in ACTION_CLASSES] == ["payment", "identity", "sign-in", "no-change", "irreversible"]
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


def test_a_search_form_that_posts_still_changes_nothing():
    a = Action("Search the catalogue", names=("Search",),
               form=FormFacts(method="post", search=True, input_types=("search",), scripted=False))
    assert classify(a).name == "no-change"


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
    search = Action('Click "Search" on https://shop.example/checkout/pay', names=("Search",), form=GET_SEARCH)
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
