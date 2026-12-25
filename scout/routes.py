"""V2 N1: routes. How a task's requests leave this machine: through Tor, through a VPN (N2), or directly.

The person lists the routes a task may use, in order (`SCOUT_ROUTES=tor,direct`; `SCOUT_TOR` stays as a short form:
`on` = tor, `off` = direct, `prefer` = tor,direct, `ask` = ask per task). The answer is fixed per task in its record
(`TaskRecord.routes`, `run/resume --routes`), like the Tor choice was. Scout never uses a route that is not listed.

- `ROUTES`, one table: each route's name, how a request leaves, how its cheap check works, its browser profile (the
  `search` key of config/browsers.yaml naming it) and whether it is built. V2 N2: `vpn` is PIA on the browser VM
  (scout/vpn.py: gluetun in its own network namespace, an HTTP proxy on the VM's 127.0.0.1 only, reached through
  an SSH tunnel; the browser profile `research-vpn` on the VM uses it directly).
- `scout.net.http_client(routes)` opens every listed route that can be opened and picks, per request, the first
  listed route not known to be bad for that host (`Verdicts.order`). With `tor` alone every guarantee of rule 10
  stays: nothing ever goes direct, and a Tor route that cannot be opened is `TorUnavailable`, which stops the task.
- `Verdicts`: per host and route, whether it worked or failed, the evidence and when, with a time limit on each
  verdict (`WORKED_SECONDS`, `FAILED_SECONDS`), kept in the task record (`TaskRecord.route_verdicts`). The host `*`
  is the route as a whole (its start check).
- `start_check(rec)`: one cheap check per listed route when a run starts (Tor: the SOCKS5 greeting through the
  tunnel, as `scout doctor` does; direct: nothing to open; vpn: the container ensured and one CONNECT through the
  tunnel). A route that fails it is not used in that run; with none left the run stops (`RouteUnavailable`;
  `TorUnavailable` when Tor was listed, `VpnUnavailable` when the vpn was).
- The browser follows the same choice: a run's browser goes the first listed route that has a browser profile and
  passed its check (`browser_route`, kept in `state["browser_route"]` for the run); `research` (direct),
  `research-tor` (tor), `research-vpn` (vpn, `search.vpn_profile`).
"""

from __future__ import annotations

import os
import socket
import threading
import time
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import urlparse

import httpx

TOR, VPN, DIRECT = "tor", "vpn", "direct"
ASK = "ask"
ANY_HOST = "*"                       # a verdict on the route as a whole (its start check), for every host

WORKED_SECONDS = 6 * 3600            # a route that worked for a host is trusted this long
FAILED_SECONDS = 30 * 60             # a route that failed for a host is passed over this long, then tried again
MAX_VERDICTS = 400                   # the table keeps at most this many (the oldest go first)
MAX_DEAD_PATHS = 100                 # N3: paths that answered 404 or 410, kept per task for the route notes
DEAD_STATUS = frozenset({404, 410})
EVIDENCE_CHARS = 200
CHECK_SECONDS = 8.0                  # a start check's own time limit
REFUSAL_STATUS = frozenset({403, 429, 451})   # an answer that says "not from here": the next listed route may do
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})   # requests sent again on the next route within one call
VPN_PROFILE = "research-vpn"         # N2: the vpn route's browser profile (search.vpn_profile)
# N2: the task record a route is opened or checked for (None: no task), set around `open` and `check` in the thread
# that calls them (http_client, check_routes): the vpn route reads the task's region from it.
TASK: ContextVar[Any] = ContextVar("route_task", default=None)


@contextmanager
def for_task(rec: Any):
    token = TASK.set(rec)
    try:
        yield
    finally:
        TASK.reset(token)


class RouteError(ValueError):
    """A route setting or flag that cannot be read; the message names the setting and the fix."""


class RouteUnavailable(RuntimeError):
    """No listed route could be used. Scout never takes a route that is not listed."""


class VpnUnavailable(RouteUnavailable):
    """V2 N2: the vpn route cannot be used (the container, its tunnel or the SSH tunnel to its proxy). Never another
    route instead, unless the task lists it."""


