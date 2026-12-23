"""Q8: denial hints. Every refusal by a safety gate in code is kept in the task record as a hint (what was refused,
why, what would unlock it), so a resumed task, the next session of a campaign, or a new task that completes this
one (package N5, `scout complete`) starts knowing what not to retry.

A gate denial is a refusal made in code: an approval denied (by the person, by deny mode, by the payment or identity
rule when no person approved it, by the domain limit), a password field refused, a CAPTCHA or bot check refused, a
cookie banner Scout would not accept, dangerous shell text a desktop command would type (V2 C3), the desktop
refused while Tor is on, a site profile not used because its route differs from the task's Tor choice (V2 S1),
`save_to_library` refusing an unverified download, `sign_in` refusing a page or form off the vault entry's domains,
or a sign-in that failed (V2 S3), and `sign_up` refusing a site in SCOUT_SIGNUP_EXCLUDE, a page or form off the
site, a second account, the own mailbox with Tor on, or a form that asks for personal data (V2 S5). A tool-usage
correction (`browser_click` pointing to `click_submit`) is not one.

"What would unlock it" names only what the person can do or set: approve it when asked, one of the user's settings,
or a hand-off to a person. It never suggests a way around a gate. The gates and their texts are one table, GATES;
a new gate is one entry there and one `record(...)` call where it refuses.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Gate:
    why: str                 # why the gate refuses (a refusal may add its own detail)
    unlock: str              # what the person can do or set; never a way around the gate


GATES: dict[str, Gate] = {
    "approval-person": Gate(
        "the person did not approve it (or no person was there to ask: the task's approval mode is ask)",
        "The person approves it when Scout asks: resume the task from a terminal. A new task with --approvals auto "
        "approves such actions itself."),
    "approval-deny-mode": Gate(
        "the task's approval mode is deny (a dry run; nothing irreversible happens)",
        "A task keeps its approval mode from its first run to its last: start a new task with --approvals auto or "
        "--approvals ask."),
    "approval-payment": Gate(
        "a payment is never approved automatically: the person approves it, in every approval mode, and did not "
        "(or no person was there to ask)",
        "The person approves it when Scout asks: resume the task from a terminal and approve it there."),
    "approval-identity": Gate(
        "an identity document or identity check is never approved automatically: the person approves it, in every "
        "approval mode, and did not (or no person was there to ask)",
        "The person approves it when Scout asks: resume the task from a terminal and approve it there."),
    "approval-domain": Gate(
        "automatic approval is limited to the sites in SCOUT_AUTO_APPROVE_DOMAINS",
        "The user adds the site to SCOUT_AUTO_APPROVE_DOMAINS, or a new task runs with --approvals ask and the person "
        "approves it when asked."),
    "password": Gate(
        "the agent never types passwords (only sign_in fills one, from the vault)",
        "A person signs in (hand_to_human); the sign-in is kept in the browser profile for the next run. For a site "
        "in the vault, sign_in signs in instead (Scout fills it from the vault)."),
    "captcha": Gate(
        "Scout never solves CAPTCHAs or bot checks",
        "A person solves it (hand_to_human), in the live view or the browser window."),
    "bot-check": Gate(
        "every search engine showed a bot check, and Scout never gets past one",
        "A person solves the check in the browser (hand_to_human)."),
    "shell-danger": Gate(
        "Scout never types dangerous shell text on a desktop (a script fetched from the network piped to a shell, "
        "rm -rf, sudo, formatting or overwriting a disk, a fork bomb, opening the whole system to every user)",
        "A person runs the command themselves, if it is really wanted (hand_to_human)."),
    "cookie": Gate(
        "Scout never accepts cookies or tracking for the user, and the banner offered no reject choice",
        "A person decides on the banner themselves (hand_to_human)."),
    "desktop-tor": Gate(
        "the desktop has no Tor route and this task's Tor choice is on",
        "The user starts a new task with Tor off, or one that lists direct among its routes (--routes tor,direct; "
        "the routes are fixed per task)."),
    "site-profile-tor": Gate(
        "a site profile whose route (through Tor or not) differs from the task's Tor choice is never used",
        "The user adds a site profile for the site based on the profile of this task's route (`python -m scout "
        "profile add NAME --site SITE --base PROFILE`), or starts a new task with the other Tor choice."),
    "sign-in-domain": Gate(
        "sign_in enters a vault entry's credentials only on its own domains (or their subdomains), over https (plain "
        "http only on a loopback host), and only into a form that submits there; a look-alike, another site, a frame "
        "of another site or a form that posts elsewhere is refused",
        "If the site really is this one, the user adds its domain to the vault entry (`python -m scout vault add SITE "
        "--domain DOMAIN --replace`); otherwise a person signs in (hand_to_human)."),
    "sign-in-failed": Gate(
        "the sign-in with the vault entry failed, and Scout tries a site once per task",
        "The person checks the vault entry (`python -m scout vault add SITE --replace`) or signs in by hand-off "
        "(hand_to_human)."),
    "signup-excluded": Gate(
        "the user excluded this site from sign-ups (SCOUT_SIGNUP_EXCLUDE lists it or a parent domain of it)",
        "If Scout should sign up on this site, the user removes it from SCOUT_SIGNUP_EXCLUDE (in .env); otherwise a "
        "person signs up (hand_to_human)."),
    "signup-domain": Gate(
        "sign_up signs up only on the page's own site, over https (plain http only on a loopback host), through a "
        "form, frame and confirmation link on that site, and never lets the new password go to another site",
        "Open the site's own sign-up page (https) in the browser and call sign_up with that site's domain; otherwise "
        "a person signs up (hand_to_human)."),
    "signup-once": Gate(
        "Scout makes one account per site: never a second one, never after a site rejected, limited or banned an "
        "account, and never while an earlier sign-up is unfinished",
        "Use sign_in with the site's vault entry. If Scout has no account there (the earlier attempt made none), the "
        "user removes the register entry (`python -m scout signups remove SITE`) and the vault entry, if any."),
    "signup-mailbox": Gate(
        "the user's own mailbox is read over IMAP, which cannot go through Tor, and this task's Tor choice is on",
        "The user sets SCOUT_SIGNUP_MAILBOX=mailtm (it goes through Tor), or starts a new task with Tor off."),
    "signup-personal": Gate(
        "Scout never invents personal data and never accepts a site's terms unless the user allowed it; payment "
        "details and identity documents stay with the person",
        "A person signs up (the hand-off). To let Scout tick a terms box, the user sets SCOUT_SIGNUP_ACCEPT_TERMS=yes."),
    "signup-setup": Gate(
        "a sign-up setting, the vault, the sign-up register or the mailbox could not be used as set up, and Scout does "
        "not sign up while it cannot tell where it has accounts or how to read the confirmation",
        "The user fixes what the refusal names (the setting in .env, the vault, the register file, the mailbox's "
        "vault entry), then a task tries again."),
    "signup-failed": Gate(
        "the site turned the sign-up down (the address, a limit, a ban or an error), and Scout never tries again on "
        "a site or makes a second account there",
        "A person signs up with an address of their own (hand_to_human), or the user leaves the site out."),
    "unverified-download": Gate(
        "nothing reaches the library unverified",
        "A person gets the right file and checks it; Scout saves only a download that passes verification."),
}


def _site(url: str | None) -> str | None:
    if not url:
        return None
    from .independence import registrable_domain
    try:
        return registrable_domain(url) or None
    except Exception:  # noqa: BLE001 - a site we cannot name stays unknown
        return None


def _key(h: dict) -> tuple:
    return (h.get("tool"), h.get("gate"), h.get("refused"), h.get("site"), h.get("why"))


def record(rec: Any, *, tool: str, gate: str, refused: str, url: str | None = None, why: str | None = None,
           step: int | None = None) -> dict:
    """Keep one hint in the record (`rec.denial_hints`); an identical hint is kept once (its `times` counts it).
    `refused` is the action summary: never a value that was typed."""
    if gate not in GATES:
        raise ValueError(f"unknown gate {gate!r}; add it to scout.hints.GATES")
    g = GATES[gate]
    hint = {"at": round(time.time(), 3), "step": step if step is not None else len(rec.steps) + 1, "tool": tool,
            "gate": gate, "refused": str(refused)[:300], "site": _site(url),
            "why": (f"{g.why}: {why}" if why else g.why)[:400], "unlock": g.unlock}
    hints = rec.denial_hints
    for h in hints:
        if _key(h) == _key(hint):
            h["times"] = h.get("times", 1) + 1
            return h
    hints.append(hint)
    return hint


def render(hints: list[dict], *, from_task: str | None = None) -> str:
    """The hints as text for a model: what was refused, why, what would unlock it, and not to retry them."""
    if not hints:
        return ""
    where = f"In task {from_task}" if from_task else "Earlier in this task"
    lines = [f"[Scout] {where}, Scout's safety gates refused these actions. Do not retry them as they are: they "
             "will be refused again, and there is no way around a gate. Only the person can unlock them, as said "
             "below: if the objective needs one, say so in your report, or hand_to_human when a person can act now."]
    for h in hints:
        site = f" on {h['site']}" if h.get("site") else ""
        src = f" (from task {h['from_task']})" if h.get("from_task") and not from_task else ""
        times = f", {h['times']} times" if h.get("times", 1) > 1 else ""
        lines.append(f"- {h.get('tool')}{site}: refused \"{h.get('refused')}\"{times}{src}. Why: {h.get('why')}. "
                     f"What would unlock it: {h.get('unlock')}")
    return "\n".join(lines)


def merge(source: Any, target: Any) -> list[dict]:
    """Copy one record's hints into another, each marked with the task it came from; identical hints once."""
    added = []
    for h in getattr(source, "denial_hints", None) or []:
        c = {**h, "from_task": h.get("from_task") or source.id}
        if all(_key(x) != _key(c) for x in target.denial_hints):
            target.denial_hints.append(c)
            added.append(c)
    return added


def carry(source: Any, target: Any) -> list[dict]:
    """For a new task that continues another (package N5, `scout complete`): the source's hints, each marked with
    the task it came from, and the target record names its source in `state["hints_from"]`. The new task's first
    turn then sees them (Scout shows a record's hints once per run, before the first turn). Save the target after."""
    added = merge(source, target)
    target.state.setdefault("hints_from", [])
    if source.id not in target.state["hints_from"]:
        target.state["hints_from"].append(source.id)
    return added


def for_show(hints: list[dict]) -> list[str]:
    """`scout show`: one line per hint."""
    out = []
    for h in hints:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(h.get("at", 0)))
        site = f" {h['site']}" if h.get("site") else ""
        src = f" [from {h['from_task']}]" if h.get("from_task") else ""
        times = f" x{h['times']}" if h.get("times", 1) > 1 else ""
        out.append(f"  {when} step {h.get('step')} {h.get('tool')} [{h.get('gate')}]{site}: {h.get('refused')}"
                   f"{times}{src}\n    why: {h.get('why')}\n    unlock: {h.get('unlock')}")
    return out
