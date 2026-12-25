"""V2 N9: environment drift. `scout doctor` finds what moved and says the exact fix.

Scout runs on varied machines, and what it depends on moves: the model server answers on another host or port or
serves another model, the browser VM is reinstalled (a new host key, Scout's key no longer authorized) or renamed,
its Tailscale is logged out, the helper on it is older than the repository's. `.env` still names the old values.

    python -m scout doctor            # one line per probe: OK, WARN, FAIL or SKIP, with the cause and the fix
    python -m scout doctor --json     # the same, for agents
    python -m scout doctor --tor      # also the Tor route (or --task <id>: that task's choice)

Two tables carry everything that varies:

- PROBES: one entry per check (its name, what it needs, a small function that returns a Result, whether `run` and
  `resume` run it before their first step, the probes it comes after). A new check is one function and one entry.
- CAUSES: one entry per known failure (a pattern over the error text, the cause, the fix, an example). A probe
  that fails reads its error through it. A new cause is one entry.

Safe fallbacks only. The user may list alternatives: STRATA_BASE_URL_ALTERNATES (the model server) and
SCOUT_VM_HOST_ALTERNATES (the browser host). The first that answers and passes the same checks is used for that run
(`startup` sets it in this process's environment, never in .env), and the run says which one. A changed host key is
never an alternative: it stops. Nothing here changes routing, the Tor choice, keys or known_hosts, and nothing
writes .env: V2 N10, a STRATA_MODEL the server does not serve is no failure, the run uses the model scout/models.py
picks (in this process only) and the model probe says which, why, and the setting that makes it permanent.
"""

from __future__ import annotations

import dataclasses
import hashlib
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlparse

from .config import ROOT

OK, WARN, FAIL, SKIP = "OK", "WARN", "FAIL", "SKIP"
STATUSES = (OK, WARN, FAIL, SKIP)

# Short timeouts: `scout doctor` finishes in seconds when a host is down.
HTTP_SECONDS = 8.0              # the model server's model list and fingerprint
ANSWER_SECONDS = 20.0           # one short model call (answer-budget)
RESOLVE_SECONDS = 3.0           # a name lookup
SSH_CONNECT_SECONDS = 5         # ssh's ConnectTimeout
SSH_SECONDS = 15.0              # one ssh call, the helper's answer included
TOOL_SECONDS = 5.0              # tailscale status, ssh-keygen
TOR_SECONDS = 5.0               # the SOCKS greeting through the tunnel
STARTUP_VM_SECONDS = 10.0       # at startup, the browser host and its alternates together: a run that needs no browser
                                # is never held up longer by a VM that is down

HELPER = ROOT / "deploy" / "browser-vm" / "scout-browser"

# The host-key types OpenSSH names in its warning; anything else read from an error text is not trusted (ed25519).
KEY_TYPES = ("ed25519", "ecdsa", "rsa", "dsa")


def cmd(*argv: str) -> str:
    """A command the person may copy: every value through shlex (never hand-written quotes around a value)."""
    return shlex.join([str(a) for a in argv])


def setup_fix(address: str) -> str:
    """Copy the helper's folder to the VM and rerun its setup there (docs/SETUP.md §5.4)."""
    admin = f"<vm-admin>@{address}"
    return ("copy deploy/browser-vm/ to the VM and rerun its setup as an admin there (docs/SETUP.md §5.4; "
            f"<vm-admin> is an admin user on the VM): "
            f"`{cmd('scp', '-r', '--', 'deploy/browser-vm', admin + ':/tmp/')}` "
            f"then `{cmd('ssh', '-t', '--', admin, 'sudo bash /tmp/browser-vm/setup.sh')}`")

# Where a command may be when it is not on PATH (the macOS Tailscale app keeps its command inside the bundle). A new
# place is one entry; a machine without the command skips the probes that need it and says so.
COMMAND_PLACES: dict[str, tuple[str, ...]] = {
    "tailscale": ("/Applications/Tailscale.app/Contents/MacOS/Tailscale",),
}


