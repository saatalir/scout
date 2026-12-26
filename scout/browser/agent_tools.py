"""Phase 2 B2-B4: browser tools for the agent, with resilience and the human gates enforced in code.

The agent loop is synchronous; Playwright is async. BrowserRunner keeps one
browser session (the task's profile: the Tor profile when the task's Tor choice
is on) open on its own event-loop thread for the whole task and runs each tool
call there.

Gates (B4), enforced here, never left to the prompt:
- `click_submit` is the only way to submit a form or press an irreversible
  button. It always goes through the approval gate first (logged as its own
  request_approval step), telling it the element's names and its form's facts
  (scout/approvals.py decides: a GET search needs no approval, a payment always
  asks the person); `browser_click` refuses submit-like elements and points to it,
  and sends any other click that speaks of paying or of an identity document,
  or any click but a pure field interaction on a payment or identity page (R0),
  through the same gate (`approvals.needs_person`); so does `browser_download`.
- `browser_type` refuses password fields: a site in the vault signs in with `sign_in` (scout/signin.py: Scout's
  code fills it, the model never sees it); any other sign-in goes to the human. Every screenshot masks password,
  one-time-code and sign_in-filled fields (`secret_masks`).
Resilience (B3): navigation is retried on timeouts and network errors; after a
click the page is re-read; a stale or unknown element id gets a clear "re-read
the page" error rather than a crash. A link or script that opens a new tab or
popup is followed (browser_back returns to the opener). JavaScript dialogs are
answered safely: alerts acknowledged, confirms and prompts declined, except
during an approved click_submit, whose confirmation dialog is accepted.

Downloads (B2): browser_download clicks an element and catches the browser's
own download, so a signed-in session's files can be fetched. A remote browser
saves it in a folder on its own host (set over CDP), and Scout copies it back
over SSH; it passes the same checks as download_file. A URL is
never fetched by Playwright's request API: that would leave from this machine,
not the browser's network (and not through Tor).
"""

from __future__ import annotations

import asyncio
import itertools
import os
import re
import threading
import time
from contextlib import AsyncExitStack
from contextvars import Context, copy_context
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

from playwright.async_api import Error as PWError
from playwright.async_api import TimeoutError as PWTimeout

from .. import api_recipes, input_guard
from ..approvals import Action, FormFacts, needs_person, page_action, passive
from ..tools import web
from . import api_capture, hosts
from .config import BrowserConfig, load_browser_config
from .page import PageView, locator_for, snapshot
from .session import open_browser

SUBMIT_WORDS = re.compile(
    r"\b(submit|send|pay|purchase|buy|checkout|check out|confirm|apply|sign up|register|delete|remove|"
    # "order", but not a sort control: "Order: newest", "order by", "sort order", "change the order"
    r"(?<!change the )(?<!change )(?<!sort )(?<!sorting )(?<!reverse )(?<!ascending )(?<!descending )"
    r"order(?!\s*(?:by\b|(?:[:(-]\s*)(?:best matches(?:\. change the order)?|most cited|newest|oldest|"
    r"relevance|date|ascending|descending|asc|desc)\)?\s*$))|"
    r"publish|post|book|reserve|subscribe|place order|transfer|accept terms)\b", re.I)
NAV_TIMEOUT_MS = 45000
DOWNLOAD_WAIT_S = 60          # a download can take a while to start (generated reports)
DOWNLOAD_DONE_S = 150         # and to finish
NO_SAFE_CHOICE = ("A consent banner is open and offers no reject or necessary-only choice Scout may click (for "
                  "example accept-or-subscribe). Do not accept it for the user: get the content another way "
                  "(fetch_page, another source) or hand_to_human.")
CONSENT_WAIT_S = 3.0          # after browser_open: how long to wait for a consent banner to be injected
                              # (SCOUT_CONSENT_WAIT overrides; the offline tests set 0)