# -- the table --------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Route:
    name: str
    meaning: str
    leaves: str                       # how a request leaves this machine
    check_doc: str                    # how its cheap check works
    profile_key: str | None           # the field of browser.config.SearchConfig naming its browser profile
    built: bool                       # False: declared, not usable yet (its check says why)
    open: Callable[[ExitStack], Any]  # opens what it needs; the proxy URL (None: no proxy) or a transport (vpn)
    check: Callable[[], str | None]   # None when it answers; else the problem with the fix
    timeout: httpx.Timeout = field(default_factory=lambda: httpx.Timeout(30.0, connect=15.0))
    attempts: int = 4                 # retries on this route when it is the last listed one
    max_elapsed: float = 90.0

    @property
    def browser(self) -> bool:
        return self.built and self.profile_key is not None


def _open_tor(stack: ExitStack) -> str:
    from . import net
    return stack.enter_context(net.tor_proxy_url())


def _check_tor() -> str | None:
    from . import net
    try:
        with net.tor_proxy_url() as url:
            return socks_greets(url, CHECK_SECONDS)
    except net.TorUnavailable as e:
        return str(e)


def _open_vpn(stack: ExitStack) -> str:
    from . import vpn
    return vpn.open_route(stack)


def _check_vpn() -> str | None:
    from . import vpn
    return vpn.check_route()


def _open_direct(stack: ExitStack) -> None:
    return None


ROUTES: dict[str, Route] = {r.name: r for r in (
    Route(TOR, "through the Tor network", "SOCKS5 with remote DNS over an SSH tunnel to the tor service of the Tor "
          "profile's host (the browser VM, or this machine for a local Tor profile)",
          "the SOCKS5 greeting through the tunnel, as `scout doctor` does; nothing is sent through it",
          "tor_profile", True, _open_tor, _check_tor, httpx.Timeout(60.0, connect=30.0), attempts=5,
          max_elapsed=180.0),
    Route(VPN, "through a VPN (PIA on the browser VM)", "an HTTP proxy (CONNECT carries the host name: no DNS here) "
          "on the VM's 127.0.0.1, reached through an SSH tunnel; the container (scout/vpn.py) leaves through PIA only",
          "the container ensured (secrets by name, the pinned image, the configuration label, the tunnel up), then "
          "one CONNECT through the SSH tunnel that the proxy accepts or refuses; nothing reaches a third-party site",
          "vpn_profile", True, _open_vpn, _check_vpn, httpx.Timeout(45.0, connect=20.0), attempts=4,
          max_elapsed=120.0),
    Route(DIRECT, "directly", "from this machine, with its own address", "nothing to open: always available",
          "profile", True, _open_direct, lambda: None),
)}

SHORT_FORMS: dict[str, tuple[str, ...]] = {"on": (TOR,), "off": (DIRECT,), "prefer": (TOR, DIRECT)}


# -- settings and flags -----------------------------------------------------------------------------------------------

def parse(text: str, *, source: str = "SCOUT_ROUTES") -> list[str] | None:
    """An ordered route list from a setting or a flag: names of ROUTES joined by commas, or a short form
    (SHORT_FORMS), or `ask` (None: ask per task). A name twice, an unknown one or an empty list is a RouteError."""
    raw = (text or "").strip().lower()
    if raw == ASK:
        return None
    if raw in SHORT_FORMS:
        return list(SHORT_FORMS[raw])
    names = [n.strip() for n in raw.replace(" ", ",").split(",") if n.strip()]
    known = ", ".join(ROUTES)
    forms = ", ".join(f"{k} = {','.join(v)}" for k, v in SHORT_FORMS.items())
    if not names:
        raise RouteError(f"{source} is empty. Fix: an ordered list from {known} (e.g. tor,direct), or {forms}, or ask")
    bad = [n for n in names if n not in ROUTES]
    if bad:
        raise RouteError(f"{source}: unknown route {bad[0][:20]!r}. Fix: an ordered list from {known} "
                         f"(e.g. tor,direct), or {forms}, or ask")
    if len(set(names)) != len(names):
        raise RouteError(f"{source} names a route twice ({raw[:40]}). Fix: each route once, in the order to try them")
    return names


def normalise(value: Any) -> list[str] | None:
    """What callers pass for a task's routes: a list of names, a comma text, or the old Tor bool (True = tor,
    False = direct). None stays None (not decided)."""
    if value is None:
        return None
    if isinstance(value, bool):
        return [TOR] if value else [DIRECT]
    if isinstance(value, str):
        out = parse(value, source="routes")
        if out is None:
            raise RouteError("routes: ask is a setting, not a task's routes. Fix: name the routes")
        return out
    names = [str(n) for n in value]
    return parse(",".join(names), source="routes") if names else parse("", source="routes")