def find_command(name: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    for place in COMMAND_PLACES.get(name, ()):
        if os.path.isfile(place) and os.access(place, os.X_OK):
            return place
    return None


# -- results --------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Result:
    status: str                                       # OK, WARN, FAIL or SKIP
    detail: str                                       # what was found: the cause, when it is not OK
    fix: str = ""                                     # the exact fix: what to set in .env, or what to run, and where
    use: dict[str, str] = field(default_factory=dict)  # values a run uses instead of .env's (an alternate the user listed)


@dataclass(frozen=True)
class Probe:
    name: str
    needs: str                                  # what it needs to run
    check: Callable[["Context"], Result]
    startup: str = ""                           # run before a task's first step: "stop" (a FAIL stops it), "note"
    after: tuple[str, ...] = ()                 # probes it needs: one that failed or was skipped skips this one


# -- causes ---------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Cause:
    """One known failure. `kinds`: which error texts it reads (http: the model server; ssh: an ssh call; helper: the
    helper's answer; dns: a name lookup; tor: the Tor route; tailscale: `tailscale status`; tailscale-peer: the
    browser host's line in it). `cause` and `fix` are templates over the probe's values ({what}, {var}, {host}, ...);
    `fails`: the cause makes a probe that would only warn fail. `example` is a text it must recognise."""
    name: str
    pattern: str
    kinds: tuple[str, ...]
    cause: str
    fix: str
    example: str
    fails: bool = False


NET = ("ssh", "http", "dns", "tor")

CAUSES: tuple[Cause, ...] = (
    Cause("host-key-changed", r"REMOTE HOST IDENTIFICATION HAS CHANGED|Host key for \S+ has changed", ("ssh",),
          "{host} presented another host key than the one known_hosts holds for it (the VM was reinstalled, or "
          "someone is in between): expected {expected}, presented {presented}",
          "check the key on the VM's own console (`{console_fp}` there must print {presented}); only if it matches, "
          "run `{forget}` and connect once by hand to accept it: "
          "`{ssh_line}`. If it does not match, do not connect. Scout never accepts a changed key itself",
          "WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!\nHost key verification failed."),
    Cause("host-key-unknown", r"Host key verification failed|No \S+ host key is known for", ("ssh",),
          "known_hosts holds no key for {host} (a new or renamed VM), and Scout connects in batch mode, which never "
          "accepts a key",
          "check the key on the VM's own console (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`) against what "
          "the network shows (`{keyscan} | ssh-keygen -lf -`); only if they match, connect once "
          "by hand to accept it: `{ssh_line}`",
          "No ED25519 host key is known for vm and you have requested strict checking.\nHost key verification failed."),
    Cause("tailscale-ssh-check", r"Tailscale SSH requires an additional check", ("ssh",),
          "Tailscale SSH is on for {host}, and its check mode waits for a browser approval",
          "on the VM, run `sudo tailscale set --ssh=false` (Scout uses OpenSSH with its own key)",
          "# Tailscale SSH requires an additional check."),
    Cause("publickey", r"Permission denied \(publickey", ("ssh",),
          "{host} refused Scout's key {key}: it is not in {user}'s authorized_keys there (a reinstalled VM keeps "
          "no keys)",
          "{authorize}",
          "scout@vm: Permission denied (publickey)."),
    Cause("identity-missing", r"Identity file .* not accessible|no such identity", ("ssh",),
          "Scout's SSH key {key} is not there",
          "make it (`{keygen}`) and authorize it on the VM (docs/SETUP.md §4.3), or "
          "set SCOUT_SSH_KEY in .env to where it is",
          "Warning: Identity file /k not accessible: No such file or directory."),
    Cause("tor-down", r"open failed|connect failed|answered nothing", ("tor",),
          "the route to {host} opened, but tor does not answer on its SOCKS port there",
          "{tor_fix}",
          "channel 2: open failed: connect failed: Connection refused"),
    Cause("ssh-closed", r"Connection closed by|kex_exchange_identification|Connection reset by", ("ssh",),
          "{host} closed the SSH connection before login (sshd is starting or refusing, or a firewall is in between)",
          "check sshd on the VM (`systemctl status ssh`) and its log (`journalctl -u ssh`)",
          "kex_exchange_identification: Connection closed by remote host"),
    Cause("dns", r"Could not resolve hostname|nodename nor servname|Name or service not known|Temporary failure in "
                 r"name resolution|No address associated with hostname|Name does not resolve|getaddrinfo failed|"
                 r"Errno (?:8|-2|-3|-5)\]", NET,
          "the name {host} does not resolve (renamed, or this machine is off the tailnet)",
          "check the name (`tailscale status` lists the tailnet's machines) and set {var} in .env to the name or "
          "address it has now",
          "ssh: Could not resolve hostname vm: nodename nor servname provided, or not known"),
    Cause("refused", r"Connection refused|ECONNREFUSED|Errno (?:61|111)\]", NET,
          "nothing listens at {where}: {what} is not running there, or listens on another host or port",
          "start {what}, or set {var} in .env to where it listens now",
          "[Errno 61] Connection refused"),
    Cause("no-route", r"No route to host|Network is unreachable|Host is down|Errno (?:51|64|65|101|112|113)\]", NET,
          "{host} cannot be reached from this machine (it is down, or one of the two is off the network or tailnet)",
          "start it, check `tailscale status` on both machines, or set {var} in .env to where it is now",
          "ssh: connect to host vm port 22: No route to host"),
    Cause("timeout", r"timed out|Timeout|ETIMEDOUT|took longer than", NET,
          "{host} did not answer in time (down, firewalled, or the name points at an old address)",
          "check that it runs and that {var} in .env names it",
          "ssh: connect to host vm port 22: Operation timed out"),
    Cause("tls", r"CERTIFICATE_VERIFY_FAILED|WRONG_VERSION_NUMBER|wrong version number|SSLError|\bSSL:", ("http",),
          "the TLS handshake with {url} failed (https to a plain-http port, or a certificate this machine does not "
          "trust)",
          "check the scheme (http or https) and the port in {var} in .env",
          "[SSL: WRONG_VERSION_NUMBER] wrong version number"),
    # The whole word "model" (never "models": a 404 on /v1/models is not-found), and never a server that says it is
    # still loading (server-error)
    Cause("model-not-loaded", r"^(?![\s\S]*\bloading\b)[\s\S]*(?:\bmodel\b[^\n]{0,80}\b(?:not (?:loaded|found)|"
                              r"does not exist|is unknown)\b|\b(?:no such|unknown) model\b)", ("http",),
          "the server answers but does not serve the model asked for ({model}): another model is loaded",
          "load {model} in Strata, or set STRATA_MODEL in .env to the model it serves (`scout doctor` names it; "
          "then rerun the gates)",
          "Error code: 404 - {'error': {'message': 'model not loaded'}}", fails=True),
    Cause("key", r"\b40[13]\b|Unauthorized|Forbidden|Incorrect API key|invalid api key", ("http",),
          "the server refused the key",
          "set {key_var} in .env to the key the server was started with",
          "Error code: 401 - Unauthorized", fails=True),
    Cause("not-found", r"\b404\b|Not Found", ("http",),
          "{url} answers, but not as a model server (a wrong path, or another service on that port)",
          "check that {var} in .env names the model server and ends in /v1",
          "Error code: 404 - Not Found"),
    Cause("server-error", r"\b50[0234]\b|Internal Server Error|Bad Gateway|Service Unavailable", ("http",),
          "the server answers but fails (it may still be loading a model, or a proxy in front of it has no backend)",
          "wait for the model to load and check the server's log; if a proxy answers, check where it forwards",
          "Error code: 503 - Service Unavailable"),
    Cause("helper-old", r"invalid choice: 'version'", ("helper",),
          "the helper on {host} is older than the repository's (it has no version command)",
          "{setup}",
          "scout-browser: error: argument cmd: invalid choice: 'version'"),
    Cause("helper-missing", r"command not found|not found|No such file or directory", ("helper",),
          "there is no helper at {helper} on {host}",
          "{setup}",
          "sh: /usr/local/bin/scout-browser: not found"),
    Cause("tailscale-logged-out", r"Logged out|NeedsLogin|Log in at", ("tailscale",),
          "Tailscale on this machine is logged out",
          "sign in (`tailscale up`, or the Tailscale app), then run `python -m scout doctor` again",
          "Logged out.\nLog in at: https://login.tailscale.com/a/x"),
    Cause("tailscale-stopped", r"Tailscale is stopped|failed to connect to local Tailscale|tailscaled.{0,40}not "
                               r"running", ("tailscale",),
          "Tailscale on this machine is stopped",
          "start it (`tailscale up`, or the Tailscale app)",
          "Tailscale is stopped."),
    Cause("tailscale-peer-offline", r"\boffline\b", ("tailscale-peer",),
          "{host} is offline in the tailnet ({line}): the VM is down, or its Tailscale is logged out (as after a "
          "reinstall)",
          "start the VM; on its console run `sudo tailscale up` and sign in",
          "100.64.0.2  vm  someone@  linux  offline, last seen 3h ago"),
)


@dataclass(frozen=True)
class Hint:
    name: str
    cause: str
    fix: str
    fails: bool = False


class _Values(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def explain(text: str, kind: str, **values: Any) -> Hint | None:
    """The first cause of this kind whose pattern the text matches, its templates filled in; None: no known cause."""
    for c in CAUSES:
        if kind in c.kinds and re.search(c.pattern, text or "", re.IGNORECASE):
            v = _Values({k: str(x) for k, x in values.items()})
            return Hint(c.name, c.cause.format_map(v), c.fix.format_map(v), c.fails)
    return None


# -- the context: what the probes share ----------------------------------------------------------------------------

@dataclass
class Context:
    tor: bool | None = None                       # the Tor choice to check (--tor/--no-tor, a task's); None: SCOUT_TOR
    routes: list[str] | None = None               # V2 N2: a task's routes (--task); None: SCOUT_ROUTES / SCOUT_TOR
    task: Any = None                              # V2 N2: the task's record (its vpn region), read only
    vpn_region: str | None = None                 # V2 N2: --region: the vpn region to check; None: the rules
    http_seconds: float = HTTP_SECONDS
    answer_seconds: float = ANSWER_SECONDS
    pin_seconds: float = HTTP_SECONDS             # the fingerprint (/props, /health): short, at startup too
    vm_seconds: float | None = None               # the browser host and its alternates together (None: no cap)
    which: Callable[[str], str | None] | None = None     # a command's path (default: find_command)
    resolve: Callable[[str], str] | None = None          # a name -> an address, raising OSError (default: getaddrinfo)
    http_client: Any = None                       # the model server's client (tests); None: Scout's own, closed after
    desktop: str | None = None                    # V2 C11: "local" checks your own X11 desktop; None: SCOUT_DESKTOP
    results: dict[str, Result] = field(default_factory=dict)
    cache: dict[str, Any] = field(default_factory=dict)

    def command(self, name: str) -> str | None:
        return (self.which or find_command)(name)

    def memo(self, key: str, make: Callable[[], Any]) -> Any:
        if key not in self.cache:
            self.cache[key] = make()
        return self.cache[key]

    def vm_left(self) -> float | None:
        """Seconds left of vm_seconds (the clock starts at the first call); None: no cap."""
        if self.vm_seconds is None:
            return None
        start = self.cache.setdefault("vm-clock", time.monotonic())
        return self.vm_seconds - (time.monotonic() - start)


def run(ctx: Context | None = None, probes: tuple[Probe, ...] | None = None) -> list[tuple[Probe, Result]]:
    """Every probe in order. A probe whose `after` failed or was skipped is skipped with the reason; a probe that
    raises is a FAIL that says so (a bug here, not in the setup)."""
    ctx = ctx or Context()
    out = []
    for p in probes or PROBES:
        r = _blocked(ctx, p)
        if r is None:
            try:
                r = p.check(ctx)
            except Exception as e:  # noqa: BLE001 - one broken probe must not hide the others
                r = Result(FAIL, f"the probe itself failed ({type(e).__name__}: {_clean(str(e))[:200]})",
                           "this is a bug in scout doctor: report it with the line above")
        ctx.results[p.name] = r
        out.append((p, r))
    return out


def _blocked(ctx: Context, p: Probe) -> Result | None:
    for name in p.after:
        r = ctx.results.get(name)
        if r is None:
            continue
        if r.status == FAIL:
            return Result(SKIP, f"skipped: {name} failed")
        if r.status == SKIP:
            return Result(SKIP, r.detail if r.detail.startswith("skipped") else f"skipped: {r.detail}")
    return None


def _clean(text: str) -> str:
    """The configured keys taken out of any text a server or a tool sent."""
    from .startup import _without_keys
    try:
        from .config import load_settings
        return _without_keys(text, load_settings())
    except Exception:  # noqa: BLE001
        return text


@contextmanager
def _env(values: dict[str, str]) -> Iterator[None]:
    """These environment values for the block, then the old ones back (a candidate's config is loaded in it)."""
    old = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def alternates(var: str, valid: Callable[[str], bool]) -> tuple[list[str], list[str]]:
    """The values a comma list in the environment names, in order, each once; and the ones refused as malformed (a
    host that begins with '-' would be read by ssh as an option: refused)."""
    good, bad = [], []
    for part in os.environ.get(var, "").split(","):
        v = part.strip().rstrip("/")
        if v:
            (good if valid(v) else bad).append(v)
    return list(dict.fromkeys(good)), bad


def url_problem(v: str) -> str | None:
    """None when v is a model server URL Scout can use; else what is wrong with it (never raises)."""
    if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7f for c in v):
        return "it holds a space, a line break or another control character"
    try:
        u = urlparse(v)
        port = u.port
    except ValueError as e:
        return f"its port is not a number from 1 to 65535 ({e})"
    if u.scheme not in ("http", "https"):
        return "it does not begin with http:// or https://"
    if not u.hostname:
        return "it names no host"
    if "@" in u.netloc:
        return "it holds a user name or password before the host (put the key in the key variable)"
    if port == 0:
        return "its port is 0"
    return None


def _valid_url(v: str) -> bool:
    return url_problem(v) is None


HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-:]{0,252}$")      # "_": an ssh_config alias may hold one


def _valid_host(v: str) -> bool:
    """A host name or address that ssh can only read as a host (never an option: no leading '-', no spaces, no shell
    or ssh_config characters)."""
    return bool(HOST_RE.match(v or ""))


# -- the model server -----------------------------------------------------------------------------------------------

def settings(ctx: Context):
    from .config import load_settings
    return ctx.memo("settings", load_settings)


@dataclass
class ModelCheck:
    settings: Any                    # the settings of the candidate reported on
    answer: Any                      # its startup.ModelsAnswer
    chosen: bool                     # it passed every check
    alternate: str | None            # the alternate URL it is (None: STRATA_BASE_URL itself)
    tried: list[tuple[str, Any]]     # (URL, answer) for every candidate asked, in order
    refused: list[str]               # alternates refused as malformed
    unused: bool = False             # alternates are set, but SCOUT_ROUTER=litellm does not use them

    @property
    def run_settings(self) -> Any:
        """The settings a run uses: the candidate's, with the model scout/models.py picked (V2 N10)."""
        p = getattr(self.answer, "pick", None)
        if p is not None and p.switched and self.settings.router == "direct":
            return dataclasses.replace(self.settings, strata_model=p.model)
        return self.settings