# S4: what the approval gate is told about an element, its form and its page, read from the live page just before
# the gate. Names and labels only: no field's value is ever read (a button's own caption is the one value read: input
# types submit, button, reset, image). Attributes are read with getAttribute and the form's properties through the
# prototypes, so a control named "method", "action", "elements", "getAttribute" or "onsubmit" cannot stand in for
# them. FORM_JS is shared by FORM_FACTS_JS (the browser tools) and AT_POINT_JS (vision): `formFacts(el)`,
# `pageFacts()` (R0: every control of the document by its own names, every frame's host; approvals.page_kinds
# decides), `elScripted(el)` (the element carries its own script) and `ownNames(el)`.
FORM_JS = r"""
const _attr = (n, a) => Element.prototype.getAttribute.call(n, a);
const _has = (n, a) => Element.prototype.hasAttribute.call(n, a);
const _text = (s) => ((s || '') + '').replace(/\s+/g, ' ').trim();
const _inputType = (n) => (_attr(n, 'type') || '').trim().toLowerCase();
const _buttonInput = (n) => n.tagName === 'INPUT' && ['submit', 'button', 'reset', 'image'].includes(_inputType(n));
// A field whose content is typed or chosen: its value (and a text area's or an editable area's text) is never read.
const _isField = (n) => (n.tagName === 'INPUT' && !_buttonInput(n)) || ['TEXTAREA', 'SELECT'].includes(n.tagName) ||
                        !!n.isContentEditable;
// The visible text of an element (a label, a button, the target of aria-labelledby) from its own text nodes, never
// from inside a field: an input, a text area, a select or an editable area is skipped with all it holds (S5).
const _ownText = (root) => {
  const out = [];
  const walk = (n) => {
    for (const c of n.childNodes) {
      if (c.nodeType === Node.TEXT_NODE) { out.push(c.nodeValue); continue; }
      if (c.nodeType !== Node.ELEMENT_NODE) continue;
      if (['INPUT', 'TEXTAREA', 'SELECT', 'SCRIPT', 'STYLE', 'TEMPLATE'].includes(c.tagName) || c.isContentEditable) continue;
      let display = 'inline';
      try { display = getComputedStyle(c).display || 'inline'; } catch (e) {}
      if (display === 'none') continue;
      const block = !display.startsWith('inline');
      if (block) out.push(' ');
      walk(c);
      if (block) out.push(' ');
    }
  };
  if (root && !_isField(root)) walk(root);
  return _text(out.join(''));
};
// aria-labelledby ids are looked up in the element's own root (its shadow root or its frame's document); a field
// among the targets is skipped, and a target's text never comes from a field inside it (S3, S5).
const _byIds = (n) => {
  let root = null;
  try { root = n.getRootNode ? n.getRootNode() : null; } catch (e) { root = null; }
  const get = (id) => (root && typeof root.getElementById === 'function') ? root.getElementById(id) :
                      document.getElementById(id);
  return (_attr(n, 'aria-labelledby') || '').split(/\s+/).filter(Boolean)
         .map(get).filter(x => x && !_isField(x)).map(_ownText);
};
// Every name an element goes by: aria-label, aria-labelledby, title, alt, a button's caption (input submit, button,
// reset; an image button by its alt), the text and the pictures' alt of anything that is not a field. Never a
// field's value.
const ownNames = (n) => {
  const names = [_attr(n, 'aria-label'), ..._byIds(n), _attr(n, 'title'), _attr(n, 'alt')];
  if (n.tagName === 'INPUT' && ['submit', 'button', 'reset'].includes(_inputType(n))) names.push(_attr(n, 'value'));
  else if (!_isField(n) && !_buttonInput(n)) {
    names.push(_ownText(n));
    names.push(...[...Element.prototype.querySelectorAll.call(n, 'img[alt]')].map(i => _attr(i, 'alt')));
  }
  return [...new Set(names.map(_text).filter(Boolean))];
};
// Handlers, read through the prototype's property getters: an inline attribute sets them too, and a control named
// "onclick" cannot hide them.
const _HANDLERS = ['onclick', 'onchange', 'oninput', 'onmousedown', 'onmouseup', 'onpointerdown', 'onpointerup',
                   'onkeydown', 'onkeyup', 'onkeypress'];
const _handler = (n, h) => {
  const d = Object.getOwnPropertyDescriptor(HTMLElement.prototype, h);
  try { return !!(d && d.get && d.get.call(n)); } catch (e) { return true; }
};
const _htmx = (n) => [...Element.prototype.getAttributeNames.call(n)].some(a => /^(data-)?hx-/.test(a));
// The element carries its own script: a handler on it or on an ancestor up to its form (a form that submits on
// change), or htmx attributes. Listeners added with addEventListener cannot be seen; the page facts cover those
// pages that matter most (R0).
const elScripted = (el) => {
  let n = el;
  while (n && n !== document.body && n !== document.documentElement) {
    if (_HANDLERS.some(h => _handler(n, h)) || _htmx(n)) return true;
    if (n.tagName === 'FORM') break;
    n = n.parentElement;
  }
  return false;
};
// R0: every control of the document (all forms, outside forms too, open shadow roots and same-origin frames), by
// its own names, deduplicated, no cap; and the host of every frame. Never a value.
const pageFacts = () => {
  const controls = [], frames = [], seen = new Set();
  const visit = (root, depth) => {
    for (const c of root.querySelectorAll('input, select, textarea, [contenteditable]:not([contenteditable=false])')) {
      const type = c.tagName === 'INPUT' ? (_attr(c, 'type') || 'text').trim().toLowerCase() : c.tagName.toLowerCase();
      if (['hidden', 'submit', 'button', 'reset', 'image'].includes(type)) continue;
      const labels = c.labels ? [...c.labels].map(_ownText) : [];
      const names = [...new Set([...labels, _attr(c, 'name'), _attr(c, 'id'), _attr(c, 'placeholder'),
                                 _attr(c, 'aria-label'), ..._byIds(c), _attr(c, 'title')]
                                .map(x => _text(x).slice(0, 200)).filter(Boolean))];
      const autocomplete = _text(_attr(c, 'autocomplete')).toLowerCase();
      const key = type + '|' + autocomplete + '|' + names.join('|');
      if (seen.has(key)) continue;
      seen.add(key);
      controls.push({type, autocomplete, names});
    }
    for (const f of root.querySelectorAll('iframe, frame')) {
      try { frames.push(new URL(_attr(f, 'src') || '', root.baseURI || document.baseURI).hostname); } catch (e) {}
      if (depth < 3) { try { if (f.contentDocument) visit(f.contentDocument, depth + 1); } catch (e) {} }
    }
    for (const n of root.querySelectorAll('*')) { if (n.shadowRoot) visit(n.shadowRoot, depth); }
  };
  try { visit(document, 0); } catch (e) { return null; }
  return {controls, frames: [...new Set(frames.filter(Boolean))]};
};
const _formOf = (el) => {
  const f = ('form' in el && el.form instanceof HTMLFormElement) ? el.form : null;
  return f || Element.prototype.closest.call(el, 'form');
};
const formFacts = (el) => {
  const form = _formOf(el);
  if (!form) return null;
  const tag = el.tagName.toLowerCase();
  const typeAttr = (_attr(el, 'type') || '').toLowerCase();
  const submitter = (tag === 'button' && (typeAttr === '' || typeAttr === 'submit') && !_has(el, 'disabled')) ||
                    (tag === 'input' && ['submit', 'image'].includes(typeAttr));
  const pick = (a) => (submitter && _has(el, 'form' + a)) ? _attr(el, 'form' + a) : (_has(form, a) ? _attr(form, a) : null);
  const methodAttr = pick('method');
  const method = methodAttr === null ? null : methodAttr.trim().toLowerCase();
  const actionAttr = pick('action');
  let actionUrl = document.URL;
  if (actionAttr !== null && actionAttr.trim() !== '') {
    try { actionUrl = new URL(actionAttr.trim(), document.baseURI).href; } catch (e) { actionUrl = null; }
  }
  const scriptAttrs = ['onsubmit', 'onclick', 'hx-post', 'hx-put', 'hx-patch', 'hx-delete', 'data-hx-post',
                       'data-hx-put', 'data-hx-patch', 'data-hx-delete'];
  const scripted = scriptAttrs.some(a => _has(form, a) || _has(el, a)) ||
                   ['onsubmit', 'onclick'].some(h => _handler(form, h) || _handler(el, h)) ||
                   /^\s*javascript:/i.test(actionAttr || '') || actionUrl === null ||
                   (actionUrl || '').toLowerCase().startsWith('javascript:');
  const qsa = (sel) => [...Element.prototype.querySelectorAll.call(form, sel)];
  const names = [_attr(form, 'aria-label'), _attr(form, 'name'), _attr(form, 'id'), _attr(form, 'title'),
                 actionAttr, ..._byIds(form)].map(_text).filter(Boolean);
  const controls = [...Object.getOwnPropertyDescriptor(HTMLFormElement.prototype, 'elements').get.call(form)];
  const fields = [];
  const types = [];
  for (const c of controls) {
    const ctag = c.tagName.toLowerCase();
    types.push(ctag === 'input' ? ((_attr(c, 'type') || 'text').trim().toLowerCase()) :
               ctag === 'button' ? 'button-' + ((_attr(c, 'type') || 'submit').trim().toLowerCase()) : ctag);
    const labels = c.labels ? [...c.labels].map(_ownText) : [];
    fields.push(...labels, _text(_attr(c, 'name')), _text(_attr(c, 'id')), _text(_attr(c, 'placeholder')),
                _text(_attr(c, 'autocomplete')), _text(_attr(c, 'aria-label')));
  }
  if (qsa('[contenteditable]:not([contenteditable=false])').length) types.push('contenteditable');
  const search = (_attr(form, 'role') || '') === 'search' || !!Element.prototype.closest.call(form, '[role=search], search') ||
                 qsa('input[type=search]').length > 0;
  return {method, search, submitter, action_url: actionUrl, scripted, input_types: types, names,
          fields: [...new Set(fields.filter(Boolean))]};
};
"""
FORM_FACTS_JS = "(el) => {" + FORM_JS + r"""
  return {names: ownNames(el), form: formFacts(el), scripted: elScripted(el), page: pageFacts()};
}
"""
# S3: what every screenshot masks (Playwright `mask=`): password fields, one-time-code fields (by autocomplete, and by
# the names sites give them), sign-in user-name fields (autocomplete=username), and every field sign_in filled (`data-scout-secret`), in every frame. A property of the
# screenshot functions (browser_screenshot, the vision screen), not of sign_in: a later screenshot of the page is
# masked too. Masking more than needed costs nothing; masking less would leak.
SECRET_FIELDS = ", ".join((
    "input[type=password i]", "[data-scout-secret]", "input[autocomplete~='one-time-code' i]",
    "input[autocomplete~='current-password' i]", "input[autocomplete~='new-password' i]",
    "input[autocomplete~='username' i]",
    *(f"input[{a}*='{w}' i]" for a in ("name", "id") for w in ("otp", "totp", "2fa", "mfa", "one-time", "onetime",
                                                               "passcode", "password")),
))


# On a sign-in page (a password field in any frame, or a page of a site sign_in used in this task) a screenshot also
# masks e-mail fields and fields whose name, id or autocomplete says user, login, email, otp, code, 2fa or verif: a
# site may show the user name or a code again in a field of its own. Only there, so ordinary pages (a search box
# named "q", a promo code on a shop page) are shown as they are.
WIDE_SECRET_FIELDS = ", ".join((
    "input[type=email i]",
    *(f"input[{a}*='{w}' i]" for a in ("name", "id", "autocomplete")
      for w in ("user", "login", "email", "otp", "code", "2fa", "verif")),
))


def is_secret_page(url: str | None, domains: Any) -> bool:
    """S3: the page belongs to one of the domains sign_in used in this task (sitematch's rule)."""
    from .. import sitematch
    return bool(url) and any(sitematch.url_matches(url, d) for d in domains or ())


async def has_password_field(page: Any) -> bool:
    try:
        frames = list(page.frames)
    except Exception:  # noqa: BLE001
        frames = [page.main_frame]
    for f in frames:
        try:
            if await f.locator("input[type=password i]").count():
                return True
        except Exception:  # noqa: BLE001 - a frame that went away
            continue
    return False


def secret_masks(page: Any, wide: bool = False) -> list:
    """S3: a locator of the secret fields in every frame of the page, for `screenshot(mask=…)`; `wide`: a sign-in
    page (WIDE_SECRET_FIELDS too)."""
    sel = SECRET_FIELDS + (", " + WIDE_SECRET_FIELDS if wide else "")
    out = []
    try:
        frames = list(page.frames)
    except Exception:  # noqa: BLE001 - a page that went away: the main frame only
        frames = [page.main_frame]
    for f in frames:
        try:
            out.append(f.locator(sel))
        except Exception:  # noqa: BLE001
            continue
    return out


async def masked_screenshot(page: Any, domains: Any = (), **kw: Any) -> bytes:
    """Every screenshot of a browser page: with the secret fields masked (SECRET_FIELDS; on a sign-in page, the
    domains sign_in used or a page with a password field, WIDE_SECRET_FIELDS too)."""
    wide = is_secret_page(getattr(page, "url", None), domains) or await has_password_field(page)
    return await page.screenshot(mask=secret_masks(page, wide), **kw)


