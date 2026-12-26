"""B1 — the page model: what the agent "sees" of a browser page.

A snapshot lists the page's visible interactive elements, each tagged with a
stable id (`data-scout-id="e7"`) so the agent can act by id ("click e7",
"type into e3") instead of guessing selectors. Ids survive later snapshots of
the same page as long as the element stays in the DOM; new elements get new
ids. Alongside the elements: title, URL, a main-text excerpt, forms, and
whether a cookie/consent banner or a dialog seems to be open.

Safety: password fields are listed (the agent must know they exist so it can
use sign_in or hand sign-ins to the human) but their values are never read; nor
are the values of one-time-code and sign-in user-name fields, or of any field
sign_in filled (S3); on a sign-in page (a password field on it, or a site
sign_in used: `wide_secrets`) nor those of e-mail, user, login, code, 2fa and
verification fields.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from playwright.async_api import Page

SNAPSHOT_JS = r"""
(maxElements, wideSecrets, keepLines) => {
  const isVisible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const s = getComputedStyle(el);
    return s.visibility !== 'hidden' && s.display !== 'none' && parseFloat(s.opacity || '1') > 0.05;
  };
  const text = (s) => (s || '').replace(/\s+/g, ' ').trim();
  // A label's (or a labelled-by target's) text from its own text nodes, never from inside a field: an input, a text
  // area, a select or an editable area in it is skipped with all it holds (as _ownText in agent_tools.FORM_JS).
  const ownText = (root) => {
    const out = [];
    const walk = (n) => {
      for (const c of n.childNodes) {
        if (c.nodeType === Node.TEXT_NODE) { out.push(c.nodeValue); continue; }
        if (c.nodeType !== Node.ELEMENT_NODE) continue;
        if (['INPUT', 'TEXTAREA', 'SELECT', 'SCRIPT', 'STYLE', 'TEMPLATE'].includes(c.tagName) || c.isContentEditable) continue;
        const display = getComputedStyle(c).display || 'inline';
        if (display === 'none') continue;
        const block = !display.startsWith('inline');
        if (block) out.push(' ');
        walk(c);
        if (block) out.push(' ');
      }
    };
    if (root && !root.isContentEditable && !['INPUT', 'TEXTAREA', 'SELECT'].includes(root.tagName)) walk(root);
    return text(out.join(''));
  };
  const labelFor = (el) => {
    const aria = el.getAttribute('aria-label'); if (aria) return text(aria);
    const by = el.getAttribute('aria-labelledby');
    if (by) { const r = el.getRootNode(); const get = (id) => (r && r.getElementById) ? r.getElementById(id) : document.getElementById(id);
              const t = by.split(/\s+/).map(get).filter(Boolean).map(ownText).join(' '); if (text(t)) return text(t); }
    const own = el.labels ? [...el.labels].map(ownText).filter(Boolean) : [];
    if (own.length) return text(own[0]);
    const wrap = el.closest('label'); if (wrap && ownText(wrap)) return ownText(wrap);
    if (el.placeholder) return text(el.placeholder);
    if (el.title) return text(el.title);
    if (el.tagName === 'INPUT' && ['submit', 'button', 'reset'].includes(el.type)) return text(el.value);
    if (el.tagName === 'IMG') return text(el.alt);
    const inner = text(el.innerText || el.textContent);
    if (inner) return inner.slice(0, 120);
    const img = el.querySelector('img[alt]'); if (img) return text(img.alt);
    // Some radios have a sibling label keyed by value instead of id. Use only its visible
    // text, never publish the value or redirect the click to the label.
    if (el.tagName === 'INPUT' && el.type === 'radio' && el.parentElement?.children.length === 2) {
      const label = el.nextElementSibling || el.previousElementSibling;
      if (label?.tagName === 'LABEL' && !label.control && !label.querySelector(sel) &&
          (!label.htmlFor || label.htmlFor === el.getAttribute('value')) &&
          isVisible(label) && !label.closest('[aria-hidden=true]')) {
        const name = ownText(label);
        if (sortLabel.test(name)) return name.slice(0, 120) + (el.name ? ` [${el.name}]` : '');
      }
    }
    return el.name ? `[${el.name}]` : '';
  };
  const sel = 'a[href], button, input:not([type=hidden]), select, textarea, summary, [role=button], [role=link], ' +
              '[role=checkbox], [role=radio], [role=tab], [role=menuitem], [role=option], [role=switch], ' +
              '[contenteditable=""], [contenteditable=true], [onclick]';
  const WIDE = /user|login|e-?mail|otp|code|2fa|verif/i;
  const signInPage = !!wideSecrets || !!document.querySelector('input[type=password i]');
  let next = Number(document.documentElement.getAttribute('data-scout-next') || '1');
  const elements = [];
  // Presentation only. All actions still use the full element and the live approval checks.
  const sortLabel = /^(?:sort(?:ing|ed)?\b|order by\b|relevance\b|(?:times|most) cited\b|citations?\b|newest\b|oldest\b|ascending\b|descending\b|publication date\b)/i;
  const promoted = new Map();
  const rank = item => item.type === 'radio' || item.tag === 'select' || item.role === 'radio' ? 2 :
                       item.tag === 'a' || item.role === 'link' ? 0 : 1;
  const add = item => {
    const widget = item.tag !== 'textarea' && (item.tag !== 'input' ||
        ['radio', 'checkbox', 'button', 'submit'].includes(item.type));
    if (widget && (sortLabel.test(item.name) || item.options?.some(o => sortLabel.test(o)))) {
      const key = item.name.toLowerCase();
      const previous = promoted.get(key);
      const weakest = previous || (promoted.size >= 12 &&
          [...promoted.values()].sort((a, b) => rank(a) - rank(b))[0]);
      if (!weakest || rank(item) > rank(weakest)) {
        if (weakest) {
          promoted.delete(weakest.name.toLowerCase());
          delete weakest.sort_control;
        }
        promoted.set(key, item);
        item.sort_control = true;
      }
    }
    if (item.sort_control || elements.length < maxElements) elements.push(item);
  };
  let inspected = 0;
  for (const el of document.querySelectorAll(sel)) {
    if (++inspected > 4000) break;
    if (elements.length >= maxElements && el.tagName !== 'SELECT' && !sortLabel.test(labelFor(el))) continue;
    if (!isVisible(el) || el.closest('[aria-hidden=true]')) continue;
    let id = el.getAttribute('data-scout-id');
    if (!id) { id = 'e' + next++; el.setAttribute('data-scout-id', id); }
    const tag = el.tagName.toLowerCase();
    const type = tag === 'input' ? (el.type || 'text') : null;
    const item = {id, tag, role: el.getAttribute('role') || null, type, name: labelFor(el),
                  disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true'};
    if (el.getAttribute('aria-selected') === 'true' || el.getAttribute('aria-pressed') === 'true') item.selected = true;
    if (tag === 'a') item.href = el.href;
    // S3: a password, a one-time code, a sign-in user name or any field sign_in filled (data-scout-secret): only
    // whether it is filled, never its value.
    // On a sign-in page (a password field on it, or a page of a site sign_in used in this task: wideSecrets), also
    // e-mail fields and fields whose name, id or autocomplete says user, login, email, otp, code, 2fa or verif.
    const ac = (el.getAttribute('autocomplete') || '').toLowerCase().split(/\s+/);
    const said = [el.getAttribute('name'), el.getAttribute('id'), el.getAttribute('autocomplete')].join(' ');
    const secret = type === 'password' || el.hasAttribute('data-scout-secret') ||
                   ['username', 'one-time-code', 'current-password', 'new-password'].some(t => ac.includes(t)) ||
                   (signInPage && tag === 'input' && (type === 'email' || WIDE.test(said)));
    if (secret) item.value = el.value ? '(filled)' : '';
    else if (tag === 'input' && ['checkbox', 'radio'].includes(type)) item.checked = el.checked;
    else if ((tag === 'input' && type !== 'image') || tag === 'textarea') item.value = (el.value || '').slice(0, 200);
    if (tag === 'select') {
      item.options = [...el.options].slice(0, 40).map(o => text(o.text));
      item.value = el.selectedIndex >= 0 ? text(el.options[el.selectedIndex].text) : '';
    }
    if (el.required) item.required = true;
    const form = el.form || el.closest('form');
    // A form's own methods and properties can be shadowed by its controls' names (<input name="method">):
    // read them through the prototypes.
    if (form) { const E = Element.prototype; if (!E.hasAttribute.call(form, 'data-scout-form')) E.setAttribute.call(form, 'data-scout-form', 'f' + (document.querySelectorAll('form[data-scout-form]').length + 1)); item.form = E.getAttribute.call(form, 'data-scout-form'); }
    add(item);
  }
  // N11 live (OpenAlex, 2026-12-24): a framework's click handler (Vue, React) leaves no attribute, so a menu entry
  // that is a plain div was not listed. Elements the page shows as clickable (cursor: pointer) are listed too: the
  // outermost one only, with a name, never inside or around an element listed above. At most POINTER_SCAN looked at.
  const POINTER_SCAN = 4000;
  let scanned = 0;
  for (const el of document.querySelectorAll('div, span, li, td, label, p, img')) {
    if (scanned++ >= POINTER_SCAN) break;
    if (el.closest(sel) || el.querySelector(sel)) continue;
    const parent = el.parentElement;
    if (getComputedStyle(el).cursor !== 'pointer' || (parent && getComputedStyle(parent).cursor === 'pointer')) continue;
    if (!isVisible(el) || el.closest('[aria-hidden=true]')) continue;
    const name = labelFor(el);
    if (!name || (elements.length >= maxElements && !sortLabel.test(name))) continue;
    let id = el.getAttribute('data-scout-id');
    if (!id) { id = 'e' + next++; el.setAttribute('data-scout-id', id); }
    add({id, tag: el.tagName.toLowerCase(), role: el.getAttribute('role') || null, type: null, name,
                   disabled: el.getAttribute('aria-disabled') === 'true'});
  }
  // Reserve room for late controls without changing the order of the other elements.
  for (let i = elements.length - 1; i >= 0 && elements.length > maxElements; --i) {
    if (!elements[i].sort_control && elements[i].type !== 'password') elements.splice(i, 1);
  }
  if (elements.length > maxElements) elements.length = maxElements;
  document.documentElement.setAttribute('data-scout-next', String(next));
  const main = document.querySelector('main, article, [role=main]') || document.body;
  const bannerRe = /cookie|consent|gdpr|privacy choices|we use cookies/i;
  const banner = [...document.querySelectorAll('div, section, aside, dialog, [role=dialog]')].some(n =>
      isVisible(n) && n.innerText && n.innerText.length < 3000 && bannerRe.test(n.innerText) &&
      ['fixed', 'sticky'].includes(getComputedStyle(n).position));
  const dialog = [...document.querySelectorAll('dialog[open], [role=dialog], [aria-modal=true]')].some(isVisible);
  // D3: content the element list cannot describe (drawn on a canvas, a plugin, a large picture without text)
  const visual = [];
  for (const n of document.querySelectorAll('canvas, embed, object, svg, iframe[src*="map"], [role=img], [role=application]')) {
    if (visual.length >= 5 || !isVisible(n) || n.closest('svg') !== null && n.tagName.toLowerCase() !== 'svg' ) continue;
    const r = n.getBoundingClientRect();
    if (r.width * r.height < 40000) continue;
    if (n.tagName.toLowerCase() === 'svg' && text(n.textContent).length > 40) continue;   // has its text in the DOM
    visual.push({tag: n.tagName.toLowerCase(), w: Math.round(r.width), h: Math.round(r.height),
                 label: text(n.getAttribute('aria-label') || n.getAttribute('title') || '').slice(0, 80)});
  }
  const body = main ? main.innerText : '';
  return {url: location.href, title: document.title, elements,
          text: (keepLines ? body.split(/\n+/).map(text).filter(Boolean).join('\n') : text(body)).slice(0, 6000),
          forms: [...document.querySelectorAll('form[data-scout-form]')].map(f => {
                  const attr = (a) => Element.prototype.getAttribute.call(f, a);
                  let action = null;
                  try { action = new URL(attr('action') || '', document.baseURI).href; } catch (e) { action = null; }
                  return {id: attr('data-scout-form'), action, method: (attr('method') || 'get').toLowerCase()}; }),
          cookie_banner: banner, dialog_open: dialog, truncated: elements.length >= maxElements, visual};
}
"""


@dataclass
class Element:
    id: str
    tag: str
    name: str = ""
    role: str | None = None
    type: str | None = None
    href: str | None = None
    value: str | None = None
    checked: bool | None = None
    options: list[str] | None = None
    disabled: bool = False
    required: bool = False
    form: str | None = None
    sort_control: bool = False
    selected: bool = False

    def line(self) -> str:
        """One compact line for the model, e.g. `e7 button "Submit" form=f1`."""
        kind = self.role or (f"{self.tag}:{self.type}" if self.type else self.tag)
        parts = [self.id, kind, f'"{self.name[:80]}"' if self.name else '""']
        if self.href:
            parts.append(f"-> {self.href[:100]}")
        if self.value not in (None, ""):
            parts.append(f"value={self.value[:60]!r}")
        if self.checked is not None:
            parts.append("checked" if self.checked else "unchecked")
        if self.options:
            parts.append("options=" + "|".join(o[:30] for o in self.options[:12]))
        if self.selected:
            parts.append("selected")
        if self.required:
            parts.append("required")
        if self.disabled:
            parts.append("disabled")
        if self.form:
            parts.append(f"form={self.form}")
        return " ".join(parts)


@dataclass
class PageView:
    url: str
    title: str
    elements: list[Element] = field(default_factory=list)
    text: str = ""
    forms: list[dict] = field(default_factory=list)
    cookie_banner: bool = False
    dialog_open: bool = False
    truncated: bool = False
    visual: list[dict] = field(default_factory=list)

    def element(self, eid: str) -> Element | None:
        return next((e for e in self.elements if e.id == eid), None)

    def has_password_field(self) -> bool:
        return any(e.type == "password" for e in self.elements)

    def for_model(self, text_chars: int = 3000) -> dict[str, Any]:
        out: dict[str, Any] = {"url": self.url, "title": self.title,
                               "elements": [e.line() for e in self.elements],
                               "text": self.text[:text_chars]}
        controls = [e.line() for e in sorted(self.elements, key=lambda e: e.tag == "a" or e.role == "link")
                    if e.sort_control]
        if controls:
            out = {"sort_controls": controls, "listing_preview": self.text[:800], **out}
        if self.forms:
            out["forms"] = self.forms
        if self.cookie_banner:
            out["cookie_banner"] = "A cookie/consent banner seems open: decline non-essential cookies first."
        if self.dialog_open:
            out["dialog_open"] = True
        if self.has_password_field():
            out["sign_in"] = ("This page asks for a password: for a site in the vault use sign_in; otherwise hand the "
                              "sign-in to the human (hand_to_human).")
        if self.truncated:
            out["note"] = "Only the first elements are listed; scroll or read for more."
        if self.visual:
            what = ", ".join(f"{v['tag']} {v['w']}x{v['h']}" + (f" \"{v['label']}\"" if v.get("label") else "")
                             for v in self.visual)
            out["visual"] = (f"Part of this page is drawn, not text ({what}): the element list and text cannot show "
                             "it. Use vision_look to read it and vision_click to act on it.")
        return out


async def snapshot(page: Page, max_elements: int = 150, wide_secrets: bool = False, *,
                   keep_lines: bool = False) -> PageView:
    """The page model. `wide_secrets` (S3): the page belongs to a site sign_in used in this task, so e-mail,
    user-name and code fields show only whether they are filled (as on any page with a password field)."""
    raw = await page.evaluate(f"(a) => ({SNAPSHOT_JS.strip()})(...a)", [max_elements, bool(wide_secrets), keep_lines])
    els = [Element(**{k: v for k, v in e.items() if k in Element.__dataclass_fields__}) for e in raw["elements"]]
    return PageView(url=raw["url"], title=raw["title"], elements=els, text=raw["text"], forms=raw["forms"],
                    cookie_banner=raw["cookie_banner"], dialog_open=raw["dialog_open"], truncated=raw["truncated"],
                    visual=raw.get("visual") or [])


def locator_for(page: Page, eid: str):
    """The Playwright locator of an element from the latest snapshot."""
    return page.locator(f'[data-scout-id="{eid}"]')


def as_dict(view: PageView) -> dict:
    return asdict(view)
