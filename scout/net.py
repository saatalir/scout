"""HTTP for Scout's non-browser tools, honouring the task's routes (V2 N1, scout/routes.py).

A task lists the routes it may use, in order (tor, vpn, direct); each request takes the first listed route not
known to be bad for its host, and never a route that is not listed. With Tor alone, *every* request goes
through Tor, API calls included, so the user's address is hidden from the APIs
as well as from the sites the browser visits. The Tor service runs on the
host of the search Tor profile (the browser VM): Scout opens an SSH tunnel to
its SOCKS port and sends requests through it. Hostnames are resolved at the
Tor exit (SOCKS5 with remote DNS), never locally.

V2 N2: the vpn route is an HTTP proxy (PIA's container on the VM, scout/vpn.py) reached through an SSH tunnel to
the VM's 127.0.0.1; `_inner` gives httpx the `http://` proxy URL, so an https request is a CONNECT that carries the
host name and a plain http one is sent to the proxy whole: hostnames are resolved behind the VPN, never here. Its
timeouts and retries are its `Route` entry's.
"""

from __future__ import annotations

import socket
import subprocess
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator
from urllib.parse import urlparse

import httpx

from .browser.config import load_browser_config
from .browser.hosts import SSH_OPTS, free_port
from . import routes as routes_mod
from .resilience import Breakers, CircuitOpen, RetryPolicy, RetryTransport, retry_after_seconds

USER_AGENT = "OnlineScout/0.1 (research agent; +https://github.com/saatalir/scout)"
TIMEOUT = httpx.Timeout(30.0, connect=15.0)


class TorUnavailable(routes_mod.RouteUnavailable):
    """Tor was requested but no Tor route could be opened. Never fall back to direct (unless the task lists it)."""


def _wait_port(port: int, proc: subprocess.Popen, timeout: float = 15.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if proc.poll() is not None:
            err = (proc.stderr.read() if proc.stderr else b"").decode(errors="replace").strip()
            raise TorUnavailable(f"ssh tunnel to the Tor host exited: {err[-300:] or proc.returncode}")
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.2)
    raise TorUnavailable("ssh tunnel to the Tor host did not open in time")