REMOTE_DOWNLOADS = "/tmp/scout-downloads"     # on the VM; one folder per profile, emptied after each copy
MAX_DOWNLOAD_BYTES = 200_000_000


def _tool(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties,
                       "required": list(properties) if required is None else required}}}


BROWSER_TOOLS = [
    _tool("browser_open", "Tier 3. Open a URL in the real browser and return the page: its interactive elements "
          "(with ids like e7), main text and forms. Use when fetch_page is not enough (forms, logins, JavaScript).",
          {"url": {"type": "string"}}),
    _tool("browser_read", "Re-read the current browser page (after it changed).", {}, []),
    _tool("browser_click", "Click an element by id (links, tabs, buttons that do not submit or commit anything).",
          {"element_id": {"type": "string"}}),
    _tool("browser_type", "Type text into an input by id (replaces its content). Never for passwords.",
          {"element_id": {"type": "string"}, "text": {"type": "string"}}),
    _tool("browser_select", "Choose an option in a dropdown by id and the option's visible text.",
          {"element_id": {"type": "string"}, "option": {"type": "string"}}),
    _tool("browser_scroll", "Scroll the page to reveal more elements.",
          {"direction": {"type": "string", "enum": ["down", "up"]}}, []),
    _tool("click_submit", "Submit a form or press a button that commits something (submit, send, pay, order, "
          "apply, delete…). Scout asks the human for approval first; if denied, nothing is clicked.",
          {"element_id": {"type": "string"},
           "action_summary": {"type": "string", "description": "What will happen, for the human to approve."}}),
    _tool("browser_download", "Click a download link or button by id and keep the file the browser downloads "
          "(works in a signed-in session). The file is verified like download_file; pass its path to "
          "save_to_library. For a plain public URL use download_file instead.",
          {"element_id": {"type": "string"},
           "expected_kind": {"type": "string", "enum": ["pdf", "zip", "csv", "json", "any"]},
           "expected_title": {"type": "string", "description": "For a PDF: its title, to check it is the right file."},
           "filename": {"type": "string"}}, ["element_id"]),
    _tool("browser_back", "Go back: to the previous page, or close a tab or popup the browser opened and return "
          "to the page that opened it.", {}, []),
    _tool("browser_screenshot", "Save a screenshot of the current page to the task folder (for the record or the "
          "human; you cannot see images).", {}, []),
]
BROWSER_TOOL_NAMES = {t["function"]["name"] for t in BROWSER_TOOLS}


FIELD_INPUTS = ("submit", "button", "image", "reset")      # input types that are buttons, not fields
# Roles of custom fields. Not "switch" or "option": those toggle or choose through the page's own script, so they
# are judged like buttons (R9).
FIELD_ROLES = ("checkbox", "radio", "textbox", "combobox", "listbox", "slider", "spinbutton", "searchbox",
               "menuitemcheckbox", "menuitemradio")


def is_field(tag: str | None, type_: str | None, role: str | None = None) -> bool:
    """A form field (checkbox, radio, text box, dropdown…): clicking it commits nothing by itself."""
    tag, type_ = (tag or "").lower(), (type_ or "").lower()
    if tag in ("select", "textarea", "option"):
        return True
    if tag == "input":
        return type_ not in FIELD_INPUTS
    return (role or "").lower() in FIELD_ROLES


def frame_hosts(page: Any) -> list[str]:
    """S2: the host of every frame of the page but the page itself, at any depth and at the URL each is on now (after
    redirects), as the browser knows them: what the page's own JS cannot see (a cross-origin frame's own frames, a
    frame whose src redirected to a payment provider)."""
    hosts: list[str] = []
    try:
        main, frames = page.main_frame, list(page.frames)
    except Exception:  # noqa: BLE001 - a page that went away: no frames known
        return hosts
    for f in frames:
        if f is main:
            continue
        try:
            host = urlparse(f.url or "").hostname
        except (ValueError, PWError):
            host = None
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def with_frames(facts: Any, page: Any) -> dict:
    """S2: the facts the page's JS read, with the browser's own frame list merged into `page.frames` (a `page` entry
    made when the JS gave none)."""
    out = dict(facts) if isinstance(facts, dict) else {}
    pf = dict(out["page"]) if isinstance(out.get("page"), dict) else {}
    seen = [str(h) for h in pf.get("frames") or [] if h] if isinstance(pf.get("frames"), list) else []
    pf["frames"] = list(dict.fromkeys([*seen, *frame_hosts(page)]))
    out["page"] = pf
    return out


def form_facts(f: Any) -> FormFacts | None:
    """FormFacts from what FORM_JS read (None when there is no form or it could not be read). A fact the page did
    not give stays None: unknown, never a default."""
    if not isinstance(f, dict):
        return None
    types = f.get("input_types")
    return FormFacts(method=f.get("method"), search=f.get("search"),
                     input_types=tuple(str(t) for t in types) if isinstance(types, list) else None,
                     names=tuple(str(n) for n in f.get("names") or ()), fields=tuple(str(n) for n in f.get("fields") or ()),
                     scripted=f.get("scripted"), submitter=f.get("submitter"), action_url=f.get("action_url"))


@dataclass(frozen=True)
class SortSnapshot:
    page_id: int
    text: str
    captured: tuple[float, ...]