def model(ctx: Context) -> ModelCheck:
    def make() -> ModelCheck:
        from . import startup
        s = settings(ctx)
        alts, refused = alternates("STRATA_BASE_URL_ALTERNATES", _valid_url)
        direct = s.router == "direct"
        unused = bool(alts or refused) and not direct      # said whenever they are set: LiteLLM does not use them
        urls: list[str | None] = [None] + ([a for a in alts if a != s.strata_base_url] if direct else [])
        tried = []
        picked = None                     # V2 N10: the first that serves another model, when none serves STRATA_MODEL
        for url in urls:
            cand = s if url is None else dataclasses.replace(s, strata_base_url=url)
            answer = startup.ask_models(cand, timeout=ctx.http_seconds, http_client=ctx.http_client)
            tried.append((cand.base_url, answer))
            if answer.kind == "ok":
                return ModelCheck(cand, answer, True, url, tried, refused, unused)
            if answer.kind == "picked" and picked is None:
                picked = (cand, answer, url)
        if picked is not None:
            cand, answer, url = picked
            return ModelCheck(cand, answer, True, url, tried, refused, unused)
        # none passed: report on the first that answered as a model server (it is there; its key or model is the
        # problem). An alternate that answered with an error (a 404, a 500) is no model server: the configured URL's
        # own failure is what is reported, the alternates listed with it.
        for i, (url, answer) in enumerate(tried):
            if answer.answered and (i == 0 or answer.kind != "error"):
                cand = s if i == 0 else dataclasses.replace(s, strata_base_url=url)
                return ModelCheck(cand, answer, False, None if i == 0 else url, tried, refused, unused)
        return ModelCheck(s, tried[0][1], False, None, tried, refused, unused)
    return ctx.memo("model", make)


def _what(s) -> tuple[str, str, str]:
    """(what, the URL variable, the key variable) for the router in use."""
    if s.router == "litellm":
        return "the LiteLLM proxy", "LITELLM_BASE_URL", "LITELLM_API_KEY"
    return "the model server (Strata)", "STRATA_BASE_URL", "STRATA_API_KEY"


def _http_values(s, url: str) -> dict[str, str]:
    what, var, key_var = _what(s)
    u = urlparse(url)
    try:
        port = u.port
    except ValueError:                    # the settings probe refuses such a URL first
        port = None
    return dict(what=what, var=var, key_var=key_var, url=url, host=u.hostname or url,
                where=f"{u.hostname}:{port or (443 if u.scheme == 'https' else 80)}", model=s.strata_model)


def _first_line(text: str) -> str:
    return (text or "").strip().splitlines()[0][:200] if (text or "").strip() else ""


def _inner(text: str) -> str:
    """The most specific line of an error chain (startup.error_text: the outer error first, the socket's last)."""
    lines = [ln for ln in (text or "").strip().splitlines() if ln.strip()]
    return lines[-1][:200] if lines else ""


def _tried_text(check: ModelCheck) -> str:
    rest = check.tried[1:]
    if not rest:
        return ""
    parts = [f"{url} ({a.kind})" for url, a in rest]
    return f" Alternates tried (STRATA_BASE_URL_ALTERNATES): {', '.join(parts)}."


def _p_settings(ctx: Context) -> Result:
    from . import startup
    try:
        s = settings(ctx)
    except ValueError as e:
        text = startup.settings_problem(e)
        detail, _, fix = text.partition(" Fix ")
        return Result(FAIL, detail.rstrip("."), "fix " + fix.rstrip("."))
    _, var, _ = _what(s)
    problem = url_problem(s.base_url)
    if problem:
        shown = "" if "@" in s.base_url else f"={s.base_url!r}"
        return Result(FAIL, f"the settings could not be used: {var}{shown} is not a model server URL: {problem}",
                      f"set {var} in .env to the server's http(s) URL, such as http://<host>:<port>/v1")
    return Result(OK, f"router {s.router}; model server {s.base_url}; STRATA_MODEL={s.strata_model}")


def _p_model_server(ctx: Context) -> Result:
    c = model(ctx)
    s = c.settings
    what, var, _ = _what(s)
    note = ""
    if c.refused:
        note += f" STRATA_BASE_URL_ALTERNATES: ignored {', '.join(map(repr, c.refused))} (not an http(s) URL)."
    if c.unused:
        note += " STRATA_BASE_URL_ALTERNATES is set but ignored: it applies to SCOUT_ROUTER=direct only."
    if c.chosen and c.alternate:
        primary_url, primary = c.tried[0]
        why = primary.message.partition(" Fix: ")[0] if primary.message else primary.kind
        serves = (f"serves STRATA_MODEL={s.strata_model}" if c.answer.kind == "ok"
                  else f"serves {c.run_settings.strata_model}")
        return Result(WARN, f"{var} ({primary_url}) failed the checks: {why}. The alternate {c.alternate} answers, "
                            f"accepts the key and {serves}: it is used for this run "
                            f"(STRATA_BASE_URL_ALTERNATES).{note}",
                      f"if the server moved for good, set {var}={c.alternate} in .env",
                      use={"STRATA_BASE_URL": c.alternate})
    a = c.answer
    if a.answered and a.kind != "error":
        if c.alternate:                   # the configured URL failed; an alternate answers but fails a later check
            primary_url, primary = c.tried[0]
            why = primary.message.partition(" Fix: ")[0] if primary.message else primary.kind
            return Result(WARN, f"{var} ({primary_url}) failed: {why}. The alternate {c.alternate} answers, but fails "
                                f"the next checks (below), so it is not used.{note}",
                          f"fix what the next probes name for {c.alternate}, or set {var} in .env to where the server "
                          "is now")
        status = WARN if note else OK
        return Result(status, f"{what} answers at {s.base_url} ({len(a.models)} model(s) listed).{note}"
                      + ("" if c.chosen else _tried_text(c)),
                      "fix STRATA_BASE_URL_ALTERNATES in .env (a comma list of http(s) URLs ending in /v1)"
                      if c.refused else "")
    hint = explain(a.cause, "http", **_http_values(s, s.base_url))
    said = "answered with an error" if a.answered else "did not answer"
    detail = f"{what} {said} at {a.url} ({_inner(a.cause) or a.kind})"
    if hint:
        detail += f": {hint.cause}"
    generic = (a.message or "").partition(" Fix: ")[2].rstrip(".")
    detail, fix = detail + "." + _tried_text(c) + note, hint.fix if hint else generic
    if not a.answered:                    # on a tailnet, a logged-out Tailscale or an offline host is the real cause
        detail, fix = _with_tailscale(ctx, urlparse(s.base_url).hostname or "", detail, fix)
    return Result(FAIL, detail, fix + (f"; or list where it may be now in STRATA_BASE_URL_ALTERNATES"
                                       if s.router == "direct" and len(c.tried) == 1 else ""))


def _p_api_key(ctx: Context) -> Result:
    c = model(ctx)
    _, _, key_var = _what(c.settings)
    if c.answer.kind == "key":
        return Result(FAIL, f"{c.settings.base_url} refused the key ({_first_line(c.answer.cause)})",
                      f"set {key_var} in .env to the key the server was started with (\"none\" when it runs without "
                      "one)")
    return Result(OK, f"{key_var} accepted")


def _p_model(ctx: Context) -> Result:
    """V2 N10: the model a run uses. STRATA_MODEL served: OK. Not served (or STRATA_MODEL=auto): the pick of
    scout/models.py, a note (WARN) with why and the setting that makes it permanent, used for this run (`use`, in
    this process only). Nothing listed: FAIL. The pin says which model the gates were measured on, as a note."""
    from . import strata_info
    c = model(ctx)
    s, a = c.settings, c.answer
    if s.router == "litellm":
        if a.kind == "no-planner":
            detail, _, fix = (a.message or "").partition(" Fix: ")
            return Result(FAIL, detail.rstrip("."), fix.rstrip("."))
        return Result(OK, "the proxy lists the role 'planner' (its template maps the roles to models)")
    if a.kind == "empty":
        return Result(FAIL, f"{s.base_url} lists no models", "load a model in Strata, or check STRATA_BASE_URL in .env")
    p = a.pick
    running = p.model if p is not None else s.strata_model
    measured, said = strata_info.measured_note(running)
    if p is not None and p.switched:
        served = ", ".join(a.models[:8]) + (" …" if len(a.models) > 8 else "")
        return Result(WARN, f"{p.note(s.base_url)} It serves {served}. {said[:1].upper()}{said[1:]}.",
                      f"set STRATA_MODEL={p.model} in .env to keep it", use={"STRATA_MODEL": p.model})
    if not measured and said and strata_info.latest_model():     # gates measured on another model: a note
        return Result(WARN, f"STRATA_MODEL={running} is served. {said[:1].upper()}{said[1:]}.",
                      "rerun the gates on it before trusting results (a passed gate pins it)")
    return Result(OK, f"STRATA_MODEL={running} is served" + (f"; {said}" if said else ""))


def _p_answer_budget(ctx: Context) -> Result:
    from . import startup
    c = model(ctx)
    b = startup.token_budget(c.run_settings, timeout=ctx.answer_seconds, http_client=ctx.http_client,
                             listing=c.answer.listing)
    if b.problem:
        detail, _, fix = b.problem.partition(" Fix: ")
        return Result(FAIL, detail.rstrip("."), fix.rstrip("."))
    if b.failure:                         # only the failure's own text is read for a cause (never the model's name)
        hint = explain(b.failure, "http", **_http_values(c.settings, c.settings.base_url))
        if hint:
            return Result(FAIL if hint.fails else WARN, f"{b.note} {hint.cause[:1].upper()}{hint.cause[1:]}.",
                          hint.fix)
        return Result(WARN, b.note, "run `python -m scout doctor` again once the model has loaded")
    return Result(OK, b.note)


