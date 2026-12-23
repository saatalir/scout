"""V2 N2: the vpn route's container on the browser VM: PIA (Private Internet Access) through gluetun, in its own
network namespace, reachable only as an HTTP proxy on the VM's 127.0.0.1.

Scout manages the container itself, with plain `podman` over ssh as the VM's Scout user (rootless, no sudo; rule 8:
`hosts.SSH_OPTS`, the target after `--`), the pattern of `scout/desktop.py`'s image:

- `state(host)`: one ssh call: whether podman is there, which of the two secrets exist (by name only), whether the
  pinned image is there, the container's status and configuration label, and its health (`podman healthcheck run`;
  without a defined health check, gluetun's own log lines). Cheap: the route's start check and the doctor read it.
- `ensure(host)`: the secrets exist (else the command the person runs, the value read from the terminal and sent
  on stdin, never on a command line), the image is there (else `podman pull` of the pinned digest, said with its
  time), the container runs with the current configuration (`LABEL`: a hash of the image and the settings; another
  label or a stopped container: removed and started again), then the tunnel is up within `UP_SECONDS`; gluetun's log
  is read for the causes in `FAILURES` (never shown: it holds addresses). The container stays running between tasks
  (as the browsers do); `stop(host)` is for the person and the tests.
- `proxy_url(host)`: an SSH tunnel from a free local port to the VM's `PROXY_PORT`; `http://127.0.0.1:<port>`.
- `connect_check(url)`: a TCP connect and one CONNECT the proxy accepts or refuses (to a closed port on its own
  loopback): no request to a third-party site.

The credentials are two podman secrets of the VM's Scout user (`SECRETS`); gluetun reads them from /run/secrets/.
Scout never reads, writes, passes or prints their values. Fail closed: when the tunnel is down, gluetun's firewall
blocks the container's own direct traffic and requests through the proxy fail; Scout never goes around it (the
verdicts move a host only to the task's next *listed* route).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator
from urllib.parse import urlparse

from .browser import hosts
from .routes import VpnUnavailable

NAME = "scout-vpn"                                  # the container on the VM
IMAGE = ("docker.io/qmcgaw/gluetun@sha256:6de0e8b9654e44b83eb74b78777b5d8acd05d157362bdd990086745a7412a468")
PROXY_PORT = 9070           # the proxy on the VM's 127.0.0.1 (no profile port 93xx, no site profile 9400+, not Tor's 9050)
CONTAINER_PORT = 8888       # gluetun's HTTP proxy inside its namespace (its 8000, 9999 and 53 are never published)
SECRETS = ("openvpn_user", "openvpn_password")      # podman secrets of the VM's Scout user; values never read
LABEL = "scout.vpn.config"
REGION_VAR = "SCOUT_VPN_REGION"
REGION_RE = re.compile(r"[A-Za-z][A-Za-z .'-]{0,39}")   # one plain region name, as PIA names them ("DE Frankfurt")
UP_LINE = "Initialization Sequence Completed"       # OpenVPN's line once the tunnel is up
DOWN_WORDS = re.compile(r"unhealthy|restarting VPN|Inactivity timeout|SIGTERM|SIGUSR1", re.I)

STATE_SECONDS = 30.0        # one ssh call asking podman about the container
PULL_SECONDS = 600.0        # pulling the image (about 40 MB)
RUN_SECONDS = 60.0          # starting the container
UP_SECONDS = 90.0           # the tunnel up after a start (it took ~5 s live; a reconnect takes longer)
POLL_SECONDS = 2.0
CHECK_SECONDS = 8.0         # the proxy's answer through the tunnel
TUNNEL_SECONDS = 15.0
FRESH_SECONDS = 300.0       # an ensure that passed is trusted this long in this process (ensure_cached)
LOG_LINES = 80              # the tail of gluetun's log read for a failure's cause (matched, never shown)
PROBE_TARGET = "127.0.0.1:1"   # what the check's CONNECT asks for: a closed port on the proxy's own loopback


class VpnError(VpnUnavailable):
    """The VPN container cannot be used; the message names the cause and the fix."""


# -- the settings ---------------------------------------------------------------------------------------------------

def region() -> str | None:
    """SCOUT_VPN_REGION: one plain PIA region name (gluetun's SERVER_REGIONS), or None (empty: automatic, the exit
    country changes at every reconnect). Anything else is a VpnError with the fix."""
    raw = os.environ.get(REGION_VAR, "").strip()
    if not raw:
        return None
    if not REGION_RE.fullmatch(raw):
        raise VpnError(f"{REGION_VAR}={raw[:40]!r} is not a plain region name; fix: one PIA region as gluetun names "
                       f"it (letters, spaces, dots, hyphens; e.g. {REGION_VAR}=\"DE Frankfurt\"), or leave it empty for "
                       "an automatic choice")
    return raw


def region_note() -> str:
    """Said once in the startup note (`check_route`)."""
    r = region()
    if r:
        return f"the vpn route exits in the region {r} ({REGION_VAR})"
    return (f"the vpn route's exit country is automatic and changes at every reconnect; set {REGION_VAR} to keep one "
            "region")


def run_args() -> list[str]:
    """`podman run`'s arguments, the label left out (it is their hash). Only the proxy is published, only on the VM's
    127.0.0.1. No NET_RAW (gluetun's health check falls back to DNS)."""
    env = {"VPN_SERVICE_PROVIDER": "private internet access", "VPN_TYPE": "openvpn", "HTTPPROXY": "on",
           "HTTPPROXY_LISTENING_ADDRESS": f":{CONTAINER_PORT}"}
    r = region()
    if r:
        env["SERVER_REGIONS"] = r
    out = ["-d", "--name", NAME, "--cap-add", "NET_ADMIN", "--device", "/dev/net/tun",
           "-p", f"127.0.0.1:{PROXY_PORT}:{CONTAINER_PORT}"]
    for s in SECRETS:
        out += ["--secret", s]
    for k, v in env.items():
        out += ["-e", f"{k}={v}"]
    return out + [IMAGE]


def config_label() -> str:
    """The container's configuration: a hash of the image and every setting it runs with."""
    return hashlib.sha256(json.dumps(run_args()).encode()).hexdigest()


# -- the failures ---------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Failure:
    name: str
    pattern: re.Pattern
    cause: str
    fix: str                  # may name {secrets} and {target}
    example: str              # a text it must recognise (tests)


# What podman or gluetun's log says, read in order: the first match decides. A log line is matched, never shown
# (gluetun logs the exit's public address).
FAILURES: tuple[Failure, ...] = (
    Failure("podman-missing", re.compile(r"podman: (command )?not found|podman: No such file|^podman=missing", re.I | re.M),
            "podman is not installed on the VM", "rerun deploy/browser-vm/setup.sh on the VM (it installs podman)",
            "sh: 1: podman: not found"),
    Failure("auth", re.compile(r"AUTH_FAILED"),
            "PIA refused the credentials (AUTH_FAILED): the podman secrets hold a wrong user name or password",
            "create both secrets again with the right values ({secrets}; docs/SETUP.md, the VPN section): `ssh "
            "{target} podman secret rm {secrets_rm}`, then the two `read -rs` commands there",
            "2026-12-23T10:00:00Z ERROR [openvpn] AUTH: Received control message: AUTH_FAILED"),
    Failure("no-tun", re.compile(r"/dev/net/tun|TUN device is not available", re.I),
            "the VM has no usable TUN device for the container",
            "on the VM, check that /dev/net/tun exists with mode 0666 (`ls -l /dev/net/tun`; `sudo modprobe tun` "
            "loads it)", 'Error: crun: error gathering device information while adding custom device "/dev/net/tun"'),
    Failure("region", re.compile(r"region value .* is not valid|server_regions? .*not valid|no server found", re.I),
            "PIA has no region by the name SCOUT_VPN_REGION gives",
            "set SCOUT_VPN_REGION to one of PIA's region names (`ssh {target} podman logs scout-vpn` lists the "
            "choices), or leave it empty", 'ERROR VPN settings: server selection: region value "Atlantis" is not '
            "valid"),
    Failure("pull", re.compile(r"manifest unknown|pinging container registry|initializing source|Error: .*pull|"
                               r"Temporary failure resolving|no such host|i/o timeout|TLS handshake", re.I),
            "the VM could not download the gluetun image",
            "check the VM's internet access (`ssh {target} podman pull " + IMAGE + "`), then try again",
            "Error: initializing source docker://qmcgaw/gluetun: pinging container registry registry-1.docker.io: "
            "dial tcp: lookup registry-1.docker.io: no such host"),
    Failure("disk", re.compile(r"no space left on device", re.I), "the VM's disk is full",
            "free space on the VM (`podman system prune` as the Scout user removes old images)",
            "Error: writing blob: no space left on device"),
    Failure("namespace", re.compile(r"newuidmap|subuid|subgid|cannot set up namespace|user namespaces", re.I),
            "rootless podman is not set up for the Scout user",
            "rerun deploy/browser-vm/setup.sh on the VM (it sets up subuid and subgid)",
            "Error: cannot set up namespace using newuidmap"),
)


def explain(text: str) -> Failure | None:
    return next((f for f in FAILURES if f.pattern.search(text or "")), None)


def _fix(f: Failure, host: Any) -> str:
    return f.fix.format(secrets=" and ".join(SECRETS), secrets_rm=" ".join(SECRETS), target=_ssh_shown(host))


def _ssh_shown(host: Any) -> str:
    """How the person reaches the VM as Scout does (`ssh -i <key> -o IdentitiesOnly=yes user@vm`), as one shell
    text (the values from config/browsers.yaml and .env at run time; none in the repository)."""
    return shlex.join([*host.ssh_opts, "--", host.target]) if host.ssh_opts else shlex.join(["--", host.target])


def secret_fix(host: Any, missing: list[str]) -> str:
    """The command the person runs on their own machine for each missing secret: the value read from the terminal
    without echo and sent on ssh's stdin, never on a command line or in a file."""
    cmds = [f"read -rs P && printf %s \"$P\" | ssh {_ssh_shown(host)} podman secret create {name} -; unset P"
            for name in missing]
    return ("create the missing podman secret" + ("s" if len(missing) > 1 else "") + " on the VM, as its Scout user "
            "(type the value after each command; nothing is shown): " + " ; then ".join(f"`{c}`" for c in cmds)
            + " (docs/SETUP.md, the VPN section)")


# -- the container on the VM ----------------------------------------------------------------------------------------

def _ssh(host: Any, remote: list[str], *, timeout: float) -> subprocess.CompletedProcess:
    """One command on the VM over ssh (rule 8: SSH_OPTS, the target after `--`); nothing on stdin."""
    argv = ["ssh", *hosts.SSH_OPTS, *host.ssh_opts, "--", host.target, shlex.join(remote)]
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise VpnError(f"ssh {host.target} {remote[0]} took longer than {timeout:.0f}s; fix: run `python -m scout "
                       "doctor`") from None
    except OSError as e:
        raise VpnError(f"ssh could not be started ({e}); fix: install OpenSSH's client") from None


def _sh(host: Any, script: str, *args: str, timeout: float) -> subprocess.CompletedProcess:
    r = _ssh(host, ["sh", "-c", script, "scout-vpn", *args], timeout=timeout)
    if r.returncode == 255:
        raise VpnError(f"ssh {host.target} failed: {r.stderr.decode(errors='replace').strip()[-300:]}; fix: run "
                       "`python -m scout doctor`")
    return r


# One ssh call. Prints `podman=ok|missing`, one `secret=<name>` per secret that exists (names only: `podman secret
# ls` never shows a value), `image=yes|no`, `container=<status>|<label>` (or `missing|`), and for a running one
# `health=healthy|unhealthy|none`, then (`$4` = yes) the log's tail after `log:` lines.
STATE_SCRIPT = r"""
if ! command -v podman >/dev/null 2>&1; then echo podman=missing; exit 0; fi
echo podman=ok
podman secret ls --format '{{.Name}}' 2>/dev/null | sed 's/^/secret=/'
if podman image exists "$1" 2>/dev/null; then echo image=yes; else echo image=no; fi
s=$(podman container inspect --format "{{.State.Status}}|{{index .Config.Labels \"$3\"}}" "$2" 2>/dev/null) || s='missing|'
echo "container=$s"
case "$s" in
  running*)
    h=$(podman healthcheck run "$2" 2>&1); c=$?
    if [ $c -eq 0 ]; then echo health=healthy
    elif printf %s "$h" | grep -qiE 'no defined healthcheck|has no healthcheck'; then echo health=none
    else echo health=unhealthy; fi;;
esac
if [ "$4" = yes ] && [ "${s%%|*}" != missing ]; then podman logs --tail "$5" "$2" 2>&1 | sed 's/^/log:/'; fi
"""


@dataclass
class State:
    podman: bool = True
    secrets: set[str] = field(default_factory=set)
    image: bool = False
    status: str = "missing"               # running / exited / created / … / missing
    label: str = ""
    health: str | None = None             # healthy / unhealthy / none (no health check defined) / None (not running)
    log: list[str] = field(default_factory=list, repr=False)     # the log's tail when asked: matched, never shown

    @property
    def running(self) -> bool:
        return self.status == "running"

    @property
    def current(self) -> bool:
        return self.label == config_label()

    @property
    def missing_secrets(self) -> list[str]:
        return [s for s in SECRETS if s not in self.secrets]

    @property
    def up(self) -> bool:
        """The tunnel is up: the health check passes, or (none defined) the log's last word is the tunnel up."""
        if not self.running:
            return False
        if self.health == "healthy":
            return True
        if self.health == "none":
            for line in reversed(self.log):
                if UP_LINE in line:
                    return True
                if DOWN_WORDS.search(line) or explain(line):
                    return False
        return False

    def failure(self) -> Failure | None:
        return explain("\n".join(self.log))

    def shown(self) -> str:
        """For the doctor and the notes: never a log line."""
        parts = [f"the container {NAME} is {self.status}"]
        if self.running:
            parts.append("its tunnel is up" if self.up else "its tunnel is not up")
            if not self.current:
                parts.append("with an older configuration")
        parts.append("the image is there" if self.image else "the image is not pulled yet")
        return ", ".join(parts)


def state(host: Any, *, with_log: bool = False, timeout: float = STATE_SECONDS) -> State:
    """The container on the VM, in one ssh call (see STATE_SCRIPT)."""
    r = _sh(host, STATE_SCRIPT, IMAGE, NAME, LABEL, "yes" if with_log else "no", str(LOG_LINES), timeout=timeout)
    out = State()
    for line in r.stdout.decode(errors="replace").splitlines():
        key, _, value = line.partition("=") if not line.startswith("log:") else ("log", "", line[4:])
        if key == "podman":
            out.podman = value.strip() == "ok"
        elif key == "secret":
            out.secrets.add(value.strip())
        elif key == "image":
            out.image = value.strip() == "yes"
        elif key == "container":
            status, _, label = value.strip().partition("|")
            out.status, out.label = status or "missing", label.strip()
        elif key == "health":
            out.health = value.strip()
        elif key == "log":
            out.log.append(line[4:])
    if r.returncode != 0 and out.podman and not r.stdout.strip():
        raise VpnError(f"asking podman about {NAME} on the VM failed: {r.stderr.decode(errors='replace')[-300:]}; "
                       "fix: run `python -m scout doctor`")
    if not out.podman:
        f = explain("podman=missing")
        raise VpnError(f"{f.cause}; fix: {f.fix}")
    return out


def _say(text: str) -> None:
    print(f"scout: {text}", file=sys.stderr, flush=True)


def _failed(host: Any, what: str, text: str) -> VpnError:
    f = explain(text)
    if f is not None:
        return VpnError(f"{what}: {f.cause}; fix: {_fix(f, host)}")
    tail = " | ".join(line.strip() for line in (text or "").strip().splitlines()[-2:])
    return VpnError(f"{what} (podman said: {_no_address(tail)[-300:] or 'nothing'}); fix: read `ssh "
                    f"{_ssh_shown(host)} podman logs {NAME}` on the VM, or run `python scripts/vpn_check.py`")


_ADDRESS = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b|\b[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}\b", re.I)


def _no_address(text: str) -> str:
    """podman's own words, with any address in them taken out (an error never shows the VPN's exit)."""
    return _ADDRESS.sub("<address>", text)


def pull(host: Any, notify: Callable[[str], Any] | None = None) -> float:
    notify = notify or _say
    notify(f"pulling the VPN image ({IMAGE.split('@')[0]}, pinned by digest) on the VM; about a minute")
    began = time.monotonic()
    r = _ssh(host, ["podman", "pull", IMAGE], timeout=PULL_SECONDS)
    if r.returncode != 0:
        raise _failed(host, "pulling the VPN image failed", r.stderr.decode(errors="replace"))
    seconds = time.monotonic() - began
    notify(f"the VPN image was pulled in {seconds:.0f} s")
    return seconds


def start(host: Any) -> None:
    """The container, removed first (any state), then started with the current configuration."""
    _ssh(host, ["podman", "rm", "-f", "--ignore", NAME], timeout=RUN_SECONDS)
    r = _ssh(host, ["podman", "run", "--label", f"{LABEL}={config_label()}", *run_args()], timeout=RUN_SECONDS)
    if r.returncode != 0 and re.search(rb"already in use", r.stderr):
        return                            # another Scout run started it a moment ago: wait_up decides
    if r.returncode != 0:
        raise _failed(host, f"starting the VPN container {NAME} failed", r.stderr.decode(errors="replace"))


def stop(host: Any) -> None:
    """For the person and the tests: the container removed (Scout itself leaves it running between tasks)."""
    r = _ssh(host, ["podman", "rm", "-f", "--ignore", NAME], timeout=RUN_SECONDS)
    if r.returncode != 0:
        raise _failed(host, f"removing the VPN container {NAME} failed", r.stderr.decode(errors="replace"))
    forget()


def wait_up(host: Any, seconds: float | None = None) -> State:
    """Until the tunnel is up; a failure the log names, a container that stopped, or the time limit: a VpnError."""
    limit = UP_SECONDS if seconds is None else seconds
    end = time.monotonic() + limit
    while True:
        st = state(host, with_log=True)
        if st.up:
            return st
        f = st.failure()
        if f is not None:
            raise VpnError(f"the VPN container {NAME} did not connect: {f.cause}; fix: {_fix(f, host)}")
        if not st.running:
            raise VpnError(f"the VPN container {NAME} stopped ({st.status}) before its tunnel came up; fix: read "
                           f"`ssh {_ssh_shown(host)} podman logs {NAME}` on the VM")
        if time.monotonic() >= end:
            raise VpnError(f"the VPN tunnel did not come up within {limit:.0f} s (the container runs, PIA did not "
                           f"connect); fix: run `python scripts/vpn_check.py`, or read `ssh {_ssh_shown(host)} podman "
                           f"logs {NAME}` on the VM")
        time.sleep(POLL_SECONDS)


def ensure(host: Any, notify: Callable[[str], Any] | None = None) -> str:
    """The container running with the current configuration and its tunnel up. What was done: "current" (nothing),
    "started", "restarted" (another configuration, or stopped), "pulled" (the image first). A VpnError names the
    cause and the fix. One at a time in this process (sub-agents open their clients at once)."""
    with _ENSURE_LOCK:
        return _ensure(host, notify or _say)


def _ensure(host: Any, notify: Callable[[str], Any]) -> str:
    st = state(host)
    if st.missing_secrets:
        raise VpnError(f"the VPN's credentials are not on the VM: no podman secret {' or '.join(st.missing_secrets)} "
                       f"for the Scout user; fix: {secret_fix(host, st.missing_secrets)}")
    if st.running and st.current:
        if st.up:
            _remember(host)
            return "current"
        wait_up(host)                     # gluetun reconnects by itself (on another server unless a region is set)
        _remember(host)
        return "current"
    done = "started" if st.status == "missing" else "restarted"
    if not st.image:
        pull(host, notify)
        done = "pulled"
    if st.status != "missing":
        notify(f"the VPN container {NAME} is {st.status}" + ("" if st.current else ", with an older configuration")
               + ": starting it again")
    start(host)
    wait_up(host)
    notify(f"the VPN container {NAME} is up ({region_note()})")
    _remember(host)
    return done


# -- this process's memory of a passed ensure ------------------------------------------------------------------------

_ENSURED: dict[str, tuple[float, str]] = {}
_LOCK = threading.Lock()
_ENSURE_LOCK = threading.RLock()


def _remember(host: Any) -> None:
    with _LOCK:
        _ENSURED[host.target] = (time.monotonic(), config_label())


def forget() -> None:
    with _LOCK:
        _ENSURED.clear()


def ensure_cached(host: Any, notify: Callable[[str], Any] | None = None) -> str:
    """`ensure`, unless one passed for this host and configuration less than FRESH_SECONDS ago (each HTTP client of a
    task opens the route: one ssh call each would add up). When the tunnel went down since, requests through it fail
    and the verdicts say so."""
    with _ENSURE_LOCK:
        with _LOCK:
            seen = _ENSURED.get(host.target)
        if seen and seen[1] == config_label() and time.monotonic() - seen[0] < FRESH_SECONDS:
            return "current"
        return ensure(host, notify)


# -- where the container runs, the tunnel and the check --------------------------------------------------------------

def vpn_host(cfg: Any = None) -> Any:
    """The host of the vpn route's browser profile (`search.vpn_profile` as configured, in both SCOUT_WHERE modes):
    the browser VM, where the container runs. A VpnError names the fix when none is configured."""
    if cfg is None:
        from .browser.config import load_browser_config
        cfg = load_browser_config()
    name = (cfg.search.vpn_profiles or (None,))[0]
    if not name:
        raise VpnError("config/browsers.yaml names no search.vpn_profile, so the vpn route has no host; fix: set "
                       "search.vpn_profile: research-vpn (a profile on the browser VM)")
    host = cfg.profile(name).host
    if host.kind != "ssh":
        raise VpnError(f"the vpn profile {name} is on {host.name}, not on the browser VM: the VPN container runs on "
                       "the VM only; fix: put search.vpn_profile's profile on the browser VM in config/browsers.yaml")
    return host


def _wait_port(port: int, proc: subprocess.Popen, timeout: float = TUNNEL_SECONDS) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if proc.poll() is not None:
            err = (proc.stderr.read() if proc.stderr else b"").decode(errors="replace").strip()
            raise VpnError(f"the ssh tunnel to the VPN proxy exited: {err[-300:] or proc.returncode}; fix: run "
                           "`python -m scout doctor`")
        with socket.socket() as s:
            s.settimeout(0.5)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.2)
    raise VpnError("the ssh tunnel to the VPN proxy did not open in time; fix: run `python -m scout doctor`")