class BrowserRunner:
    """One browser session for a task, on its own event-loop thread."""

    def __init__(self, profile: str, config: BrowserConfig | None = None,
                 setup: Callable[[Any], Awaitable[None]] | None = None):
        self.profile, self.config, self.setup = profile, config, setup
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, name="scout-browser", daemon=True)
        self.thread.start()
        self.stack: AsyncExitStack | None = None
        self.session = None
        self.page = None
        self.view: PageView | None = None
        self.downloads_dir: Path | None = None      # set by the agent: the task's downloads folder
        self.screens_dir: Path | None = None
        self.scratch_dir: Path | None = None        # set by the agent: the task's scratch folder (Q4)
        self.opener: dict[Any, Any] = {}             # tab or popup -> the page that opened it
        self._popups: list[Any] = []
        self._downloads: list[Any] = []
        self._watched: set[int] = set()
        self.dialogs: list[str] = []
        self._confirm_context: Context | None = None
        self.actions: list[dict] = []                # successful actions, by element label (B5 traces)
        self.remote_dir: str | None = None           # a remote browser saves downloads here, on its own host
        self._remote: dict[str, dict] = {}           # download guid -> {url, name, state}
        self._remote_order: list[str] = []
        self._consent_tried: set[str] = set()        # page URLs where a banner was already handled (B6)
        self.on_denial: Callable[..., None] | None = None   # Q8: set by the agent; told when a gate here refuses
        self.secret_domains: tuple[str, ...] = ()    # S3: set by the agent: the domains sign_in used in this task
        self._navigation_denial: dict | None = None
        self.refused_navigation: Callable[[str], dict | None] | None = None
        self.guards: list[Any] = []                  # S3: request guards (signin.RequestGuard), for the whole task
        self._guard_ctx: Any = None                  # the context the guards' routes are on
        self._guard_routes: set[int] = set()
        self._guard_pages: dict[int, Any] = {}       # id(page or frame) -> the task attaching its CDP interception
        self._own: set[int] = set()                  # S3 (R10): Scout's own pages and those opened from them
        # V2 N11: the JSON calls of Scout's own pages (scout/api_recipes.py), in memory only; the agent sets the
        # task's scrubber, so a call carrying a secret of the task is never kept
        self.api_capture = api_recipes.Capture()
        self._pending_sort: SortSnapshot | None = None
        self.api_secrets: Any = None
        self._api_pending: set[Any] = set()
        self._api_slots = asyncio.Semaphore(api_recipes.MAX_CAPTURES)
        self._api_documents: dict[int, object] = {}
        self._api_requests: dict[Any, tuple[object, int]] = {}
        self._api_order = itertools.count()  # one start sequence across Playwright requests and CDP request ids
        self._api_observers = api_capture.Observers()
        self._api_inflight: set[Any] = set()         # script requests (xhr, fetch) not finished yet
        self._api_replayed: set[str] = set()         # URLs Scout itself called from the page (never captured)

    def _denied(self, gate: str, refused: str, url: str | None = None) -> None:
        """Q8: a gate here refused: the agent keeps a denial hint (never a value that was to be typed)."""
        if self.on_denial is not None:
            try:
                self.on_denial(gate, refused, url=url)
            except Exception:  # noqa: BLE001 - a hint never breaks a tool
                pass

    def _watch(self, page) -> None:
        """Listen for popups, dialogs and downloads on a page, and at once on every popup it opens (a link may
        open a tab that only downloads a file)."""
        if id(page) in self._watched:
            return
        self._watched.add(id(page))

        observers = self._api_observers

        def on_popup(p):
            if observers.closed:
                return
            self._own.add(id(p))                     # opened from one of Scout's pages: Scout's too (R10)
            self._popups.append((page, p))
            self._watch(p)
            observers.schedule(self, p)

        def on_close(*_):
            self._api_documents.pop(id(page), None)
            observers.removed(page)

        page.on("popup", on_popup)
        page.on("close", on_close)
        page.on("dialog", self._on_dialog)
        page.on("download", lambda d: self._downloads.append(d))
        page.on("request", lambda req: not observers.closed and self._api_navigation(page, req))

        def finished(req):
            self._api_requests.pop(req, None)
            self._api_inflight.discard(req)
        page.on("requestfinished", finished)
        page.on("requestfailed", finished)

        def on_response(resp):
            if observers.closed:
                return
            start = self._api_requests.pop(resp.request, None)
            if start is None or len(self._api_pending) >= api_recipes.MAX_CALLS_PER_PAGE:
                return

            document, order = start

            async def capture():
                async with self._api_slots:
                    if self._api_documents.get(id(page)) is document:
                        await self._api_response(page, resp, document, order)
            self._api_schedule(capture())
        page.on("response", on_response)

    # -- V2 N11: the JSON calls of Scout's own pages ------------------------------------------------------------
    def _api_schedule(self, capture: Awaitable) -> None:
        fut = asyncio.ensure_future(capture)
        self._api_pending.add(fut)
        fut.add_done_callback(self._api_pending.discard)

    def _api_navigation(self, page: Any, req: Any) -> None:
        """A new document in a page's main frame: its captured calls start again."""
        try:
            if req.is_navigation_request() and req.frame == page.main_frame:
                self._api_documents[id(page)] = object()
                self.api_capture.reset(id(page), req.url)
            elif req.resource_type in ("xhr", "fetch"):
                self._api_requests[req] = self._api_documents.setdefault(id(page), object()), next(self._api_order)
                self._api_inflight.add(req)
        except Exception:  # noqa: BLE001 - capture never breaks the page
            pass

    async def _api_response(self, page: Any, resp: Any, document: object, order: int = 0) -> None:
        """One answer to a script's request of one of Scout's own pages (never a user's tab): kept when it is JSON,
        through api_recipes.clean_call (credentials dropped, a secret of the task: not kept)."""
        try:
            if not self._is_own(page):
                return
            req = resp.request
            if req.resource_type not in ("xhr", "fetch") or req.url in self._api_replayed:
                return                                 # not a script's call, or Scout's own replay
            ctype = resp.headers.get("content-type", "")
            if not api_recipes.JSON_TYPE.search(ctype):
                return
            length = resp.headers.get("content-length", "")
            # Playwright body() buffers the whole decoded response. Only identity responses
            # with a known wire length have an upper bound before that call.
            if not api_capture.bounded_identity(resp.headers):
                return
            if int(length) > api_recipes.MAX_RESPONSE_BYTES:
                self.api_capture.oversized(id(page))
                return
            body = await resp.body()
            headers = await req.all_headers()
            if self._api_documents.get(id(page)) is not document:
                return
            # The two event streams can arrive in batches. Compare browser start times, using the
            # local request sequence only to break ties within a batch.
            start = req.timing["startTime"]
            self.api_capture.add(id(page), page_url=page.url, method=req.method, url=req.url, headers=headers,
                                 post=req.post_data_buffer, status=resp.status, content_type=ctype, payload=body,
                                 secrets=self.api_secrets, request_order=(start, order))
        except Exception:  # noqa: BLE001 - a page that went away, a body that cannot be read: nothing kept
            pass

    @property
    def sort_pending(self) -> bool:
        return self._pending_sort is not None

    def api_calls(self, wait: float = 0.0) -> list:
        """The JSON calls the current page made so far (in memory); `wait`: at most this long for the script requests
        in flight and the captures in progress to finish first."""
        page = self.page
        if page is None:
            return []
        if wait > 0 and (self._api_inflight or self._api_pending):
            async def settle():
                end = time.monotonic() + wait
                while (self._api_inflight or any(not f.done() for f in self._api_pending)) and time.monotonic() < end:
                    await asyncio.sleep(0.05)
            try:
                self.run(settle(), timeout=wait + 5)
            except Exception:  # noqa: BLE001
                pass
        return self.api_capture.calls(id(page))

    def api_snapshot(self) -> tuple[list, PageView]:
        """For learning a recipe: the page's network allowed to go quiet (at most api_recipes.SETTLE_SECONDS), the
        captures in progress finished, then its JSON calls and a fresh view of what it shows."""
        async def go():
            page = await self._ensure()
            try:
                await page.wait_for_load_state("networkidle", timeout=api_recipes.SETTLE_SECONDS * 1000)
            except (PWTimeout, PWError):
                pass
            pending = [f for f in list(self._api_pending) if not f.done()]
            if pending:
                await asyncio.wait(pending, timeout=5)
            view = await snapshot(page, wide_secrets=is_secret_page(page.url, self.secret_domains),
                                  keep_lines=True)
            return self.api_capture.calls(id(page)), view
        return self.run(go(), timeout=60)

    def page_fetch(self, url: str, method: str, body: str | None, ctype: str | None) -> dict:
        """V2 N11: one API call from inside Scout's own current page, with the page's own fetch, on the page's own
        origin only (api_recipes.PAGE_FETCH_JS checks it again): the browser attaches the session; Scout never
        reads a cookie."""
        async def go():
            page = self.page
            if page is None or page.is_closed() or not self._is_own(page):
                return {"error": "no page of Scout's is open"}
            if api_recipes.origin_of(page.url) != api_recipes.origin_of(url):
                return {"error": "not the page's own origin"}
            self._api_replayed.add(url)
            try:
                return await page.evaluate(api_recipes.PAGE_FETCH_JS,
                                           [url, method, body, ctype, api_recipes.MAX_RESPONSE_BYTES])
            except PWError as e:
                return {"error": f"the page could not call it: {str(e).splitlines()[0][:160]}"}
        return self.run(go(), timeout=90)

    @property
    def accept_confirms(self) -> bool:
        # The dialog listener can run in the context that opened the page.
        # Only the approved click's own task and tool budgets count here.
        owner = self._confirm_context
        return owner is not None and owner.run(input_guard.problem) is None

    async def _on_dialog(self, dialog) -> None:
        kind, msg = dialog.type, (dialog.message or "")[:200]
        try:
            if kind in ("alert", "beforeunload") or (kind == "confirm" and self.accept_confirms):
                await dialog.accept()
                self.dialogs.append(f"{kind} accepted: {msg}")
            else:
                await dialog.dismiss()               # never confirm something on the agent's own initiative
                self.dialogs.append(f"{kind} declined: {msg}")
        except PWError:
            pass

    @property
    def live_view(self) -> str | None:
        return self.session.live_view if self.session is not None else None

    def run(self, coro: Awaitable[Any], timeout: float = 180) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def start(self) -> None:
        """Open a real session and a guarded tab before committing a region change."""
        self.run(self._ensure())

    async def _ensure(self):
        if self.page is None or self.page.is_closed():
            if self.session is None:
                self.stack = AsyncExitStack()
                self.session = await self.stack.enter_async_context(
                    open_browser(self.profile, self.config or load_browser_config(),
                                 **({"scratch_dir": self.scratch_dir} if self.scratch_dir else {})))
                if self.setup:
                    await self.setup(self.session.context)
                if self.session.profile.host.kind != "local":
                    await self._remote_downloads()
                if self.guards or self.refused_navigation:
                    await self._install_guards()
            self.page = await self.session.new_page()
            self._own.add(id(self.page))
            self._watch(self.page)
        await self._api_observers.observe(self, self.page)
        if self.guards or self.refused_navigation:
            if not await self._guard_page(self.page) and self.refused_navigation:
                raise ValueError("the VPN browser could not guard navigation redirects")
        return self.page

    # -- S3: the request guards, for the rest of the task, on every context and every page ----------------------
    def add_guard(self, guard: Any) -> None:
        """Keep `guard` (its `route` and `judge`) on this browser for the rest of the task: on the open context and
        each later one (site-profile switches), on every page by CDP Fetch interception (which sees redirect hops)."""
        if guard not in self.guards:
            self.guards.append(guard)
        if self.session is not None:
            self.run(self._install_guards(), timeout=30)

    async def guard_ready(self) -> bool:
        """The current page is watched by the guards (its CDP interception is on)."""
        page = await self._ensure()
        return bool(self.guards) and await self._guard_page(page)

    def _is_own(self, page: Any) -> bool:
        """Scout's own page (one it opened, or one opened from such a page during the session); never a tab the
        user had open (rule 9: their tabs are left alone)."""
        return page is not None and (id(page) in self._own
                                     or (self.session is not None and page in getattr(self.session, "_pages", ())))

    async def _guard_new_page(self, page: Any) -> None:
        """A page the context opened: guarded (CDP) when it is Scout's own or was opened from one."""
        if not self._is_own(page):
            try:
                opener = await page.opener()
            except Exception:  # noqa: BLE001
                opener = None
            if not self._is_own(opener):
                return
            self._own.add(id(page))
        await self._guard_page(page)

    async def _install_guards(self) -> None:
        """The guards' routes on the context (every request of the context; the user's tabs are only read by
        them), and the per-page CDP interception on Scout's own pages only (R10)."""
        ctx = self.session.context
        if self._guard_ctx is not ctx:
            self._guard_ctx, self._guard_routes, self._guard_pages = ctx, set(), {}
            ctx.on("page", lambda p: asyncio.ensure_future(self._guard_new_page(p)))
        for g in list(self.guards):
            if id(g) not in self._guard_routes:
                await ctx.route("**/*", g.route)
                self._guard_routes.add(id(g))
        for p in list(ctx.pages):
            if self._is_own(p):
                await self._guard_page(p)

    async def _guard_page(self, target: Any) -> bool:
        """CDP Fetch interception on a page (or an out-of-process frame), once: True when it is on."""
        key = id(target)
        if key not in self._guard_pages:
            self._guard_pages[key] = asyncio.ensure_future(self._attach_guard(target))
        try:
            return bool(await asyncio.shield(self._guard_pages[key]))
        except Exception:  # noqa: BLE001
            return False

    async def _attach_guard(self, target: Any) -> bool:
        try:
            ctx = self.session.context
            cdp = await ctx.new_cdp_session(target)
        except Exception:  # noqa: BLE001 - not Chromium, or a frame in its page's process (the page's covers it)
            return False
        cdp.on("Fetch.requestPaused", lambda ev: asyncio.ensure_future(self._paused(cdp, ev)))
        try:
            await cdp.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "requestStage": "Request"}]})
        except Exception:  # noqa: BLE001
            return False
        if hasattr(target, "route_web_socket"):   # a page: its WebSockets (not a worker's)
            try:
                await target.route_web_socket(lambda u: True, self._socket)
            except Exception:  # noqa: BLE001 - the CDP interception stays; WebSockets are then a documented limit
                pass
        if hasattr(target, "main_frame"):         # a page: its frames that run in a process of their own, too
            def on_frame(fr):
                if fr is target.main_frame:
                    return
                t = self._guard_pages.get(id(fr))
                if t is not None and t.done() and (t.cancelled() or t.exception() or not t.result()):
                    del self._guard_pages[id(fr)]          # not its own process before: try again after this move
                asyncio.ensure_future(self._guard_page(fr))
            target.on("framenavigated", on_frame)
        return True

    async def _socket(self, ws: Any) -> None:
        """A WebSocket a guarded page opens: closed when its URL carries a secret (raw or decoded) to a host off
        the entry's domains; otherwise connected, by the page itself (Playwright's in-page WebSocket: it leaves from
        the browser, never from this machine). What is sent over an open socket is not read."""
        try:
            block = any(g.judge_socket(ws.url) for g in list(self.guards))
        except Exception:  # noqa: BLE001
            block = True
        try:
            if block:
                await ws.close(code=1008, reason="blocked by Scout")
            else:
                ws.connect_to_server()
        except Exception:  # noqa: BLE001 - the page went away
            pass

    def _off_guards(self, url: str) -> bool:
        """The URL is off the domains of a guard, or on one it excludes (or cannot be checked)."""
        try:
            return any(g.off_site(url) for g in list(self.guards))     # an excluded subdomain too (S5)
        except Exception:  # noqa: BLE001
            return True

    async def _paused(self, cdp: Any, ev: dict) -> None:
        """One request paused by the CDP interception: every guard judges it; aborted, or let go on. When judging
        fails, a request off a guard's domains is aborted (fail closed); one on them goes on (R9)."""
        from ..signin import cdp_request_body
        req = ev.get("request") or {}
        url = ""
        try:
            url = str(req.get("url") or "")
            body = cdp_request_body(req)
            abort = any(g.judge(url, req.get("headers") or {}, body) for g in list(self.guards))
        except Exception:  # noqa: BLE001
            abort = self._off_guards(url)
        if ev.get("resourceType") == "Document" and self.refused_navigation:
            try:
                denied = self.refused_navigation(url)
                if denied:
                    self._navigation_denial = denied
                    abort = True
            except Exception:
                abort = True
        try:
            if abort:
                await cdp.send("Fetch.failRequest", {"requestId": ev["requestId"], "errorReason": "BlockedByClient"})
            else:
                await cdp.send("Fetch.continueRequest", {"requestId": ev["requestId"]})
        except Exception:  # noqa: BLE001 - the page went away
            pass

    async def _remote_downloads(self) -> None:
        """Attached over CDP, Playwright would tell a remote browser to save downloads in a folder of *this*
        machine, which does not exist there (the download is canceled). So the browser saves them in a folder on
        its own host, and the file is copied back over SSH: it still came through the browser's network (and Tor)."""
        profile = self.session.profile
        self.remote_dir = f"{REMOTE_DOWNLOADS}/{profile.name}"
        await hosts.ssh_run(profile, ["mkdir", "-p", "-m", "700", self.remote_dir], timeout=30)
        cdp = await self.session.browser.new_browser_cdp_session()
        await cdp.send("Browser.setDownloadBehavior", {"behavior": "allowAndName", "downloadPath": self.remote_dir,
                                                       "eventsEnabled": True})

        def begin(e):
            self._remote[e["guid"]] = {"url": e.get("url", ""), "name": e.get("suggestedFilename") or "download",
                                       "state": "inProgress"}
            self._remote_order.append(e["guid"])

        def progress(e):
            if e.get("guid") in self._remote:
                self._remote[e["guid"]]["state"] = e.get("state", "inProgress")
        cdp.on("Browser.downloadWillBegin", begin)
        cdp.on("Browser.downloadProgress", progress)
        self._cdp = cdp

    async def _fetch_remote(self, guid: str) -> tuple[bytes, str, str] | dict:
        """Wait for a remote download to finish, copy it back over SSH and delete it on the host."""
        info = self._remote[guid]
        t0 = time.monotonic()
        while info["state"] == "inProgress" and time.monotonic() - t0 < DOWNLOAD_DONE_S:
            await asyncio.sleep(0.25)
        if info["state"] != "completed":
            return {"error": f"the download did not complete ({info['state']})"}
        if not re.fullmatch(r"[A-Za-z0-9-]+", guid):
            return {"error": "unexpected download id from the browser"}
        path = f"{self.remote_dir}/{guid}"
        profile = self.session.profile
        try:
            data = await hosts.ssh_run(profile, ["cat", "--", path], timeout=180, max_bytes=MAX_DOWNLOAD_BYTES)
        except hosts.BrowserHostError as e:
            return {"error": f"could not copy the download back from {profile.host.name}: {e}"}
        finally:
            try:
                await hosts.ssh_run(profile, ["rm", "-f", "--", path], timeout=30)
            except hosts.BrowserHostError:
                pass
        return data, info["name"], info["url"]

    async def _follow_popup(self, out: dict) -> dict:
        """B3: a click opened a new tab or popup: continue there (the opener stays open for browser_back)."""
        if not self._popups or "error" in out:
            return out
        opener, popup = self._popups.pop()
        self._popups.clear()
        if popup.is_closed():
            return out
        self.opener[popup] = opener
        self._watch(popup)
        self.page = popup
        try:
            await popup.wait_for_load_state("domcontentloaded", timeout=15000)
        except PWTimeout:
            pass
        return {"note": "The click opened a new tab or popup; this is it. browser_back returns to the previous page.",
                **await self._read()}

    async def _listing_view(self, page, before: SortSnapshot | None) -> PageView:
        """Allow delayed script requests and rendering before publishing ids. A SPA can already be networkidle."""
        end = time.monotonic() + api_recipes.SETTLE_SECONDS
        quiet, since = None, 0.0
        while time.monotonic() < end:
            calls = self.api_capture.calls(id(page))
            fresh = api_recipes.listing_calls([c for c in calls if before is None or c.at not in before.captured])
            if self._api_inflight or self._api_pending or not fresh:
                quiet = None
            elif quiet != (key := tuple(c.at for c in fresh)):
                quiet, since = key, time.monotonic()
            elif time.monotonic() - since >= 0.5:
                view = await snapshot(page, wide_secrets=is_secret_page(page.url, self.secret_domains),
                                      keep_lines=before is not None)
                flat = " ".join(view.text.split())
                if not re.search(r"\bloading\b", view.text, re.I) and (
                        before is None or (flat != before.text and api_recipes.rendered_sample(fresh, view.text))):
                    self._pending_sort = None
                    return replace(view, text=flat)
                since = time.monotonic()
            await asyncio.sleep(0.1)
        return await snapshot(page, wide_secrets=is_secret_page(page.url, self.secret_domains))

    async def _read(self, opened: bool = False, sort_before: SortSnapshot | None = None) -> dict:
        page = await self._ensure()
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=10000)
        except PWTimeout:
            pass
        self.view = await snapshot(page, wide_secrets=is_secret_page(page.url, self.secret_domains))
        if opened and not self.view.cookie_banner:
            from . import consent
            t0 = time.monotonic()                      # consent banners are often injected after the page loads
            wait = float(os.environ.get("SCOUT_CONSENT_WAIT", CONSENT_WAIT_S))
            while time.monotonic() - t0 < wait and not await consent.banner_present(page):
                await asyncio.sleep(0.5)
            self.view = await snapshot(page, wide_secrets=is_secret_page(page.url, self.secret_domains))
        dynamic = opened and (self._api_inflight or self._api_pending or self.api_capture.calls(id(page))
                              or any(e.sort_control for e in self.view.elements)
                              or re.search(r"\bloading\b", self.view.text, re.I))
        if opened or (self._pending_sort and self._pending_sort.page_id != id(page)):
            self._pending_sort = None
        if sort_before is not None:
            self._pending_sort = sort_before
        if self._pending_sort is not None or dynamic:
            self.view = await self._listing_view(page, self._pending_sort)
        consent_note = None
        if self.view.url not in self._consent_tried and self.view.url.startswith("http"):
            from . import consent
            if self.view.cookie_banner or await consent.banner_present(page):
                self._consent_tried.add(self.view.url)
                consent_note = await self._decline_cookies(page) or NO_SAFE_CHOICE
        out = self.view.for_model()
        if self._pending_sort:
            out = {"sort_pending": "No changed listing with a matching response yet. Use browser_read to check.",
                   **out}
        if consent_note == NO_SAFE_CHOICE:
            self._denied("cookie", f"accept the consent banner on {self.view.url}", self.view.url)
            out.pop("cookie_banner", None)
            out = {"cookie_banner": NO_SAFE_CHOICE, **out}
        elif consent_note:
            out = {"consent": consent_note, **out}
        if self.dialogs:                               # first, so it is seen (and kept in shortened summaries)
            out = {"dialogs": self.dialogs[:], **out}
            self.dialogs.clear()
        return out

    async def _decline_cookies(self, page) -> str | None:
        """B6: a cookie or consent banner is open: click its reject / necessary-only button (never accept), then
        re-read the page. Nothing safe found: the banner stays and the model is told (cookie_banner)."""
        from . import consent
        done = None
        t0 = time.monotonic()
        while True:                                    # a consent iframe's buttons can load after the frame
            try:
                done = await consent.reject_consent(page)
            except Exception:  # noqa: BLE001 - a banner problem must never break reading the page
                return None
            wait = float(os.environ.get("SCOUT_CONSENT_WAIT", CONSENT_WAIT_S))
            if done or time.monotonic() - t0 >= wait or not await consent.banner_present(page):
                break
            await asyncio.sleep(0.75)
        if not done:
            return None
        if not done.get("closed"):                     # the click opened a second layer (manage / reject): once more
            await asyncio.sleep(1.5)
            again = await consent.reject_consent(page)
            if again:
                done = {**again, "via_settings": True}
        await asyncio.sleep(0.3)
        self.view = await snapshot(page, wide_secrets=is_secret_page(page.url, self.secret_domains))
        return (f"Declined non-essential cookies ({done.get('platform')}: \"{done.get('clicked', '')}\")"
                + ("" if done.get("closed") else "; the banner may still be open"))

    async def _goto(self, url: str) -> dict:
        page = await self._ensure()
        last: Exception | None = None
        for attempt in range(3):                      # B3: navigation retries
            try:
                self._navigation_denial = None
                input_guard.check()  # a sign-up confirmation link can itself commit the account
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                out = await self._read(opened=True)
                if resp is not None and resp.status >= 400:
                    out["http_status"] = resp.status
                return out
            except (PWTimeout, PWError) as e:
                last = e
                if self._navigation_denial:
                    return self._navigation_denial
                if "net::ERR_NAME_NOT_RESOLVED" in str(e) or "Invalid URL" in str(e):
                    break                              # permanent
                await asyncio.sleep(2 * (attempt + 1))
        return {"error": f"could not open {url}: {type(last).__name__}: {str(last).splitlines()[0][:200]}"}

    def _known(self, eid: str):
        if self.view is None:
            return None, {"error": "no page is open: use browser_open first"}
        el = self.view.element(eid)
        if el is None:
            return None, {"error": f"unknown element id {eid!r} on this page: call browser_read and use a current id"}
        return el, None

    async def _act(self, eid: str, action: Callable[[Any], Awaitable[None]]) -> dict:
        page = await self._ensure()
        loc = locator_for(page, eid)
        el = self.view.element(eid) if self.view else None
        before = None
        if el and el.sort_control:
            before = SortSnapshot(id(page), self.view.text, tuple(c.at for c in self.api_capture.calls(id(page))))
        try:
            if await loc.count() == 0:
                return {"error": f"element {eid} is no longer on the page (it changed): call browser_read"}
            input_guard.check()
            await action(loc)
        except PWTimeout:
            return {"error": f"element {eid} did not respond in time (covered or disabled?); re-read the page, "
                             "close any banner or dialog, or try another element"}
        except PWError as e:
            return {"error": f"browser error on {eid}: {str(e).splitlines()[0][:200]}"}
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=15000)
        except PWTimeout:
            pass
        if before is None:
            await asyncio.sleep(0.5)                   # let script-driven changes settle
        return await self._follow_popup(await self._read(sort_before=before))

    def _approved_act(self, eid: str, action: Callable[[Any], Awaitable[None]]) -> dict:
        owner = self._confirm_context = copy_context()
        try:
            out = self.run(self._act(eid, action))
        finally:
            if self._confirm_context is owner:
                self._confirm_context = None
        if isinstance(out, dict) and "error" not in out:
            out["decision"] = "approved"
        return out

    def is_submit_like(self, eid: str) -> bool:
        el = self.view.element(eid) if self.view else None
        if el is None:
            return False
        if el.tag in ("button",) and el.form and el.type in (None, "submit"):
            return True
        if el.tag == "input" and el.type in ("submit", "image"):
            return True
        return bool(SUBMIT_WORDS.search(el.name or ""))

    # -- tool entry points (sync) ------------------------------------------------------------------
    async def _form_facts(self, eid: str) -> dict:
        """S4: the element's names and its form's facts, from the live page; {} when they cannot be read (then the
        gate knows only the summary, and nothing counts as changing nothing)."""
        page = await self._ensure()
        loc = locator_for(page, eid)
        try:
            if await loc.count() == 0:
                return {}
            facts = await loc.first.evaluate(FORM_FACTS_JS) or {}
        except PWError:
            facts = {}
        return with_frames(facts, page)                 # S2: every frame the browser knows of

    def open_url(self) -> str | None:
        """The URL of the page open now, or None when no page is open (never the last page read: what C9 tells the
        model about a site goes only with a page the browser is on)."""
        try:
            if self.page is not None and not self.page.is_closed() and self.page.url:
                return self.page.url
        except Exception:  # noqa: BLE001 - a page that went away: none open
            pass
        return None

    def current_url(self) -> str | None:
        """The page the browser is on now (R11): the live page's URL while it is open, else the last page read."""
        try:
            if self.page is not None and not self.page.is_closed() and self.page.url:
                return self.page.url
        except Exception:  # noqa: BLE001 - a page that went away: the last page read
            pass
        return self.view.url if self.view else None

    def _facts(self, eid: str) -> dict:
        try:
            return self.run(self._form_facts(eid), timeout=20)
        except Exception:  # noqa: BLE001 - unknown facts only make the gate stricter
            return {}

    def _action(self, eid: str, el: Any, summary: str, facts: dict | None = None) -> Action:
        """What the approval gate is told: the summary, the page, every name of the element and, when they could be
        read, its form's facts and whether the page is a payment or identity page (R0)."""
        facts = self._facts(eid) if facts is None else facts
        names = tuple(dict.fromkeys(n for n in (el.name, *(facts.get("names") or [])) if n))
        action = Action(summary=summary, url=self.current_url(), names=names, form=form_facts(facts.get("form")))
        return page_action(action, facts.get("page"))

    def _gated_click(self, eid: str, el: Any, verb: str) -> tuple[Action, bool]:
        """browser_click, browser_download and browser_select: the action, and whether it must go through the gate. A payment or an
        identity action does (`needs_person`), submit-like or not. A pure field interaction (a checkbox, a radio, a
        text box, a dropdown, carrying no script of its own: R9) is judged by its own names only, not its form's or
        its page's (ticking "Mushrooms" in an order form is not a payment; "I authorise the payment" is)."""
        facts = self._facts(eid)
        action = self._action(eid, el, f'{verb} "{el.name}" on {self.current_url()}', facts)
        field = is_field(el.tag, el.type, el.role) and facts.get("scripted") is False
        return action, needs_person(passive(action) if field else action)

    def call(self, name: str, a: dict, approve: Callable[[Action], bool]) -> Any:
        el = self.view.element(str(a.get("element_id", "")).strip()) if self.view and "element_id" in a else None
        try:
            out = self._call(name, a, approve)
        except input_guard.Stopped as e:
            return {"error": str(e)}
        ok = not (isinstance(out, dict) and (out.get("error") or out.get("decision") == "denied"))
        if ok and name not in ("browser_read", "browser_screenshot", "browser_scroll"):
            self.actions.append({"tool": name, "args": dict(a), "label": el.name if el else None,
                                 "kind": (el.type or el.role) if el else None})
        return out

    def _call(self, name: str, a: dict, approve: Callable[[Action], bool]) -> Any:
        if name == "browser_open":
            return self.run(self._goto(a["url"]))
        if name == "browser_read":
            return self.run(self._read())
        if name == "browser_back":
            return self.run(self._back())
        if name == "browser_screenshot":
            return self.run(self._screenshot())
        if name == "browser_scroll":
            sign = -1 if a.get("direction") == "up" else 1
            return self.run(self._scroll(sign))
        eid = str(a.get("element_id", "")).strip()
        el, err = self._known(eid)
        if err:
            return err
        if name == "browser_click":
            if self.is_submit_like(eid):
                return {"error": f'"{el.name}" looks like it submits or commits something: use click_submit, '
                                 "which asks the human first"}
            # S4: a click that speaks of paying or of an identity document, or any click but a pure field
            # interaction on a payment or identity page (R0), goes through the gate, submit-like or not (a "Complete
            # payment" button outside any form): the person decides, in every mode.
            action, gated = self._gated_click(eid, el, "Click")
            if gated:
                if not approve(action):
                    return {"decision": "denied", "note": "The human did not approve; nothing was clicked."}
                return self._approved_act(eid, input_guard.click)
            return self.run(self._act(eid, input_guard.click))
        if name == "browser_type":
            if el.type == "password":
                self._denied("password", f'type into "{el.name or eid}" (a password field)', self.view.url)
                return {"error": "this is a password field: the agent never enters passwords. For a site in "
                                 "the vault use sign_in (Scout fills it from the vault); otherwise hand_to_human so the "
                                 "person signs in through the live view."}
            return self.run(self._act(eid, lambda loc: loc.fill(str(a.get("text", "")), timeout=input_guard.timeout_ms(15000))))
        if name == "browser_select":
            option = str(a.get("option", ""))
            if el.options and option not in el.options:
                close = [o for o in el.options if option.lower() in o.lower()]
                if len(close) == 1:
                    option = close[0]
                else:
                    return {"error": f"option {option!r} not in {el.options[:15]}"}
            # S4: choosing is a field interaction, free when the dropdown carries no script of its own; one whose
            # change runs a script (onchange, oninput, htmx: it may submit its form) is judged like a click, with
            # its form and its page. The gate is decided without the option's text (choosing "Credit card" in a
            # plain dropdown commits nothing); the person is shown it.
            action, gated = self._gated_click(eid, el, "Choose an option in")
            if gated:
                action = replace(action, summary=f'Choose "{option}" in "{el.name}" on {self.current_url()}')
                if not approve(action):
                    return {"decision": "denied", "note": "The human did not approve; nothing was chosen."}
                return self._approved_act(eid, lambda loc: loc.select_option(label=option, timeout=input_guard.timeout_ms(15000)))
            return self.run(self._act(eid, lambda loc: loc.select_option(label=option, timeout=input_guard.timeout_ms(15000))))
        if name == "browser_download":
            if self.is_submit_like(eid):
                return {"error": f'"{el.name}" looks like it submits or commits something: use click_submit'}
            # R1: the click that starts a download is a click: the same gate as browser_click ("Buy and download").
            action, gated = self._gated_click(eid, el, "Click to download")
            if gated and not approve(action):
                return {"decision": "denied", "note": "The human did not approve; nothing was clicked."}
            out = self.run(self._download(eid, a), timeout=240)
            if gated and isinstance(out, dict) and "error" not in out:
                out["decision"] = "approved"
            return out
        if name == "click_submit":
            summary = str(a.get("action_summary") or f'Click "{el.name}" on {self.current_url()}')
            if not approve(self._action(eid, el, summary)):
                return {"decision": "denied", "note": "The human did not approve; nothing was clicked."}
            return self._approved_act(eid, input_guard.click)
        raise ValueError(f"unknown browser tool {name!r}")

    async def _download(self, eid: str, a: dict) -> Any:
        """Returns a web.Download (verified or not), or an error dict."""
        page = await self._ensure()
        loc = locator_for(page, eid)
        if await loc.count() == 0:
            return {"error": f"element {eid} is no longer on the page (it changed): call browser_read"}
        before = page.url
        self._downloads.clear()
        self._remote_order.clear()
        try:
            input_guard.check()
            await input_guard.click(loc)
        except PWTimeout:
            return {"error": f"element {eid} did not respond in time (covered or disabled?); re-read the page"}
        except PWError as e:
            return {"error": f"browser error on {eid}: {str(e).splitlines()[0][:200]}"}
        t0 = time.monotonic()
        started = (lambda: self._remote_order) if self.remote_dir else (lambda: self._downloads)
        while not started() and time.monotonic() - t0 < DOWNLOAD_WAIT_S:
            await asyncio.sleep(0.25)
            opened = page.url != before or any(not p.is_closed() for _, p in self._popups)
            if opened and time.monotonic() - t0 > 5:      # a normal page opened: no download is coming
                break
        if not started():
            out = await self._follow_popup(await self._read())
            url = self.page.url if self.page else before
            hint = (f" The browser opened {url} instead; if that is the file, use download_file with that URL."
                    if url != before else "")
            return {"error": f"clicking {eid} started no download.{hint}", **out}
        self._popups.clear()                           # a tab opened only for the download is not followed
        dest = self.downloads_dir or Path(".")
        dest.mkdir(parents=True, exist_ok=True)
        if self.remote_dir:
            got = await self._fetch_remote(self._remote_order.pop(0))
            self._downloads.clear()                    # Playwright's own objects for it cannot be saved here
            if isinstance(got, dict):
                return got
            data, suggested, url = got
        else:
            dl = self._downloads.pop(0)
            tmp = (self.scratch_dir or dest) / f".browser-download-{int(time.time() * 1000)}"
            try:
                await dl.save_as(tmp)
                data = tmp.read_bytes()
            except PWError as e:
                return {"error": f"the download failed: {str(e).splitlines()[0][:200]}"}
            finally:
                tmp.unlink(missing_ok=True)
            suggested, url = dl.suggested_filename, dl.url
        kind = web.sniff_kind(data[:4096], "")
        name = web.safe_name(a.get("filename") or suggested, kind)
        return web.verify_bytes(data, url, "", name, dest, kind=kind, expected_title=a.get("expected_title"),
                                expected_kind=a.get("expected_kind"),
                                names=[n for n in (suggested, a.get("filename")) if n])    # Q5: what the names claim

    async def _back(self) -> dict:
        page = await self._ensure()
        opener = self.opener.pop(page, None)
        if opener is not None and not opener.is_closed():
            await page.close()
            self.page = opener
            await self._api_observers.observe(self, opener)
            return {"note": "Closed the tab or popup; back on the page that opened it.", **await self._read()}
        resp = await page.go_back(wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        if resp is None and page.url in ("about:blank", ""):
            return {"error": "there is no previous page"}
        return await self._read()

    async def _screenshot(self) -> dict:
        page = await self._ensure()
        d = self.screens_dir or self.downloads_dir or Path(".")
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"screenshot-{len(list(d.glob('screenshot-*.png'))) + 1}.png"
        await masked_screenshot(page, self.secret_domains, path=str(path))         # S3: secret fields masked
        return {"screenshot": str(path), "url": page.url}

    async def _scroll(self, sign: int) -> dict:
        page = await self._ensure()
        await page.mouse.wheel(0, sign * 900)
        await asyncio.sleep(0.4)
        return await self._read()

    def screen(self) -> "BrowserScreen":
        return BrowserScreen(self)

    async def _stop_capture(self) -> None:
        self._api_documents.clear()
        await self._api_observers.close()
        for task in self._api_pending:
            task.cancel()
        await asyncio.gather(*self._api_pending, return_exceptions=True)
        self._api_inflight.clear()
        self._api_requests.clear()

    def switch(self, profile: str) -> str:
        """V2 S1: move the session to another profile (a site profile). The current session ends as at the end of a
        task: only Scout's own tabs are closed (rule 9), and a browser that stops on exit is stopped. The next tool
        call opens the new profile. Returns the profile left."""
        left = self.profile

        async def _close():
            await self._stop_capture()
            if self.stack:
                await self.stack.aclose()
        if self.session is not None:
            self.run(_close(), timeout=60)
        self.stack = self.session = self.page = self.view = None
        self.opener, self._popups, self._downloads, self._watched = {}, [], [], set()
        self.remote_dir, self._remote, self._remote_order = None, {}, []
        self._consent_tried, self.dialogs = set(), []
        self._guard_ctx, self._guard_routes, self._guard_pages = None, set(), {}   # S3: on the next context again
        self._own = set()
        self._api_observers = api_capture.Observers()
        self._api_documents.clear()
        self.api_capture.clear()                     # V2 N11: another profile's pages
        self.profile = profile
        return left

    def close(self) -> None:
        async def _close():
            await self._stop_capture()
            if self.stack:
                await self.stack.aclose()
        try:
            if self.session is not None:
                self.run(_close(), timeout=60)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=5)