def _p_strata_pin(ctx: Context) -> Result:
    import httpx
    from . import strata_info
    c = model(ctx)
    if c.settings.router == "litellm":
        return Result(SKIP, "skipped: the fingerprint is read from Strata itself; through LiteLLM, run "
                            "scripts/check_connection.py with SCOUT_ROUTER=direct")
    pin = strata_info.load_pin()
    client = ctx.http_client or httpx.Client(timeout=ctx.pin_seconds)

    def get(url: str, **kw):
        r = client.get(url, timeout=ctx.pin_seconds, **kw)
        r.raise_for_status()              # an error page is no fingerprint (its fields would all be None)
        return r
    none = Result(WARN, "the server reports no fingerprint (/props, /health: {why}): it cannot be compared with the "
                        "last passed gate (evals/strata_pin.json)",
                  "rerun the gates before trusting results if the server changed")
    try:
        fp = strata_info.current(c.settings, get=get)
    except Exception as e:  # noqa: BLE001 - another server, or an older Strata: reported, never fatal
        why = f"HTTP {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
        return dataclasses.replace(none, detail=none.detail.format(why=why))
    finally:
        if ctx.http_client is None:
            client.close()
    ctx.cache["fingerprint"] = fp         # V2 N8: its slots are the engine's (StartupReport.slots)
    if not any(fp.get(k) for k in strata_info.FIELDS if k != "version"):
        return dataclasses.replace(none, detail=none.detail.format(why="nothing Scout knows in them"))
    running = c.run_settings.strata_model
    own = strata_info.pin_for(running)
    if own is None:                       # V2 N10: the model probe says which model the gates were measured on
        return Result(OK, f"fingerprint {strata_info.fingerprint_id(fp)}; no gate was measured on {running} to "
                          "compare it with")
    diff = strata_info.differences(fp, own)
    if not diff:
        return Result(OK, f"matches the last passed gate on {running} ({strata_info.fingerprint_id(fp)})")
    gate = own.get("gate") or "none yet"
    return Result(WARN, f"not the Strata the last gate on {running} passed on (gate: {gate}): "
                        f"{'; '.join(diff)[:300]}. A run works; this is a note, never a gate",
                  "rerun `python -m evals.run --repeats 3` and the task gates before trusting results; a passed gate "
                  "writes the new pin")


ABILITY_SECONDS = 60.0          # each call of the abilities probe (a reasoning model takes a while), once per model


def _p_abilities(ctx: Context) -> Result:
    """V2 N10: what the model a run uses can do (scout/models.py's ABILITIES): from $SCOUT_HOME/models.json, the
    missing ones probed now (a few short calls, once per model and engine fingerprint). A model that calls no tools
    is a FAIL (Scout's planner needs them); a probe that failed is a WARN (its fallback holds for this run)."""
    from . import models
    from .engine import EngineLLM
    from .llm import LLM
    c = model(ctx)
    s = c.run_settings
    seconds = max(ctx.answer_seconds, ABILITY_SECONDS)
    llm = LLM(s, timeout=seconds, http_client=ctx.http_client)
    try:
        llm.use_listing(c.answer.listing)
        key = models.key_for(llm)
        # V2 N8: each probe call takes a slot as every model call does, only when it is made (the cache answers
        # with none); an engine that stays busy is a probe with no answer (its fallback), never a failure
        ab = models.probe(EngineLLM(llm, "startup check", wait=seconds), key,
                          fingerprint=ctx.cache.get("fingerprint"))
    except models.NoModel as e:
        return Result(FAIL, str(e), "load a model in Strata, or set STRATA_MODEL in .env to one it serves")
    finally:
        if ctx.http_client is None:
            llm.client.close()
    ctx.cache["abilities"] = ab
    if ab.problem:
        return Result(FAIL, ab.problem, "load a model that calls tools, or set STRATA_MODEL in .env to one; "
                                        f"`python -m scout models --forget {key}` probes it again")
    failed = [n for n, src in ab.sources.items() if src.startswith("fallback")]
    if failed:
        return Result(WARN, f"{key}: {ab.summary()}", "run `python -m scout doctor` again once the model answers "
                                                      "quickly (the failed probes are asked again)")
    return Result(OK, f"{key}: {ab.summary()}")


# -- the browser host -----------------------------------------------------------------------------------------------

def browser_config(ctx: Context, vm_host: str | None = None):
    from .browser import load_browser_config

    def make():
        if vm_host is None:
            return load_browser_config()
        with _env({"SCOUT_VM_HOST": vm_host}):
            return load_browser_config()
    return ctx.memo(f"browser-config:{vm_host}", make)


def _ssh_hosts(cfg) -> list:
    """The SSH hosts of the search profile pair (the browsers every task uses), each once."""
    hosts = {}
    for name in (cfg.search.profile, cfg.search.tor_profile):
        if name and name in cfg.profiles and cfg.profiles[name].host.kind == "ssh":
            hosts.setdefault(cfg.profiles[name].host.name, cfg.profiles[name].host)
    return list(hosts.values())


@dataclass
class SshAnswer:
    kind: str                   # ok, ssh-failed, helper-missing, helper-old, helper-error, timeout, no-ssh, not-tried
    code: int | None = None
    err: str = ""
    info: dict = field(default_factory=dict)

    @property
    def connected(self) -> bool:
        return self.kind in ("ok", "helper-missing", "helper-old", "helper-error")

    @property
    def reached(self) -> bool:
        """sshd answered (it showed a host key or refused the key), so the name led somewhere."""
        return self.connected or bool(REACHED.search(self.err))


@dataclass
class HostTry:
    vm_host: str | None          # the SCOUT_VM_HOST tried (None: as configured)
    host: Any                    # the config's Host
    resolved: str | None
    resolve_error: str
    ssh: SshAnswer

    @property
    def passed(self) -> bool:
        return self.ssh.kind in ("ok", "helper-old")


@dataclass
class VmCheck:
    applies: bool
    reason: str = ""                       # why it does not apply
    tries: list[HostTry] = field(default_factory=list)
    chosen: str | None = None              # the alternate SCOUT_VM_HOST in use; None: as configured (or none passed)
    passed: bool = False
    stopped: HostTry | None = None         # a changed host key: no alternate is tried
    refused: list[str] = field(default_factory=list)
    unused: list[str] = field(default_factory=list)   # alternates that change no host's address
    bad: list[tuple[str, str, str]] = field(default_factory=list)   # (host, address, variable): not a host name

    @property
    def used(self) -> list[HostTry]:
        """The tries of the hosts a run really uses: the alternate in use, else the hosts as configured."""
        return [t for t in self.tries if t.vm_host == (self.chosen if self.passed else None)]

    @property
    def report(self) -> HostTry | None:
        """The try the probes report on: the changed key, else the one in use; with nothing passed, a configured host
        that failed (ssh first, then the helper), never an alternate the run does not use."""
        if self.stopped:
            return self.stopped
        mine = self.used
        if self.passed:
            return mine[0]
        return (next((t for t in mine if not t.ssh.connected), None) or next((t for t in mine if not t.passed), None)
                or (mine[0] if mine else None))

    def try_for(self, host_name: str) -> HostTry | None:
        """The try of this host as a run uses it."""
        return next((t for t in self.used if t.host.name == host_name), None)


def _resolve(ctx: Context, name: str, seconds: float = RESOLVE_SECONDS) -> tuple[str | None, str]:
    try:
        ipaddress.ip_address(name.strip("[]"))
        return name, ""
    except ValueError:
        pass
    if ctx.resolve is not None:
        try:
            return ctx.resolve(name), ""
        except OSError as e:
            return None, str(e)
    box: dict[str, Any] = {}

    def look() -> None:
        try:
            box["a"] = socket.getaddrinfo(name, 22, type=socket.SOCK_STREAM)[0][4][0]
        except OSError as e:
            box["e"] = e
    t = threading.Thread(target=look, daemon=True)
    t.start()
    t.join(seconds)
    if "a" in box:
        return box["a"], ""
    return None, str(box.get("e") or f"the name lookup took longer than {seconds:.0f}s")


REACHED = re.compile(r"host key|Host key verification failed|Permission denied", re.IGNORECASE)
CHANGED_KEY = re.compile(r"REMOTE HOST IDENTIFICATION HAS CHANGED|Host key for \S+ has changed", re.IGNORECASE)


def _ssh_version(ctx: Context, host, seconds: float = SSH_SECONDS) -> SshAnswer:
    """One ssh call: the helper's version. Scout's own options (hosts.SSH_OPTS: batch mode and strict host-key
    checking, so the doctor never adds or accepts a host key, whatever the user's ssh_config says), Scout's key, a
    shorter connect timeout (ssh takes an option's first value), and the target after "--"."""
    from .browser.hosts import SSH_OPTS
    ssh = ctx.command("ssh")
    if not ssh:
        return SshAnswer("no-ssh")
    connect = max(1, min(SSH_CONNECT_SECONDS, int(seconds)))
    from .browser.hosts import helper_remote
    argv = [ssh, "-o", f"ConnectTimeout={connect}", *SSH_OPTS, *host.ssh_opts, "--", host.target,
            helper_remote(host, "version")]
    try:
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=seconds)
    except subprocess.TimeoutExpired:
        return SshAnswer("timeout", err=f"ssh {host.target} took longer than {seconds:.0f}s (timed out)")
    except OSError as e:
        return SshAnswer("ssh-failed", err=str(e))
    out = r.stdout.decode(errors="replace")
    err = r.stderr.decode(errors="replace").strip()
    if r.returncode == 255:
        return SshAnswer("ssh-failed", 255, err)
    if "invalid choice: 'version'" in err:
        return SshAnswer("helper-old", r.returncode, err)
    if r.returncode == 127 or (r.returncode != 0 and re.search(r"not found|No such file", err)):
        return SshAnswer("helper-missing", r.returncode, err)
    lines = [ln for ln in out.splitlines() if ln.strip()]
    try:
        info = json.loads(lines[-1])
    except (IndexError, json.JSONDecodeError):
        return SshAnswer("helper-error", r.returncode, err or out[-300:])
    if not info.get("ok"):
        return SshAnswer("helper-error", r.returncode, str(info.get("error", info)))
    return SshAnswer("ok", r.returncode, err, info)