@contextmanager
def proxy_url(host: Any) -> Iterator[str]:
    """An HTTP proxy URL on this machine that reaches the VM's PROXY_PORT (127.0.0.1 there) through an SSH tunnel."""
    local = hosts.free_port()
    proc = subprocess.Popen(
        ["ssh", *hosts.SSH_OPTS, *host.ssh_opts, "-N", "-o", "ExitOnForwardFailure=yes",
         "-L", f"127.0.0.1:{local}:127.0.0.1:{PROXY_PORT}", "--", host.target],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        _wait_port(local, proc)
        yield f"http://127.0.0.1:{local}"
    finally:
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()


def connect_check(url: str, timeout: float = CHECK_SECONDS) -> str | None:
    """None when an HTTP proxy answers one CONNECT (accepted or refused: any HTTP status line) for a closed port on
    its own loopback; else what happened. Nothing reaches a third-party site."""
    u = urlparse(url)
    try:
        with socket.create_connection((u.hostname, u.port), timeout=timeout) as s:
            s.settimeout(timeout)
            s.sendall(f"CONNECT {PROBE_TARGET} HTTP/1.1\r\nHost: {PROBE_TARGET}\r\n\r\n".encode())
            reply = s.recv(64)
    except OSError as e:
        return f"{type(e).__name__}: {e}"
    if re.match(rb"HTTP/1\.[01] \d{3}", reply or b""):
        return None
    return "the proxy answered nothing" if not reply else "it did not answer as an HTTP proxy"


def open_route(stack: ExitStack, notify: Callable[[str], Any] | None = None) -> str:
    """The route's `open`: the container ensured (cached for FRESH_SECONDS), then the tunnel; the proxy URL."""
    notify = notify or _say
    host = vpn_host()
    ensure_cached(host, notify)
    return stack.enter_context(proxy_url(host))


def check_route(notify: Callable[[str], Any] | None = None) -> str | None:
    """The route's start check: the container ensured (started or pulled when needed, its tunnel up), then the proxy
    answering one CONNECT through the SSH tunnel. None when it passed; else the problem with the fix."""
    notify = notify or _say
    try:
        host = vpn_host()
        ensure(host, notify)
        with proxy_url(host) as url:
            problem = connect_check(url)
    except VpnUnavailable as e:
        return str(e)
    if problem is not None:
        return (f"the VPN proxy does not answer through the tunnel ({problem}); fix: run `python -m scout doctor`, "
                "or `python scripts/vpn_check.py`")
    if _said.add_once(region_note()):
        notify(region_note())
    return None


class _Once:
    def __init__(self):
        self.seen: set[str] = set()

    def add_once(self, text: str) -> bool:
        if text in self.seen:
            return False
        self.seen.add(text)
        return True


_said = _Once()