# -- D2: the browser page as a screen for the vision loop (scout/vision.py) --------------------------------------

AT_POINT_JS = "([x, y, focused]) => {" + FORM_JS + r"""
  let el = focused ? document.activeElement : document.elementFromPoint(x, y);
  // S1: no element (or the page itself) still has its page facts: a payment page stays one with the focus on body.
  if (!el || el === document.body || el === document.documentElement) {
    return {tag: el === document.documentElement ? 'html' : 'body', type: null, label: '', labels: [], editable: false,
            password: false, submit_like: false, in_form: null, has_form: false, form_names: [], form_fields: [],
            action_url: null, scripted: null, page: pageFacts()};
  }
  const tag = el.tagName.toLowerCase();
  if (tag === 'iframe') {
    const src = el.src || '';
    return {tag, label: el.title || src.slice(0, 80), page: pageFacts(), scripted: null,
            captcha: /recaptcha|hcaptcha|turnstile|challenges\.cloudflare|captcha/i.test(src + ' ' + (el.title || ''))};
  }
  const hit = el.closest('a[href], button, input, select, textarea, [role=button], [role=link], [contenteditable]') || el;
  const t = hit.tagName.toLowerCase();
  const type = t === 'input' ? (hit.type || 'text') : null;
  // Every name the element goes by, as the page model reads them (scout/browser/page.py): never a value typed into
  // a field (a password above all), only a button's own value.
  // S5: label and labelled-by texts from _ownText and _byIds (FORM_JS), which never read inside a field.
  const text = (s) => ((s || '') + '').replace(/\s+/g, ' ').trim().slice(0, 100);
  const names = [_attr(hit, 'aria-label'), ..._byIds(hit)];
  const control = ['input', 'select', 'textarea'].includes(t);
  if (control || hit.isContentEditable) {                                 // a field: never its content
    if (control && hit.labels) names.push(...[...hit.labels].map(_ownText));
    if (t === 'input' && ['submit', 'button', 'reset'].includes(type)) names.push(_attr(hit, 'value'));
    if (t === 'input' && type === 'image') names.push(_attr(hit, 'alt'));
    names.push(_attr(hit, 'placeholder'), _attr(hit, 'title'));
  } else {
    names.push(_ownText(hit), _attr(hit, 'title'), _attr(hit, 'alt'),
               ...[...hit.querySelectorAll('img[alt]')].map(i => _attr(i, 'alt')));
  }
  const labels = [...new Set(names.map(text).filter(Boolean))];
  const label = labels[0] || '';
  const form = hit.form || hit.closest('form');
  const submit = (t === 'button' && form && (!hit.getAttribute('type') || hit.type === 'submit')) ||
                 (t === 'input' && ['submit', 'image'].includes(type));
  const editable = t === 'textarea' || t === 'select' || !!hit.isContentEditable ||
                   (t === 'input' && !['submit', 'button', 'reset', 'image', 'checkbox', 'radio', 'file', 'range',
                                       'color'].includes(type));
  // S4: the enclosing form's names, field descriptors and action URL (never values), so a payment or identity form
  // is known to vision too and SCOUT_AUTO_APPROVE_DOMAINS judges where it submits; vision is never told the form's
  // method, so nothing it does counts as changing nothing. R0: the page's own facts; R9: the element's own script.
  let ff = null;
  try { ff = form ? formFacts(hit) : null; } catch (e) { ff = null; }
  let scripted = null;
  try { scripted = elScripted(hit); } catch (e) { scripted = null; }
  return {tag: t, type, label, labels, editable, password: type === 'password', submit_like: !!submit,
          in_form: !!form && (t === 'input' && !['checkbox', 'radio', 'button'].includes(type)), has_form: !!form,
          form_names: ff ? ff.names : [], form_fields: ff ? ff.fields : [], action_url: ff ? ff.action_url : null,
          scripted, page: pageFacts()};
}
"""
PW_KEYS = {"enter": "Enter", "tab": "Tab", "escape": "Escape", "backspace": "Backspace", "delete": "Delete",
           "space": "Space", "pageup": "PageUp", "pagedown": "PageDown", "home": "Home", "end": "End",
           "arrowup": "ArrowUp", "arrowdown": "ArrowDown", "arrowleft": "ArrowLeft", "arrowright": "ArrowRight"}