def vm(ctx: Context) -> VmCheck:
    def make() -> VmCheck:
        cfg = browser_config(ctx)
        hosts = _ssh_hosts(cfg)
        if not hosts:
            why = (f"SCOUT_WHERE is {cfg.search.where}: the browsers run on this machine"
                   if cfg.search.where == "local" else "the search profiles use no SSH host")
            return VmCheck(False, why)
        alts, refused = alternates("SCOUT_VM_HOST_ALTERNATES", _valid_host)
        check = VmCheck(True, refused=refused)
        primary = {h.name: h.address for h in hosts}
        for h in hosts:                       # a configured address ssh could read as an option, or worse: no ssh
            if not _valid_host(h.address or ""):
                var = ("SCOUT_VM_HOST" if h.address == os.environ.get("SCOUT_VM_HOST")
                       else f"the address of host {h.name} in the browser config")
                check.bad.append((h.name, h.address or "", var))
        if check.bad:
            return check
        for n, alt in enumerate([None] + alts):
            cand_hosts = hosts
            if alt is not None:
                cand_hosts = _ssh_hosts(browser_config(ctx, alt))
                if {h.name: h.address for h in cand_hosts} == primary:
                    check.unused.append(alt)
                    continue
                if not all(_valid_host(h.address or "") for h in cand_hosts):
                    check.refused.append(alt)
                    continue
            tries = []
            for i, h in enumerate(cand_hosts):
                left = ctx.vm_left()
                if left is not None and left < 1:
                    why = (f"not tried: the startup check gives the browser host {ctx.vm_seconds:.0f}s in all, "
                           "and they were used")
                    tries.append(HostTry(alt, h, None, why, SshAnswer("not-tried", err=why)))
                    continue
                # Under the startup cap each host still to be tried keeps an equal share of what is left, so a host
                # that hangs never uses up the time of a good alternate.
                share = None if left is None else max(1.0, left / (len(cand_hosts) - i + (len(alts) - n) * len(hosts)))
                began = time.monotonic()
                resolved, why = _resolve(ctx, h.address, min(RESOLVE_SECONDS, share or RESOLVE_SECONDS))
                seconds = SSH_SECONDS if share is None else max(1.0, min(SSH_SECONDS, share - (time.monotonic() - began)))
                tries.append(HostTry(alt, h, resolved, why, _ssh_version(ctx, h, seconds)))
            check.tries += tries
            changed = next((t for t in tries if CHANGED_KEY.search(t.ssh.err)), None)
            if changed:                           # a changed host key is never an alternative: it stops
                check.stopped = changed
                return check
            if any(t.ssh.kind == "not-tried" for t in tries):
                return check
            if all(t.passed for t in tries):
                check.chosen, check.passed = alt, True
                return check
        return check
    return ctx.memo("vm", make)


def _ssh_values(ctx: Context, t: HostTry) -> dict[str, str]:
    h = t.host
    key = os.path.expanduser(h.identity_file) if h.identity_file else "(ssh's default key)"
    pub = ""
    if h.identity_file:
        try:
            pub = Path(key + ".pub").read_text().strip()
        except OSError:
            pub = ""
    pub = pub.splitlines()[0].strip() if pub else ""       # one key line; a comment in it is kept, quoted
    user = h.user or "scout"
    if pub:
        line = (cmd("printf", "%s\\n", pub) + " | "
                + cmd("sudo", "-u", user, "sh", "-c", "umask 077; mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys"))
        authorize = (f"add Scout's public key to {user}'s authorized_keys on the VM: on its console, as an admin, run "
                     f"`{line}` (or put the key in deploy/browser-vm/authorized_keys and rerun setup.sh, "
                     "docs/SETUP.md §5.4)")
    else:
        authorize = (f"print Scout's public key with `{cmd('ssh-keygen', '-y', '-f', key)}` and add it to {user}'s "
                     "~/.ssh/authorized_keys on the VM (docs/SETUP.md §5.4)")
    return dict(host=h.address, address=h.address, user=h.user or "the user", key=key, authorize=authorize,
                helper=h.helper, target=h.target, var="SCOUT_VM_HOST", what="sshd on the browser host",
                where=f"{h.address} port 22", ssh_line=cmd("ssh", *h.ssh_opts, "--", h.target, "true"),
                keyscan=cmd("ssh-keyscan", "-t", "ed25519", "--", h.address),
                keygen=cmd("ssh-keygen", "-t", "ed25519", "-f", key, "-C", "scout"),
                setup=setup_fix(h.address))


def _host_key_values(ctx: Context, t: HostTry) -> dict[str, str]:
    """The fingerprints of a changed host key: the one ssh was presented (from its warning) and the one known_hosts
    holds (`ssh-keygen -l -F`, when this machine has ssh-keygen). Nothing is changed."""
    err, address = t.ssh.err, t.host.address
    m = re.search(r"key sent by the remote host is\s*(SHA256:[A-Za-z0-9+/=]+)", err)
    presented = m.group(1) if m else "(not in ssh's message)"
    m = re.search(r"The fingerprint for the (\S+) key", err)
    keytype = m.group(1).lower() if m and m.group(1).lower() in KEY_TYPES else "ed25519"
    m = re.search(r"Offending \S+ key in (.+?):(\d+)", err)
    known_hosts = m.group(1).strip() if m else ""
    keygen = ctx.command("ssh-keygen")
    if not keygen:
        expected = "(not shown: no ssh-keygen command on this machine)"
    else:
        argv = [keygen, "-l", "-F", address] + (["-f", known_hosts] if known_hosts else [])
        try:
            r = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=TOOL_SECONDS)
            found = re.findall(r"SHA256:[A-Za-z0-9+/=]+", r.stdout.decode(errors="replace"))
            expected = ", ".join(dict.fromkeys(found)) or "(known_hosts holds none for the name)"
        except (OSError, subprocess.TimeoutExpired) as e:
            expected = f"(ssh-keygen failed: {type(e).__name__})"
    default = str(Path("~/.ssh/known_hosts").expanduser())
    forget = cmd("ssh-keygen", "-R", address, *(["-f", known_hosts] if known_hosts and known_hosts != default else []))
    return dict(presented=presented, expected=expected, keytype=keytype, forget=forget,
                console_fp=cmd("ssh-keygen", "-lf", f"/etc/ssh/ssh_host_{keytype}_key.pub"))


def _tailscale(ctx: Context) -> dict:
    """`tailscale status`, once: its exit code (None: it did not finish), its text, and `failed`, the first line of
    what went wrong when it timed out, could not run or exited non-zero."""
    def make() -> dict:
        tool = ctx.command("tailscale")
        if not tool:
            return {"cmd": None}
        left = ctx.vm_left()
        seconds = TOOL_SECONDS if left is None else min(TOOL_SECONDS, left)
        if seconds < 0.5:
            return {"cmd": tool, "code": None, "text": "", "failed": "",
                    "skipped": "not run: the startup check's time for the hosts was used"}
        try:
            r = subprocess.run([tool, "status"], stdin=subprocess.DEVNULL, capture_output=True, timeout=seconds)
        except subprocess.TimeoutExpired:
            return {"cmd": tool, "code": None, "text": "",
                    "failed": f"`tailscale status` did not answer within {seconds:.0f}s (timed out)"}
        except OSError as e:
            return {"cmd": tool, "code": None, "text": "", "failed": f"`tailscale status` could not run: {e}"}
        text = (r.stdout + r.stderr).decode(errors="replace")
        failed = "" if r.returncode == 0 else (f"`tailscale status` exited {r.returncode}: "
                                               f"{_first_line(text) or 'no output'}")
        return {"cmd": tool, "code": r.returncode, "text": text, "failed": failed}
    return ctx.memo("tailscale", make)


def _peer_line(text: str, address: str) -> str | None:
    """The line of `tailscale status` that names the host (its IP, or its MagicDNS name's first label)."""
    names = {address.lower(), address.lower().split(".")[0]}
    for line in text.splitlines():
        cols = line.lower().split()
        if len(cols) >= 2 and (cols[0] in names or cols[1] in names):
            return line.strip()
    return None


def _tailscale_hints(ctx: Context, address: str) -> list[Hint]:
    st = _tailscale(ctx)
    if not st["cmd"]:
        return []
    hints = []
    machine = explain(st["text"], "tailscale")
    if machine:
        hints.append(machine)
    line = _peer_line(st["text"], address)
    peer = explain(line or "", "tailscale-peer", host=address, line=line or "")
    if peer:
        hints.append(peer)
    return hints


def _with_tailscale(ctx: Context, address: str, detail: str, fix: str) -> tuple[str, str]:
    for h in _tailscale_hints(ctx, address):
        detail += f" Tailscale: {h.cause}."
        fix = f"{h.fix}; then {fix}" if fix else h.fix
    return detail, fix


def _p_browser_config(ctx: Context) -> Result:
    try:
        cfg = browser_config(ctx)
    except Exception as e:  # noqa: BLE001 - ConfigError, a YAML error, an unreadable site-profiles file
        return Result(FAIL, f"the browser config could not be read: {e}",
                      "fix the file and key named (config/browsers.yaml, SCOUT_BROWSERS_FILE or the site profiles "
                      "file); machine values come from .env")
    hosts = ", ".join(f"{h.name} ({h.address})" for h in _ssh_hosts(cfg)) or "this machine"
    return Result(OK, f"where {cfg.search.where}: search profiles {cfg.search.profile} / "
                      f"{cfg.search.tor_profile or '-'} on {hosts}")


def _p_vm_name(ctx: Context) -> Result:
    v = vm(ctx)
    if not v.applies:
        return Result(SKIP, f"skipped: {v.reason}")
    if v.bad:
        return _bad_address(v)
    t = v.report
    if t.ssh.kind == "not-tried":
        return Result(WARN, f"{t.host.address}: {t.ssh.err}", "run `python -m scout doctor` to check it fully")
    if t.resolved == t.host.address:
        return Result(OK, f"{t.host.address} is an address (no name to look up)")
    if t.resolved:
        return Result(OK, f"{t.host.address} resolves ({t.resolved})")
    if t.ssh.reached:
        return Result(WARN, f"{t.host.address} does not resolve by DNS ({_first_line(t.resolve_error)}), but ssh "
                            "reaches it (an ssh_config alias?)", "")
    values = _ssh_values(ctx, t)
    hint = explain(t.resolve_error, "dns", **values)
    detail = f"looking up {t.host.address} failed ({_first_line(t.resolve_error)})" + (f": {hint.cause}" if hint
                                                                                       else "")
    detail, fix = _with_tailscale(ctx, t.host.address, detail + ".",
                                  hint.fix if hint else "set SCOUT_VM_HOST in .env to the VM's name or address now")
    return Result(FAIL, detail, fix)