def setting(tor_mode: str | None = None) -> list[str] | None:
    """The routes of a new task from the settings: SCOUT_ROUTES when set, else SCOUT_TOR's short form (`tor_mode`,
    as config/browsers.yaml read it). None: ask per task. Both set and meaning different routes is a RouteError."""
    if tor_mode is None:
        from .browser.config import load_browser_config
        tor_mode = load_browser_config().search.tor        # it reads .env too (never over the environment)
    raw = os.environ.get("SCOUT_ROUTES", "").strip()
    if not raw:
        return parse(tor_mode or ASK, source="SCOUT_TOR")
    routes = parse(raw, source="SCOUT_ROUTES")
    tor_env = os.environ.get("SCOUT_TOR", "").strip().lower()
    if tor_env and tor_env != ASK and parse(tor_env, source="SCOUT_TOR") != routes:
        raise RouteError(f"SCOUT_ROUTES={raw[:40]} and SCOUT_TOR={tor_env[:10]} name different routes. Fix: set one "
                         "of them (SCOUT_ROUTES is the full form; SCOUT_TOR on/off/prefer its short form)")
    return routes


def from_flags(routes: str | None, tor: bool | None) -> list[str] | None:
    """`--routes LIST` and its short forms `--tor` (= tor) and `--no-tor` (= direct); both given and different is a
    RouteError."""
    given = parse(routes, source="--routes") if routes is not None else None
    if routes is not None and given is None:
        raise RouteError("--routes ask: give the routes, or leave the flag out to be asked")
    short = normalise(tor)
    if given is not None and short is not None and given != short:
        raise RouteError(f"--routes {','.join(given)} and {'--tor' if tor else '--no-tor'} disagree. Fix: give one")
    return given if given is not None else short


def shown(routes: Sequence[str] | None) -> str:
    """A task's routes as messages name them: the old words for the two short forms."""
    if not routes:
        return "no routes chosen"
    if list(routes) == [TOR]:
        return "Tor on"
    if list(routes) == [DIRECT]:
        return "Tor off"
    return "routes " + ", ".join(routes)


def flag(routes: Sequence[str]) -> str:
    if list(routes) == [TOR]:
        return "--tor"
    if list(routes) == [DIRECT]:
        return "--no-tor"
    return "--routes " + ",".join(routes)


def tor_only(routes: Sequence[str] | None) -> bool:
    return list(routes or ()) == [TOR]


def allows_direct(routes: Sequence[str] | None) -> bool:
    """Whether something that can only go directly (the desktop container, an IMAP mailbox) may be used."""
    return DIRECT in (routes or ())


# -- verdicts ---------------------------------------------------------------------------------------------------------