class BrowserScreen:
    """The current browser tab as a `scout.vision.Screen`: screenshots in CSS pixels, so a point the vision role
    gives is a point Playwright can click."""
    name = "browser"

    def __init__(self, runner: BrowserRunner):
        self.r = runner

    async def _page(self):
        return await self.r._ensure()

    async def _input_page(self):
        page = await self._page()
        input_guard.check()
        return page

    async def _settle(self) -> None:
        page = await self._page()
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=15000)
        except PWTimeout:
            pass
        await asyncio.sleep(0.6)
        await self.r._follow_popup({})              # a click that opened a tab or popup: continue there

    def shot(self) -> bytes:
        async def go():
            return await masked_screenshot(await self._page(), getattr(self.r, "secret_domains", ()), scale="css")   # S3: masked
        return self.r.run(go())

    def click(self, x: int, y: int) -> None:
        async def go():
            await (await self._input_page()).mouse.click(x, y)
            await self._settle()
        self.r.run(go())

    def type_text(self, text: str) -> None:
        async def go():
            await (await self._input_page()).keyboard.type(text, delay=15)
            await asyncio.sleep(0.3)
        self.r.run(go())

    def key(self, key: str) -> None:
        async def go():
            await (await self._input_page()).keyboard.press(PW_KEYS.get(key, key))
            await self._settle()
        self.r.run(go())

    def scroll(self, dy: int) -> None:
        async def go():
            await (await self._input_page()).mouse.wheel(0, dy)
            await asyncio.sleep(0.5)
        self.r.run(go())

    def _probe(self, x: int, y: int, focused: bool) -> dict | None:
        async def go():
            page = await self._page()
            try:
                found = await page.evaluate(AT_POINT_JS, [x, y, focused])
            except PWError:
                return None
            return with_frames(found, page) if isinstance(found, dict) else None    # S2: every frame
        return self.r.run(go())

    def at(self, x: int, y: int) -> dict | None:
        return self._probe(x, y, False)

    def focused(self) -> dict | None:
        return self._probe(0, 0, True)

    def state(self) -> dict:
        async def go():
            page = await self._page()
            try:
                title = await page.title()
            except PWError:
                title = ""
            return {"url": page.url, "title": title}
        return self.r.run(go())