def _bad_address(v: VmCheck) -> Result:
    """A configured address that is no host name: ssh is never called with it (it could be read as an option)."""
    host, address, var = v.bad[0]
    return Result(FAIL, f"the browser host {host}'s address {address!r} (from {var}) is not a host name or address: "
                        "ssh is not called with it (a leading '-' would be read as an option)",
                  f"set {var} to the VM's name or address (letters, digits, '.', '-' and ':', beginning with a letter "
                  "or digit)" + (" in .env" if var == "SCOUT_VM_HOST" else ""))


def _alt_said(x: HostTry) -> str:
    """One alternate that was tried and is not used, and why."""
    said = {"helper-missing": "connects, but has no helper", "helper-error": "connects, but its helper fails"}
    if x.ssh.kind == "not-tried":
        why = x.ssh.err
    elif x.ssh.kind in said:
        why = said[x.ssh.kind]
    else:
        why = _first_line(x.ssh.err.splitlines()[-1] if x.ssh.err else x.ssh.kind)
    return f"{x.vm_host} ({x.ssh.kind}): {why}"


def _p_vm_ssh(ctx: Context) -> Result:
    v = vm(ctx)
    if not v.applies:
        return Result(SKIP, f"skipped: {v.reason}")
    if v.bad:
        return _bad_address(v)
    note = ""
    if v.refused:
        note += f" SCOUT_VM_HOST_ALTERNATES: ignored {', '.join(map(repr, v.refused))} (not a host name)."
    if v.unused:
        note += (f" SCOUT_VM_HOST_ALTERNATES: {', '.join(v.unused)} change no browser host (its address does not "
                 "come from SCOUT_VM_HOST).")
    t = v.report
    values = _ssh_values(ctx, t)
    if t.ssh.kind == "no-ssh":
        return Result(FAIL, "no ssh command on this machine: Scout reaches the browser VM with OpenSSH",
                      "install the OpenSSH client, or set SCOUT_WHERE=local in .env")
    if v.stopped:
        values.update(_host_key_values(ctx, t))
        hint = explain(t.ssh.err, "ssh", **values)
        alt = " (this is the alternate SCOUT_VM_HOST=" + t.vm_host + ")" if t.vm_host else ""
        return Result(FAIL, f"ssh {t.host.target}{alt}: {hint.cause}. No alternate is tried after a changed host "
                            f"key.{note}", hint.fix)
    if v.passed and v.chosen:
        first = next((x for x in v.tries if x.vm_host is None and not x.passed), v.tries[0])
        why = _ssh_failure(ctx, first)[0]
        return Result(WARN, f"the browser host as configured failed: {why} The alternate SCOUT_VM_HOST={v.chosen} "
                            f"answers in batch mode with Scout's key: it is used for this run "
                            f"(SCOUT_VM_HOST_ALTERNATES).{note}",
                      f"if the VM moved for good, set SCOUT_VM_HOST={v.chosen} in .env", use={"SCOUT_VM_HOST": v.chosen})
    alts = [x for x in v.tries if x.vm_host is not None]
    tried = (" Alternates tried (SCOUT_VM_HOST_ALTERNATES), none passed, so none is used and the run uses the host "
             "as configured: " + "; ".join(_alt_said(x) for x in alts) + ".") if alts else ""
    if t.ssh.connected:                   # every configured host connects (a helper problem is vm-helper's)
        return Result(WARN if note else OK, f"ssh {t.host.target} works in batch mode with {values['key']}."
                      f"{tried}{note}", "fix SCOUT_VM_HOST_ALTERNATES in .env" if v.refused else "")
    if t.ssh.kind == "not-tried":
        return Result(WARN, f"ssh {t.host.target}: {t.ssh.err}.{note}", "run `python -m scout doctor` to check it")
    detail, fix = _ssh_failure(ctx, t)
    return Result(FAIL, detail + tried + note, fix)


def _ssh_failure(ctx: Context, t: HostTry) -> tuple[str, str]:
    values = _ssh_values(ctx, t)
    hint = explain(t.ssh.err, "ssh", **values)
    detail = f"ssh {t.host.target} failed ({_first_line(t.ssh.err.splitlines()[-1] if t.ssh.err else t.ssh.kind)})"
    if hint:
        detail += f": {hint.cause}"
    fix = hint.fix if hint else "run the ssh line by hand to see why: " + cmd(
        "ssh", "-o", "BatchMode=yes", *t.host.ssh_opts, "--", t.host.target, "true")
    if hint is None or hint.name in ("dns", "no-route", "timeout", "refused"):
        return _with_tailscale(ctx, t.host.address, detail + ".", fix)
    return detail + ".", fix


def _helper_sha() -> str:
    return hashlib.sha256(HELPER.read_bytes()).hexdigest()


def _p_vm_helper(ctx: Context) -> Result:
    t = vm(ctx).report
    if t is None or not t.ssh.connected:
        return Result(SKIP, "skipped: the browser host was not reached (vm-ssh)")
    values = _ssh_values(ctx, t)
    fix = setup_fix(t.host.address)
    if t.ssh.kind in ("helper-missing", "helper-old"):
        hint = explain(t.ssh.err, "helper", **values)
        status = WARN if t.ssh.kind == "helper-old" else FAIL
        return Result(status, (hint.cause if hint else t.ssh.err[-200:]) + ".", fix)
    if t.ssh.kind == "helper-error":
        return Result(FAIL, f"the helper on {t.host.address} failed: {_first_line(t.ssh.err)}", fix)
    theirs, ours = t.ssh.info.get("sha256"), _helper_sha()
    if theirs != ours:
        return Result(WARN, f"the helper on {t.host.address} differs from deploy/browser-vm/scout-browser (sha256 "
                            f"{str(theirs)[:12]} there, {ours[:12]} here): setup.sh was not rerun after a change", fix)
    return Result(OK, f"the helper matches the repository's (sha256 {ours[:12]})")


def _p_desktop(ctx: Context) -> Result:
    from . import desktop
    t = vm(ctx).report
    fix = setup_fix(t.host.address)
    if t.ssh.kind == "helper-old":
        return Result(SKIP, "skipped: the installed helper cannot tell (it is older than the repository's)")
    info = t.ssh.info
    if not info.get("podman"):
        return Result(WARN, "podman is not installed on the VM: the disposable desktop cannot start", fix)
    if info.get("desktop_image") is None:
        return Result(WARN, "the VM could not say whether the desktop image is there", fix)
    first_use = (f"nothing to do: the first desktop_open builds it as the Scout user, without sudo (about "
                 f"{desktop.BUILD_ESTIMATE})")
    if not info["desktop_image"]:
        return Result(WARN, f"the {info.get('image', 'scout-desktop')} image is missing on the VM: it will be built "
                            "on first use", first_use)
    try:                                       # V2 C4: is it the image of this repository's deploy/desktop/?
        state, detail = desktop.image_state(t.host, timeout=SSH_SECONDS,   # the tag desktop-start runs
                                            image=info.get("image") or desktop.IMAGE)
    except desktop.DesktopImageError as e:
        return Result(WARN, f"podman and the {info.get('image', 'scout-desktop')} image are there, but its label "
                            f"could not be read: {e}", fix)
    if state != "current":
        return Result(WARN, f"{detail}: it will be built on first use", first_use)
    return Result(OK, f"podman and the {info.get('image', 'scout-desktop')} image are there and match deploy/desktop/ "
                      "(nothing was started)")


def _p_local_desktop(ctx: Context) -> Result:
    """V2 C11/C12: your own desktop, only when it is asked for (--desktop local, a task's, SCOUT_DESKTOP=local), by
    this machine's platform (scout/computer/local.py's LOCAL_PLATFORMS): on Linux the session (X11, not Wayland), the X
    display, the accessibility bus, the input monitor; on macOS the PyObjC extra and the three permissions
    (Accessibility, Screen Recording, Input Monitoring: each one missing is named with where to grant it), the input
    tap; then SCOUT_COMPUTER_DRIVE. Nothing is bound, captured or posted, and no permission is asked for."""
    from .computer import local as computer_local
    want = (ctx.desktop or os.environ.get("SCOUT_DESKTOP") or "vm").strip().lower()
    if want != "local":
        return Result(SKIP, f"skipped: the desktop is {want} (the VM's disposable one); `python -m scout doctor "
                            "--desktop local` checks your own")
    checks = ctx.memo("local-desktop", computer_local.preflight)
    bad = [c for c in checks if not c.ok]
    if bad:
        return Result(FAIL, "; ".join(f"{c.name}: {c.detail}" for c in bad),
                      " ".join(f"{c.name}: {c.fix}." if len(bad) > 1 else c.fix for c in bad if c.fix))
    return Result(OK, "; ".join(c.detail for c in checks))


def _p_vm_manage(ctx: Context) -> Result:
    """V2 N13: the drift scout/vms.py finds on the VMs it manages (every check of its DRIFT table, read only, N9's own
    ssh answer reused), and the command that repairs it. Nothing is repaired here."""
    from . import vms
    status, detail, fix = vms.doctor_result(ctx)
    return Result(status, detail, fix)


def _tor_choice(ctx: Context, cfg) -> tuple[bool | None, str]:
    """Whether Tor is among the routes to check (V2 N1: SCOUT_ROUTES, else SCOUT_TOR's short form)."""
    from . import routes
    if ctx.tor is not None:
        return ctx.tor, "as asked"
    try:
        chosen = routes.setting(cfg.search.tor)
    except routes.RouteError as e:
        return None, str(e)[:120]
    if chosen is None:
        return None, "SCOUT_TOR=ask"
    where = (f"SCOUT_ROUTES={','.join(chosen)}" if os.environ.get("SCOUT_ROUTES", "").strip()
             else f"SCOUT_TOR={cfg.search.tor}")
    return routes.TOR in chosen, where


def _socks_greets(url: str) -> str | None:
    """None when a SOCKS5 server answers the greeting (no authentication); else what happened. Nothing is sent
    through it: no request leaves through Tor here."""
    from .routes import socks_greets
    return socks_greets(url, TOR_SECONDS)