class Verdicts:
    """Per host and route: worked or failed, the evidence, when, and until when the verdict holds. Backed by a list
    of dicts (the task record's `route_verdicts`), one entry per host and route; an entry is replaced, never changed
    in place, so saving the record while another thread records is safe. Thread-safe."""

    def __init__(self, rows: list[dict] | None = None, clock: Callable[[], float] = time.time,
                 paths: list[dict] | None = None, scrub: Callable[[str], str] = str):
        self.scrub = scrub
        self.rows = rows if rows is not None else []
        self.paths = paths if paths is not None else []      # N3: dead paths (404, 410), for the route notes
        self.clock = clock
        self._lock = threading.Lock()

    def dead_path(self, host: str, path: str, status: int) -> None:
        """N3: a GET that found nothing there (no query kept: only the path)."""
        row = {"host": (host or "").lower(), "path": self.scrub(path or "/")[:200], "status": int(status),
               "at": round(self.clock(), 3)}
        with self._lock:
            if any(r.get("host") == row["host"] and r.get("path") == row["path"] for r in self.paths):
                return
            if len(self.paths) < MAX_DEAD_PATHS:
                self.paths.append(row)

    def record(self, host: str, route: str, ok: bool, evidence: str, seconds: float | None = None,
               *, stop: int | None = None, refused: bool = False) -> dict:
        now = self.clock()
        hold = seconds if seconds is not None else (WORKED_SECONDS if ok else FAILED_SECONDS)
        row = {"host": (host or ANY_HOST).lower(), "route": route, "ok": bool(ok),
               "evidence": self.scrub(str(evidence))[:EVIDENCE_CHARS], "at": round(now, 3), "until": round(now + hold, 3)}
        if refused:
            row["refused"] = True
        if stop:
            row["stop"] = stop
        with self._lock:
            for i, r in enumerate(self.rows):
                if r.get("host") == row["host"] and r.get("route") == route:
                    self.rows[i] = row
                    break
            else:
                self.rows.append(row)
            if len(self.rows) > MAX_VERDICTS:              # the newest kept; one slice assignment, never a sort in place
                self.rows[:] = sorted(self.rows, key=lambda r: r.get("at") or 0)[-MAX_VERDICTS:]
        return row

    def current(self, host: str | None = None) -> list[dict]:
        """Verdicts still holding (for one host, its own and the route-wide ones)."""
        now = self.clock()
        with self._lock:
            rows = list(self.rows)
        want = None if host is None else {host.lower(), ANY_HOST}
        return [r for r in rows if (r.get("until") or 0) > now and (want is None or r.get("host") in want)]

    def verdict(self, host: str, route: str) -> dict | None:
        """The verdict that holds for this host and route: the host's own, else the route-wide one."""
        rows = {r.get("host"): r for r in self.current(host) if r.get("route") == route}
        return rows.get(host.lower()) or rows.get(ANY_HOST)

    def bad(self, host: str, route: str) -> bool:
        v = self.verdict(host, route)
        return v is not None and not v.get("ok")

    def unavailable(self, route: str) -> dict | None:
        """A failed route-wide verdict (its start check failed, or it could not be opened): not used meanwhile."""
        v = next((r for r in self.current(ANY_HOST) if r.get("route") == route and r.get("host") == ANY_HOST), None)
        return v if v is not None and not v.get("ok") else None

    def order(self, routes: Iterable[str], host: str) -> list[str]:
        """The listed routes to try for a host, in the listed order: those not known to be bad first, then the ones
        with a failed verdict (a verdict is evidence, not a ban: the list is never left)."""
        listed = list(routes)
        good = [r for r in listed if not self.bad(host, r)]
        return good + [r for r in listed if r not in good]


# -- the cheap checks at a run's start --------------------------------------------------------------------------------