@contextmanager
def tor_proxy_url() -> Iterator[str]:
    """A local SOCKS5 URL that reaches the configured Tor service."""
    cfg = load_browser_config()
    if not cfg.search.tor_profile:
        raise TorUnavailable("config/browsers.yaml sets no search.tor_profile")
    profile = cfg.profile(cfg.search.tor_profile)
    proxy = urlparse(profile.proxy or "")
    if proxy.scheme not in ("socks5", "socks5h") or not proxy.port:
        raise TorUnavailable(f"profile {profile.name} has no socks5 proxy to use for Tor")
    if profile.host.kind == "local":
        yield f"socks5://{proxy.hostname}:{proxy.port}"
        return
    local = free_port()
    proc = subprocess.Popen(
        ["ssh", *SSH_OPTS, *profile.host.ssh_opts, "-N", "-o", "ExitOnForwardFailure=yes",
         "-L", f"127.0.0.1:{local}:{proxy.hostname}:{proxy.port}", "--", profile.host.target],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        _wait_port(local, proc)
        yield f"socks5://127.0.0.1:{local}"
    finally:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _inner(proxy: str | None) -> httpx.HTTPTransport:
    """A route's own transport: no proxy (direct), SOCKS5 (tor: remote DNS) or HTTP (vpn: the name in CONNECT)."""
    return httpx.HTTPTransport(proxy=proxy, retries=0) if proxy else httpx.HTTPTransport(retries=0)


# V2 N1: one set of circuit breakers per route, so a host that fails over Tor is not cut off directly too (direct
# keeps resilience.BREAKERS, Version 1's: None here).
ROUTE_BREAKERS: dict[str, Breakers] = {}


def _breakers(route: str) -> Breakers | None:
    return None if route == routes_mod.DIRECT else ROUTE_BREAKERS.setdefault(route, Breakers())


class RouteTransport(httpx.BaseTransport):
    """V2 N1: per request, the first listed route not known to be bad for the host (routes.Verdicts.order); each
    answer is a verdict (a refusal status or a connection failure: failed; any other answer below 500: worked). A
    failed GET, HEAD or OPTIONS goes on to the next listed route within the same call; anything else is returned as
    it came. Only the routes given (the task's) are ever used."""

    def __init__(self, order: list[str], opened: dict[str, httpx.BaseTransport], verdicts: routes_mod.Verdicts):
        self.order, self.opened, self.verdicts = order, opened, verdicts

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        tries = [r for r in self.verdicts.order(self.order, host) if r in self.opened]
        for i, name in enumerate(tries):
            more = i + 1 < len(tries) and request.method in routes_mod.SAFE_METHODS
            try:
                response = self.opened[name].handle_request(request)
            except (httpx.TransportError, CircuitOpen) as exc:
                self.verdicts.record(host, name, False, f"{type(exc).__name__}: {exc}")
                if more:
                    continue
                raise
            status = response.status_code
            if status in routes_mod.REFUSAL_STATUS:
                wait = retry_after_seconds(response.headers) if status == 429 else None
                self.verdicts.record(host, name, False, f"HTTP {status}"
                                     + (f" (Retry-After {wait:g} s)" if wait is not None else ""))
                if more:
                    response.close()
                    continue
            elif status < 500:
                self.verdicts.record(host, name, True, f"HTTP {status}")
                if status in routes_mod.DEAD_STATUS and request.method == "GET":     # N3: a dead path
                    self.verdicts.dead_path(host, request.url.path, status)
            return response
        raise routes_mod.RouteUnavailable(f"no listed route is open for {host}")   # pragma: no cover - never empty

    def close(self) -> None:
        for t in self.opened.values():
            t.close()


def _policy(route: routes_mod.Route, *, last: bool) -> RetryPolicy | None:
    """The retries on one route: a route with others listed after it gives up sooner (the next one is tried);
    the last listed route keeps its own patience (direct: Version 1's default; Tor: longer)."""
    if not last:
        return RetryPolicy(attempts=2, max_elapsed=30.0)
    if route.name == routes_mod.DIRECT:
        return None
    return RetryPolicy(attempts=route.attempts, max_elapsed=route.max_elapsed)


@contextmanager
def http_client(routes: Any = None, *, tor: bool | None = None, on_retry: Callable[[str], None] | None = None,
                policy: RetryPolicy | None = None,
                verdicts: routes_mod.Verdicts | None = None) -> Iterator[httpx.Client]:
    """The HTTP client of a task's tools, for its routes (V2 N1): a list of route names in order (routes.ROUTES),
    or the old Tor bool (True = tor, False = direct; also as `tor=`), or a TaskRoutes. Every listed route that can
    be opened is opened now; a route that cannot is a failed route-wide verdict and is skipped. None can be opened:
    TorUnavailable when tor is listed (rule 10: never direct instead), else RouteUnavailable. A route that is not
    listed is never used."""
    task = None
    if isinstance(routes, TaskRoutes):
        verdicts = verdicts or routes.verdicts
        task = routes.rec
        routes = routes.names
    names = routes_mod.normalise(routes if routes is not None else tor)
    if not names:
        raise routes_mod.RouteError("http_client needs the task's routes (rule 3: never a silent default)")
    verdicts = verdicts if verdicts is not None else routes_mod.Verdicts()
    with ExitStack() as stack:
        opened: dict[str, httpx.BaseTransport] = {}
        problems: dict[str, str | None] = {}
        for i, name in enumerate(names):
            route = routes_mod.ROUTES[name]
            held = verdicts.unavailable(name)
            if held is not None:                              # its start check failed in this run
                problems[name] = held.get("evidence") or "its check failed"
                continue
            try:
                with routes_mod.for_task(task):
                    proxy = route.open(stack)
            except routes_mod.RouteUnavailable as e:          # TorUnavailable too: the tunnel did not open
                verdicts.record(routes_mod.ANY_HOST, name, False, str(e))
                problems[name] = str(e)
                continue
            inner = proxy if isinstance(proxy, httpx.BaseTransport) else _inner(proxy)    # N2: vpn's own transport
            opened[name] = RetryTransport(inner, policy or _policy(route, last=i == len(names) - 1),
                                          breakers=_breakers(name), on_retry=on_retry)
        if not opened:
            raise routes_mod.unavailable_error(names, problems)
        timeout = max((routes_mod.ROUTES[n].timeout for n in opened), key=lambda t: t.read or 0)
        with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=timeout, follow_redirects=True,
                          transport=RouteTransport(names, opened, verdicts)) as c:
            yield c


@dataclass
class TaskRoutes:
    """What the agent hands its client factory: the task's route names and its verdict table (kept in the record)."""
    names: list[str]
    verdicts: routes_mod.Verdicts
    rec: Any = None                        # N2: the task's record (the vpn route's region); None: no task

    def __bool__(self) -> bool:            # an old factory that reads its argument as the Tor bool
        return routes_mod.TOR in self.names