LOCAL_TOR_FIX = ("start tor on this machine (`brew services start tor` on macOS, `sudo systemctl start tor` on Linux) "
                 "so that it listens where profile {profile}'s proxy says ({where})")
VM_TOR_FIX = ("on the VM ({host}): `systemctl status tor` (setup.sh enables it: `sudo systemctl enable --now tor`); a "
              "task with Tor on stops until it answers and never falls back to direct")


def _p_tor(ctx: Context) -> Result:
    """The Tor route, through the host a run really uses: the alternate in use, the VM as configured, or this machine
    for a local Tor profile. Only when that host connected (vm-ssh); else skipped."""
    from .net import TorUnavailable, tor_proxy_url
    cfg = browser_config(ctx)
    on, why = _tor_choice(ctx, cfg)
    if on is False:
        return Result(SKIP, f"skipped: Tor is off ({why}): nothing to check; the choice is never changed here")
    if on is None:
        return Result(SKIP, "skipped: SCOUT_TOR=ask: the choice is made per task; `python -m scout doctor --tor` (or "
                            "--task <id>) checks the Tor route")
    name = cfg.search.tor_profile
    if not name:
        return Result(FAIL, f"Tor is on ({why}), but no Tor profile is configured for SCOUT_WHERE={cfg.search.where}. "
                            "A task with Tor on stops (TorUnavailable); it never falls back to direct",
                      "set search.tor_profile (or search.local_tor_profile for SCOUT_WHERE=local) in "
                      "config/browsers.yaml")
    profile = cfg.profiles[name]
    proxy = urlparse(profile.proxy or "")
    socks_at = f"{proxy.hostname}:{proxy.port}" if proxy.hostname else "its SOCKS port"
    use: dict[str, str] = {}
    if profile.host.kind == "local":
        host = "this machine"
        tor_fix = LOCAL_TOR_FIX.format(profile=name, where=socks_at)
    else:
        v = vm(ctx)
        t = v.try_for(profile.host.name) if v.applies and not v.bad else None
        if v.stopped or t is None or not t.ssh.connected:
            where = f": {t.host.address}" if t is not None else ""
            return Result(SKIP, f"skipped: the browser host does not answer (vm-ssh{where}): the Tor route goes "
                                "through it")
        host = t.host.address
        use = {"SCOUT_VM_HOST": v.chosen} if v.passed and v.chosen else {}
        tor_fix = VM_TOR_FIX.format(host=host)
    try:
        with _env(use), tor_proxy_url() as url:
            problem = _socks_greets(url)
    except TorUnavailable as e:
        problem = str(e)
    via = f"{host}'s tor" + (f", the alternate SCOUT_VM_HOST={use['SCOUT_VM_HOST']}" if use else "")
    if problem is None:
        return Result(OK, f"the Tor route answers (SOCKS5 through {via}; {why}; nothing was sent through it)")
    hint = explain(problem, "tor", host=host, var="SCOUT_VM_HOST", what="tor", where=f"{host} ({socks_at})",
                   tor_fix=tor_fix)
    return Result(FAIL, f"the Tor route through {via} does not answer ({_first_line(problem)})"
                  + (f": {hint.cause}" if hint else "") + ". A task with Tor on stops (TorUnavailable); it never "
                  "falls back to direct", tor_fix)


def _vpn_choice(ctx: Context, cfg) -> tuple[bool | None, str]:
    """Whether the vpn is among the routes to check (V2 N2): a task's routes, else SCOUT_ROUTES / SCOUT_TOR."""
    from . import routes
    if ctx.routes is not None:
        return routes.VPN in ctx.routes, f"the task's routes {','.join(ctx.routes)}"
    try:
        chosen = routes.setting(cfg.search.tor)
    except routes.RouteError as e:
        return None, str(e)[:120]
    if chosen is None:
        return None, "SCOUT_TOR=ask"
    where = (f"SCOUT_ROUTES={','.join(chosen)}" if os.environ.get("SCOUT_ROUTES", "").strip()
             else f"SCOUT_TOR={cfg.search.tor}")
    return routes.VPN in chosen, where


def _p_vpn(ctx: Context) -> Result:
    """V2 N2: the vpn route, only when it is among the routes: the two podman secrets by name (never their values),
    the pinned image, the container's state, configuration and tunnel, and the proxy answering one CONNECT through
    the SSH tunnel (to its own loopback: nothing reaches a third-party site). Nothing is started, pulled or changed:
    a run's start check does that by itself."""
    from . import vpn
    cfg = browser_config(ctx)
    on, why = _vpn_choice(ctx, cfg)
    if on is False:
        return Result(SKIP, f"skipped: the vpn is not among the routes ({why}): nothing to check")
    if on is None:
        return Result(SKIP, f"skipped: {why}: the routes are chosen per task; `python -m scout doctor --task <id>` "
                            "checks a task's vpn route")
    try:
        host = vpn.vpn_host(cfg)
    except vpn.VpnUnavailable as e:
        return Result(FAIL, f"the vpn is among the routes ({why}), but {_first_line(str(e)).split('; fix: ')[0]}",
                      str(e).split("; fix: ", 1)[-1])
    v = vm(ctx)
    t = v.try_for(host.name) if v.applies and not v.bad else None
    if v.stopped or t is None or not t.ssh.connected:
        return Result(SKIP, "skipped: the browser host does not answer (vm-ssh): the VPN container runs there")
    use = {"SCOUT_VM_HOST": v.chosen} if v.passed and v.chosen else {}

    def failed(e: Exception) -> Result:
        text = str(e)
        cause, _, fix = text.partition("; fix: ")
        return Result(FAIL, f"the vpn route cannot be used ({cause[:400]}). A task with the vpn alone stops "
                            "(route-down); it never goes another route", fix or "run `python scripts/vpn_check.py`")
    try:
        with _env(use):
            host = vpn.vpn_host(load_cfg_again(ctx, use))
            if ctx.vpn_region:
                if not vpn.canonical(ctx.vpn_region):
                    return Result(FAIL, f"--region {ctx.vpn_region[:40]!r} is not a region the pinned gluetun "
                                  "image knows", f"one of: {', '.join(vpn.closest(ctx.vpn_region))}")
                choice = vpn.Choice(vpn.canonical(ctx.vpn_region), "asked", "--region")
            else:
                choice = vpn.choose(ctx.task, host, learn=False)      # never a request from the VM here
            region = choice.region
            st = vpn.state(host, region=region, with_log=True)
            if st.missing_secrets:
                return Result(FAIL, f"the VPN's credentials are not on the VM (no podman secret "
                                    f"{' or '.join(st.missing_secrets)}; only their names were read)",
                              vpn.secret_fix(host, st.missing_secrets))
            if not st.running or not st.image:
                return Result(WARN, f"{st.shown()}: a task's start check pulls and starts it by itself (about a "
                                    "minute)", "nothing to do; or `python scripts/vpn_check.py` to start it now")
            if not st.up:
                f = st.failure()
                if f is not None:
                    return Result(FAIL, f"the VPN container runs but did not connect: {f.cause}", vpn._fix(f, host))
                return Result(FAIL, f"{st.shown()} (PIA did not connect yet, or it is reconnecting)",
                              "run `python scripts/vpn_check.py`, or read `podman logs scout-vpn` on the VM")
            with vpn.proxy_url(host, vpn.port_for(region)) as url:
                problem = vpn.connect_check(url)
    except vpn.VpnUnavailable as e:
        return failed(e)
    if problem is not None:
        return Result(FAIL, f"the VPN proxy does not answer through the tunnel ({problem})",
                      f"run `python scripts/vpn_check.py`; on the VM `podman ps` shows whether "
                      f"{vpn.container_name(region)} publishes 127.0.0.1:{vpn.port_for(region)}")
    note = "" if st.current else " (with an older configuration: the next task's start check starts it again)"
    return Result(OK if st.current else WARN, f"the vpn route answers: {st.shown()}{note}; the proxy answered one "
                                              f"CONNECT through the tunnel ({why}; {choice.said()}; no secret was "
                                              "read, nothing was sent to another site)")


def load_cfg_again(ctx: Context, use: dict[str, str]):
    """The browser config as a run with these values (an alternate VM host) reads it."""
    return browser_config(ctx, use.get("SCOUT_VM_HOST"))


def _p_local_browser(ctx: Context) -> Result:
    import httpx
    from .browser.hosts import BrowserHostError, local_binary
    cfg = browser_config(ctx)
    if cfg.search.where != "local":
        return Result(SKIP, f"skipped: SCOUT_WHERE is {cfg.search.where}: the browsers run on the VM")
    seen = []
    for name in (cfg.search.profile, cfg.search.tor_profile):
        if not name:
            continue
        p = cfg.profiles[name]
        try:
            binary = local_binary(p.browser, None)
        except BrowserHostError as e:
            return Result(FAIL, f"profile {name}: {e}", f"install {p.browser}, or set another browser for {name} in "
                                                        "config/browsers.yaml")
        state = "the browser starts on first use"
        if p.port:
            with socket.socket() as s:
                s.settimeout(0.5)
                listening = s.connect_ex(("127.0.0.1", p.port)) == 0
            if listening:
                try:
                    httpx.get(f"http://127.0.0.1:{p.port}/json/version", timeout=1.0).raise_for_status()
                    state = f"a browser already listens on {p.port} (it is reused)"
                except httpx.HTTPError:
                    return Result(FAIL, f"profile {name}: something that is not a browser listens on "
                                        f"127.0.0.1:{p.port}",
                                  f"stop what listens there, or give {name} another port in config/browsers.yaml")
        seen.append(f"{name}: {Path(binary).name}, {state}")
    return Result(OK, "; ".join(seen) + " (no desktop locally)")