def socks_greets(url: str, timeout: float = CHECK_SECONDS) -> str | None:
    """None when a SOCKS5 server answers the greeting (no authentication); else what happened. Nothing is sent
    through it."""
    u = urlparse(url)
    try:
        end = time.monotonic() + timeout
        with socket.create_connection((u.hostname, u.port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(b"\x05\x01\x00")
            reply = b""
            while len(reply) < 2:
                left = end - time.monotonic()
                if left <= 0:
                    return "SOCKS greeting timed out"
                s.settimeout(left)
                chunk = s.recv(2 - len(reply))
                if not chunk:
                    return "SOCKS greeting ended early (EOF)"
                reply += chunk
    except OSError as e:
        return f"{type(e).__name__}: {e}"
    if reply == b"\x05\x00":
        return None
    return "it answered nothing" if not reply else f"it did not answer as SOCKS5 ({reply!r})"


def check_routes(routes: Sequence[str], verdicts: Verdicts, rec: Any = None) -> dict[str, str | None]:
    """One cheap check per listed route (ROUTES[...].check, for the task `rec`: `TASK`); each answer becomes a
    route-wide verdict. Returns {route: problem or None}."""
    out: dict[str, str | None] = {}
    for name in routes:
        try:
            with for_task(rec):
                problem = ROUTES[name].check()
        except Exception as e:  # noqa: BLE001 - a check that breaks is a route that cannot be used
            problem = f"{type(e).__name__}: {e}"
        out[name] = problem
        verdicts.record(ANY_HOST, name, problem is None, problem or "its start check passed")
    return out


def unavailable_error(routes: Sequence[str], problems: dict[str, str | None]) -> RouteUnavailable:
    from .net import TorUnavailable
    why = "; ".join(f"{n}: {problems.get(n) or 'not usable'}" for n in routes)
    if TOR in routes:
        return TorUnavailable(f"no listed route can be used ({why}); Scout never takes a route that is not listed")
    if VPN in routes:
        return VpnUnavailable(f"no listed route can be used ({why}); Scout never takes a route that is not listed")
    return RouteUnavailable(f"no listed route can be used ({why}); Scout never takes a route that is not listed")


def start_check(rec: Any) -> dict[str, str | None]:
    """The run's start: every listed route checked once (route-wide verdicts in the record), then the browser's route
    for this run (`state["browser_route"]`). Raises RouteUnavailable (TorUnavailable when tor is listed) when no
    listed route passed (TorUnavailable when tor is listed, else VpnUnavailable when vpn is). Tests replace this
    function (tests/conftest.py) unless they test it."""
    return choose(rec, check_routes(list(rec.routes or ()), verdicts_of(rec), rec))


def choose(rec: Any, problems: dict[str, str | None]) -> dict[str, str | None]:
    """After the checks: the run's browser route (`state["browser_route"]`: the first listed route with a browser
    that passed); RouteUnavailable when no listed route passed. Returns the problems."""
    routes = list(rec.routes or ())
    usable = [n for n in routes if problems.get(n) is None]
    if not usable:
        raise unavailable_error(routes, problems)
    browser = next((n for n in usable if ROUTES[n].browser and _profile_configured(n)), None)
    if getattr(rec, "slot", None):
        from .browser.config import load_browser_config
        from .site_profiles import profile_route
        cfg = load_browser_config()
        if rec.slot not in cfg.profiles:
            raise RouteUnavailable(f"site profile {rec.slot} is unavailable")
        browser = profile_route(cfg, rec.slot)
        if browser not in usable:
            raise RouteUnavailable(f"--slot {rec.slot} needs {browser}: {problems.get(browser) or 'route not listed'}")
    if browser is None:
        rec.state.pop("browser_route", None)
    else:
        rec.state["browser_route"] = browser
    return problems


def _profile_configured(route: str) -> bool:
    """Whether config/browsers.yaml names this route's browser profile for the current SCOUT_WHERE (N2: no vpn
    profile in local mode, so the run's browser takes the next listed route). A config that cannot be read: True
    (the browser itself then says what is wrong). Only the vpn is passed over so: tor and direct stay as N1 made
    them (a Tor route with no profile is refused, never left for direct)."""
    if route != VPN:
        return True
    try:
        from .browser.config import load_browser_config
        cfg = load_browser_config()
    except Exception:  # noqa: BLE001
        return True
    return bool(getattr(cfg.search, ROUTES[route].profile_key or "", None))


def verdicts_of(rec: Any) -> Verdicts:
    """The task's verdict table, one object per record (kept on it, never saved)."""
    v = rec.__dict__.get("_verdicts")
    if v is None or v.rows is not rec.route_verdicts:
        from .redact import scrub
        v = Verdicts(rec.route_verdicts, paths=rec.state.setdefault("route_dead_paths", []),
                     scrub=lambda text: scrub(getattr(rec, "dir", None), text))
        rec.__dict__["_verdicts"] = v
    return v


# -- the browser ------------------------------------------------------------------------------------------------------

def browser_route(rec: Any) -> str | None:
    """The route of a task's browser: the one its run's start check chose (`state["browser_route"]`), else the first
    listed route that has a browser. None: no listed route has one (the browser is refused)."""
    routes = list(rec.routes or ())
    chosen = (rec.state or {}).get("browser_route")
    if chosen in routes and ROUTES[chosen].browser:
        return chosen
    return next((n for n in routes if ROUTES[n].browser), None)


def browser_profile(cfg: Any, rec: Any) -> tuple[str, str]:
    """(profile name, route) of the task's browser: the profile config/browsers.yaml names for its route. A route
    with no profile configured is RouteUnavailable: the browser never goes a route that is not listed."""
    route = browser_route(rec)
    if route is None:
        raise RouteUnavailable(f"none of this task's routes ({', '.join(rec.routes or ()) or 'none'}) has a browser "
                               "profile yet: the browser is not used. Fix: start a task that lists tor, vpn or "
                               "direct")
    name = getattr(cfg.search, ROUTES[route].profile_key or "", None)
    if not name:
        raise RouteUnavailable(f"the task's browser goes {route}, and config/browsers.yaml names no "
                               f"search.{ROUTES[route].profile_key} for SCOUT_WHERE={cfg.search.where}. Fix: set it")
    return name, route


def for_model(rec: Any) -> str:
    """One line for the planner: the task's routes and what is known to be bad now."""
    routes = list(rec.routes or ())
    bad = [f"{r['route']} for {r['host']} ({r['evidence'][:60]})" for r in verdicts_of(rec).current()
           if not r.get("ok") and r.get("route") in routes]
    return (f"Routes of this task, in order: {', '.join(routes)}; Scout picks the route per host and never uses "
            "another." + (f" Known bad now: {'; '.join(bad[:8])}." if bad else ""))