def _p_tailscale(ctx: Context) -> Result:
    st = _tailscale(ctx)
    if not st["cmd"]:
        return Result(SKIP, "skipped: no tailscale command on this machine: the tailnet checks are skipped (a setup "
                            "without Tailscale needs none)")
    addresses = []
    try:
        cfg = browser_config(ctx)
        addresses = [h.address for h in _ssh_hosts(cfg)]
    except Exception:  # noqa: BLE001 - the browser-config probe reports it
        pass
    try:
        server = urlparse(settings(ctx).base_url).hostname
        if server and server not in addresses:
            addresses.append(server)
    except ValueError:                    # the settings probe reports it
        pass
    hints = [h for a in addresses or [""] for h in _tailscale_hints(ctx, a)]
    if hints:
        failed = any(ctx.results.get(n, Result(OK, "")).status == FAIL for n in ("model-server", "vm-name", "vm-ssh"))
        return Result(FAIL if failed else WARN, "; ".join(h.cause for h in dict.fromkeys(hints)),
                      "; ".join(dict.fromkeys(h.fix for h in hints)))
    if st.get("skipped"):
        return Result(SKIP, f"skipped: `tailscale status` {st['skipped']}")
    if st.get("failed"):                  # a timeout or an exit code with a text no cause knows: never OK
        return Result(WARN, f"{st['failed']}: the tailnet's state is unknown",
                      "run `tailscale status` by hand; start or sign in to Tailscale if it says so")
    online = [a for a in addresses if _peer_line(st["text"], a)]
    return Result(OK, "running" + (f"; {', '.join(online)} online in the tailnet" if online else ""))


def _p_scout_home(ctx: Context) -> Result:
    from .config import HomeError, scout_home
    try:
        home = scout_home(create=False)
    except HomeError as e:
        return Result(FAIL, str(e), "set SCOUT_HOME in .env to a folder outside the checkout")
    if not home.exists() and not home.is_symlink():
        return Result(OK, f"{home} is not made yet: the first `scout vault add` or `scout profile add` makes it")
    if not home.is_dir():
        return Result(FAIL, f"{home} is there, but it is not a folder: Scout cannot keep its vault or site profiles "
                            "in it", "move that file away, or set SCOUT_HOME in .env to a folder outside the checkout")
    mode = home.stat().st_mode & 0o777
    wrong = []
    if mode & 0o700 != 0o700:
        wrong.append("Scout itself cannot read, write or enter it")
    if mode & 0o077:
        wrong.append("others can reach Scout's personal files")
    if wrong:
        return Result(WARN, f"{home} is mode {mode:03o}: {' and '.join(wrong)}", f"`{cmd('chmod', '700', home)}`")
    return Result(OK, f"{home} (mode {mode:03o})")


def _p_vault(ctx: Context) -> Result:
    from . import vault
    from .config import HomeError
    try:
        path = vault.vault_path()
    except HomeError as e:
        return Result(FAIL, str(e), "set SCOUT_VAULT_FILE (or SCOUT_HOME) in .env to a path outside the checkout")
    sources = []
    for src in vault.KEY_SOURCES:
        if src.present is None:
            sources.append((src.name, None, "cannot be told without reading it"))
            continue
        try:
            usable, seen = src.present()
        except Exception as e:  # noqa: BLE001
            usable, seen = False, f"could not be checked ({type(e).__name__})"
        sources.append((src.name, usable, seen))
    said = "; ".join(f"{n}: {s}" for n, _, s in sources)
    usable = any(u for _, u, _ in sources)
    unknown = any(u is None for _, u, _ in sources)
    tail = f" Key sources: {said} (the key and the entries are never read here)."
    if not path.exists():
        if not usable and not unknown:
            return Result(WARN, f"no vault yet ({path}), and no key source can hold a key.{tail}",
                          "set SCOUT_VAULT_KEY in .env (docs/SETUP.md §4.5) before the first `scout vault add`")
        return Result(OK, f"no vault yet ({path}): `python -m scout vault add <site>` makes it.{tail}")
    if not usable and not unknown:
        return Result(FAIL, f"the vault {path} exists, but no key source is available: nothing in it can be read.{tail}",
                      "set SCOUT_VAULT_KEY in .env to the key printed when the vault was made, or unlock the OS "
                      "keyring that holds it")
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        return Result(WARN, f"the vault {path} is mode {mode:03o}.{tail}", f"`{cmd('chmod', '600', path)}`")
    return Result(OK, f"the vault {path} is there.{tail}")


# -- the table ------------------------------------------------------------------------------------------------------

PROBES: tuple[Probe, ...] = (
    Probe("settings", "the .env settings", _p_settings, startup="stop"),
    Probe("model-server", "the model server at STRATA_BASE_URL (or LITELLM_BASE_URL)", _p_model_server,
          startup="stop", after=("settings",)),
    Probe("api-key", "the model server answering", _p_api_key, startup="stop", after=("model-server",)),
    Probe("model", "the model server accepting the key", _p_model, startup="stop", after=("api-key",)),
    Probe("answer-budget", "the model a run uses (one short call)", _p_answer_budget, after=("model",)),
    Probe("strata-pin", "Strata's /props and /health; evals/strata_pin.json", _p_strata_pin, startup="note",
          after=("api-key",)),
    Probe("abilities", "the model a run uses (a few short calls, once per model: $SCOUT_HOME/models.json)",
          _p_abilities, startup="stop", after=("model",)),
    Probe("browser-config", "config/browsers.yaml and the site profiles", _p_browser_config, startup="note"),
    Probe("vm-name", "SCOUT_WHERE=vm; a name lookup", _p_vm_name, startup="note", after=("browser-config",)),
    Probe("vm-ssh", "SCOUT_WHERE=vm; ssh and Scout's key", _p_vm_ssh, startup="note", after=("browser-config",)),
    Probe("vm-helper", "ssh to the browser host", _p_vm_helper, startup="note", after=("vm-ssh",)),
    Probe("desktop", "the helper's version answer", _p_desktop, after=("vm-helper",)),
    Probe("vm-manage", "config/vms.yaml and the hypervisor (SCOUT_HYPERVISOR_HOST); read only", _p_vm_manage,
          after=("browser-config",)),
    Probe("tor", "the Tor choice on (--tor, --task, SCOUT_TOR=on)", _p_tor, after=("browser-config",)),
    Probe("vpn", "the vpn among the routes (--task, SCOUT_ROUTES)", _p_vpn, after=("browser-config",)),
    Probe("local-browser", "SCOUT_WHERE=local", _p_local_browser, startup="note", after=("browser-config",)),
    Probe("local-desktop", "--desktop local (or SCOUT_DESKTOP=local, a task's); this machine's own desktop (X11 "
                           "on Linux; the three permissions on macOS)",
          _p_local_desktop, startup="note"),
    Probe("tailscale", "the tailscale command", _p_tailscale),
    Probe("scout-home", "SCOUT_HOME", _p_scout_home),
    Probe("vault", "SCOUT_HOME; the vault's key sources (never read)", _p_vault, after=("scout-home",)),
)


# -- the startup subset and the output ------------------------------------------------------------------------------

# Why a run uses a value other than .env's, by variable (StartupReport's note); anything else is an alternate listed.
USE_WHY = {"STRATA_MODEL": "the model the server serves, picked by scout/models.py"}


@dataclass
class StartupReport:
    problem: str | None = None                       # a probe marked "stop" failed: the run does not start
    notes: list[str] = field(default_factory=list)   # WARN and FAIL of the others: printed, the run goes on
    use: dict[str, str] = field(default_factory=dict)   # the alternates in use for this run
    listing: list | None = None                      # the model list, for the token-budget probe
    slots: int | None = None                         # V2 N8: the engine's slots, from the Strata fingerprint
    abilities: Any = None                            # V2 N10: the models.Abilities of the model the run uses
    ctx: Any = field(default=None, repr=False)       # V2 N13: the probes' context (its VM answers are reused)


def startup(ctx: Context | None = None) -> StartupReport:
    """Before a task's first step (`run`, `resume`): the probes marked `startup`. A FAIL of one marked "stop" is the
    problem (its cause and fix); the others' WARN and FAIL are notes. An alternate the user listed that passed is set
    in this process's environment for this run (never in .env), and a note says so."""
    from .startup import CHECK_SECONDS
    ctx = ctx or Context(http_seconds=CHECK_SECONDS)
    if ctx.vm_seconds is None:            # a VM that is down never holds up a run that needs no browser for long
        ctx.vm_seconds = STARTUP_VM_SECONDS
    report = StartupReport(ctx=ctx)
    chosen = tuple(p for p in PROBES if p.startup)
    for p, r in run(ctx, chosen):
        if r.status == FAIL and p.startup == "stop":
            report.problem = r.detail.rstrip(".") + "." + (f" Fix: {r.fix}." if r.fix else "")
            return report
        if r.status in (WARN, FAIL):
            report.notes.append(f"{p.name}: {r.detail.rstrip('.')}." + (f" Fix: {r.fix}." if r.fix else ""))
        report.use.update(r.use)
    for var, value in report.use.items():
        os.environ[var] = value
        why = USE_WHY.get(var, "an alternate you listed")
        report.notes.append(f"this run uses {var}={value} ({why}; .env is unchanged).")
    if "model" in ctx.cache:
        report.listing = ctx.cache["model"].answer.listing
    report.abilities = ctx.cache.get("abilities")
    slots = (ctx.cache.get("fingerprint") or {}).get("slots")
    if isinstance(slots, int) and not isinstance(slots, bool) and slots > 0:
        report.slots = slots
    return report


def line(p: Probe, r: Result) -> str:
    """One line per probe, as the repository's checks print (AGENTS.md §6)."""
    text = f"  {r.status:<5} {p.name:<15} {r.detail}"
    if r.fix and r.status in (WARN, FAIL):
        text += f" Fix: {r.fix}."
    return text


def as_json(results: list[tuple[Probe, Result]]) -> dict:
    use: dict[str, str] = {}
    for _, r in results:
        use.update(r.use)
    return {"ok": not any(r.status == FAIL for _, r in results),
            "probes": [{"name": p.name, "needs": p.needs, "status": r.status, "detail": r.detail, "fix": r.fix,
                        "use": r.use} for p, r in results],
            "use": use}
