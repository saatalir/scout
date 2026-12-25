"""V2 N2: the vpn route on the browser VM: PIA (Private Internet Access) through gluetun, one container per region in
use, each in its own network namespace and reachable only as an HTTP proxy on the VM's 127.0.0.1.

**The region (the user, 2026-12-23: "Region should be chosen by Scout as it sees fit").** One region per task, fixed
in its record (`TaskRecord.vpn_region`) when the vpn route is first opened for it and kept from its first run to its
last, so a resumed task, its sign-ins and its site profiles keep one exit country; gluetun's reconnects stay inside
the region (`SERVER_REGIONS`): a reconnect changes the server, never the country. `REGION_RULES`, one ordered table
(the first that applies decides; its meaning is said in the run's note): `setting` (SCOUT_VPN_REGION: the person's
override), `record`, `slot` (the task's --slot is a site profile of one region), `asked` (the model asked before the
route opened), `near` (PIA's region in the VM's own country, else the nearest by `REGIONS`; the VM's location is
learnt once by one direct request from the VM to `ECHO_URL` and kept in `$SCOUT_HOME/vpn.json` only, never in the
repository, a record or a trace), `any` (gluetun's automatic container connects, and the country it reports gives the
region: `learn_region`; the task then uses that region's own container). The vpn is never ready without a concrete
region (`ready`). The model may ask for another region (`request_region`, the tool `vpn_region`,
offered only while the task lists vpn): recorded with its reason, at most `MAX_REGION_CHANGES` a task, an unknown
name refused with the closest known ones. It never changes the routes or skips a gate; a site that refuses the VPN
is N1's verdict (the next listed route), never a reason to hop regions.

**The containers.** One per region in use (`container_name`: `scout-vpn-<slug>`, the automatic one `scout-vpn-auto`),
each its proxy on the VM's 127.0.0.1 at its own port (`port_for`: every region the pinned image knows has its own
stable ports by its place in `REGION_ORDER`, only ever appended to; nothing else uses them), at most
`MAX_VPN_CONTAINERS`: one `ensure` at a time on the VM for every Scout process (`vm_lock`), and when another
container is needed one nobody uses (`owners`: live tasks, and live processes holding a reservation, `reserve`) is
removed, a stopped one first, then the least recently used (`$SCOUT_HOME/vpn.json`), never one in use (then the
route cannot be used now: the task's other listed routes, or `route-down`). The browser
profile of a region is derived from `research-vpn` (`derive_profiles`, merged by `load_browser_config` before the
site profiles: its own browser port from `BROWSER_PORTS`, its proxy port the region's). Scout manages the containers
itself, with plain `podman` over ssh as the VM's Scout user (rootless, no sudo; rule 8: `hosts.SSH_OPTS`, the target
after `--`):

- `state(host, name)`: one ssh call: podman, which of the two secrets exist (names only), the pinned image, the
  container's status, configuration label and health (`podman healthcheck run`; else gluetun's log), and every
  `scout-vpn*` container with its state.
- `ensure(host, region)`: the secrets (else the command the person runs, the value read without echo and sent on
  ssh's stdin), the image (`podman pull` of the pinned digest, said with its time), room under the limit, the
  container with the current configuration (`LABEL`: a hash of its `podman run` arguments; another label or a
  stopped container: removed and started again), the tunnel up within `UP_SECONDS`; the causes by `FAILURES` (the
  log is matched, never shown: it holds addresses). A container stays running between tasks; `stop(host)` is for the
  person and the tests.
- `proxy_url(host, port)`: an SSH tunnel from a free local port; `connect_check(url)`: one CONNECT to the proxy's own
  loopback, accepted or refused: nothing reaches a third-party site.
- `open_route(stack)`: the HTTP client's transport for the task (`RegionTransport`: each request through the proxy of
  the task's current region, so a region the model asked for applies to the next request); `check_route()`: the
  route's start check, which chooses and fixes the task's region (`routes.TASK` names the task).

The credentials are two podman secrets of the VM's Scout user (`SECRETS`); gluetun reads them from /run/secrets/.
Scout never reads, writes, passes or prints their values. Fail closed: when a tunnel is down, gluetun's firewall
blocks the container's own traffic and requests through its proxy fail; Scout never goes around it.
"""

from __future__ import annotations

import dataclasses
import difflib
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlparse

import httpx

from .browser import hosts
from .routes import TASK, VpnUnavailable

PREFIX = "scout-vpn"                                # every container of the route: scout-vpn-<slug>
IMAGE = ("docker.io/qmcgaw/gluetun@sha256:6de0e8b9654e44b83eb74b78777b5d8acd05d157362bdd990086745a7412a468")
CONTAINER_PORT = 8888       # gluetun's HTTP proxy inside its namespace (its 8000, 9999 and 53 are never published)
# Ports on the VM's 127.0.0.1. Nothing else Scout runs there uses them: the profiles' 9301-9312, site profiles from
# 9400, Tor's 9050, the desktops' live views 6100-6199 (`test_the_port_ranges_collide_with_nothing`). Every region
# has its own two ports for good, by its place in REGION_ORDER (below): the blocks are read in order, and REGION_ORDER
# is only ever appended to, so no region's ports move when another is added. 9199 and 9299 stay unused (before
# 2026-12-25 every override shared them).
AUTO_PROXY_PORT = 9110              # the automatic container's (research-vpn's own proxy)
PROXY_BLOCKS = (range(9111, 9199), range(7110, 7400))      # the regions' proxies, by their places in REGION_ORDER
BROWSER_BLOCKS = (range(9211, 9299), range(7410, 7700))    # the derived browser profiles, by the same places
PROXY_PORTS = (AUTO_PROXY_PORT,) + tuple(p for b in PROXY_BLOCKS for p in b)
BROWSER_PORTS = tuple(p for b in BROWSER_BLOCKS for p in b)
SECRETS = ("openvpn_user", "openvpn_password")      # podman secrets of the VM's Scout user; values never read
LABEL = "scout.vpn.config"
REGION_VAR = "SCOUT_VPN_REGION"
REGION_RE = re.compile(r"[A-Za-z][A-Za-z .'-]{0,39}")   # one plain region name, as PIA names them ("DE Frankfurt")
UP_LINE = "Initialization Sequence Completed"       # OpenVPN's line once the tunnel is up
DOWN_WORDS = re.compile(r"unhealthy|restarting VPN|Inactivity timeout|SIGTERM|SIGUSR1", re.I)
PUBLIC_IP_LINE = re.compile(r"Public IP address is \S+ \(([^,)]+)")   # gluetun: "… is <address> (<country>, …)"
ECHO_URL = "https://ipinfo.io/json"   # the address-echo service the VM asks once for its own location (`near`)

MAX_VPN_CONTAINERS = 3      # regions at once on the VM
MAX_REGION_CHANGES = 2      # the model's requests per task
STATE_SECONDS = 30.0        # one ssh call asking podman about the containers
PULL_SECONDS = 600.0        # pulling the image (about 40 MB)
RUN_SECONDS = 60.0          # starting a container
UP_SECONDS = 90.0           # the tunnel up after a start (it took ~5 s live; a reconnect takes longer)
POLL_SECONDS = 2.0
CHECK_SECONDS = 8.0         # the proxy's answer through the tunnel
TUNNEL_SECONDS = 15.0
LEARN_SECONDS = 30.0        # the VM's one direct request for its own location
RESERVE_SECONDS = 1800.0    # a process's reservation of a container holds this long after its last use
LOCK_SECONDS = 900.0        # waiting for another Scout's ensure on the VM (a pull and a tunnel coming up)
VM_LOCK_FILE = ".local/state/scout-vpn.lock"   # in the VM's Scout user's home: one ensure at a time on the VM
FRESH_SECONDS = 300.0       # an ensure that passed is trusted this long in this process (ensure_cached)
LOG_LINES = 80              # the tail of gluetun's log read for a failure's cause (matched, never shown)
PROBE_TARGET = "127.0.0.1:1"   # what the check's CONNECT asks for: a closed port on the proxy's own loopback
FILE = "vpn.json"           # in SCOUT_HOME: the VM's location (country, rounded position) and the containers' last use


class VpnError(VpnUnavailable):
    """The vpn route cannot be used; the message names the cause and the fix."""


# -- the regions ----------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Region:
    name: str              # PIA's name, as gluetun's SERVER_REGIONS takes it
    country: str           # ISO 3166 alpha-2
    country_name: str      # as gluetun's public-address line names the country
    lat: float
    lon: float


def _r(name: str, cc: str, country: str, lat: float, lon: float) -> Region:
    return Region(name, cc, country, lat, lon)


# PIA's OpenVPN regions as gluetun names them (a small built-in table, checked against the names of the pinned image:
# tests/fixtures/gluetun-pia-regions.txt, from `podman run --rm --network none <IMAGE> format-servers
# -private-internet-access -format markdown`; refresh it when IMAGE changes). Each with its country and a rough position, for `near`.
REGIONS: tuple[Region, ...] = (
    _r("DE Frankfurt", "DE", "Germany", 50.1, 8.7), _r("DE Berlin", "DE", "Germany", 52.5, 13.4),
    _r("UK London", "GB", "United Kingdom", 51.5, -0.1), _r("UK Manchester", "GB", "United Kingdom", 53.5, -2.2),
    _r("France", "FR", "France", 48.9, 2.4), _r("Netherlands", "NL", "Netherlands", 52.4, 4.9),
    _r("Belgium", "BE", "Belgium", 50.8, 4.4), _r("Luxembourg", "LU", "Luxembourg", 49.6, 6.1),
    _r("Switzerland", "CH", "Switzerland", 47.4, 8.5), _r("Austria", "AT", "Austria", 48.2, 16.4),
    _r("IT Milano", "IT", "Italy", 45.5, 9.2), _r("ES Madrid", "ES", "Spain", 40.4, -3.7),
    _r("Portugal", "PT", "Portugal", 38.7, -9.1), _r("Ireland", "IE", "Ireland", 53.3, -6.3),
    _r("Denmark", "DK", "Denmark", 55.7, 12.6), _r("Norway", "NO", "Norway", 59.9, 10.8),
    _r("SE Stockholm", "SE", "Sweden", 59.3, 18.1), _r("FI Helsinki", "FI", "Finland", 60.2, 24.9),
    _r("Poland", "PL", "Poland", 52.2, 21.0), _r("Czech Republic", "CZ", "Czechia", 50.1, 14.4),
    _r("Hungary", "HU", "Hungary", 47.5, 19.0), _r("Romania", "RO", "Romania", 44.4, 26.1),
    _r("Bulgaria", "BG", "Bulgaria", 42.7, 23.3), _r("Greece", "GR", "Greece", 38.0, 23.7),
    _r("Estonia", "EE", "Estonia", 59.4, 24.8), _r("Latvia", "LV", "Latvia", 56.9, 24.1),
    _r("Lithuania", "LT", "Lithuania", 54.7, 25.3), _r("Iceland", "IS", "Iceland", 64.1, -21.9),
    _r("US East", "US", "United States", 40.7, -74.0), _r("US New York", "US", "United States", 40.7, -74.0),
    _r("US Chicago", "US", "United States", 41.9, -87.6), _r("US Texas", "US", "United States", 32.8, -96.8),
    _r("US Florida", "US", "United States", 25.8, -80.2), _r("US West", "US", "United States", 37.4, -122.0),
    _r("US Seattle", "US", "United States", 47.6, -122.3), _r("CA Toronto", "CA", "Canada", 43.7, -79.4),
    _r("CA Montreal", "CA", "Canada", 45.5, -73.6), _r("CA Vancouver", "CA", "Canada", 49.3, -123.1),
    _r("Mexico", "MX", "Mexico", 19.4, -99.1), _r("Brazil", "BR", "Brazil", -23.5, -46.6),
    _r("JP Tokyo", "JP", "Japan", 35.7, 139.7), _r("Singapore", "SG", "Singapore", 1.3, 103.8),
    _r("Hong Kong", "HK", "Hong Kong", 22.3, 114.2), _r("India", "IN", "India", 19.1, 72.9),
    _r("AU Sydney", "AU", "Australia", -33.9, 151.2), _r("AU Melbourne", "AU", "Australia", -37.8, 145.0),
    _r("New Zealand", "NZ", "New Zealand", -36.8, 174.8), _r("South Africa", "ZA", "South Africa", -26.2, 28.0),
    _r("Israel", "IL", "Israel", 32.1, 34.8), _r("Turkey", "TR", "Turkey", 41.0, 29.0),
)
BY_NAME = {r.name.lower(): r for r in REGIONS}

# Every PIA region the pinned gluetun image knows (tests/fixtures/gluetun-pia-regions.txt), in a fixed order that is
# ONLY EVER APPENDED TO: a region's place here gives its proxy and browser ports for good (PROXY_BLOCKS,
# BROWSER_BLOCKS), so moving or inserting a name would move the ports of every region after it. A name a newer image
# adds goes at the end; a name it drops stays (its ports stay taken). SCOUT_VPN_REGION and the model's request take
# any of these names; REGIONS holds those with a country and a position (for `near` and a country asked by name).
REGION_ORDER: tuple[str, ...] = (
    # REGIONS' fifty, at the places they had before this table (proxies 9111-9160, browsers 9211-9260)
    'DE Frankfurt', 'DE Berlin', 'UK London', 'UK Manchester', 'France', 'Netherlands', 'Belgium', 'Luxembourg',
    'Switzerland', 'Austria', 'IT Milano', 'ES Madrid', 'Portugal', 'Ireland', 'Denmark', 'Norway', 'SE Stockholm',
    'FI Helsinki', 'Poland', 'Czech Republic', 'Hungary', 'Romania', 'Bulgaria', 'Greece', 'Estonia', 'Latvia',
    'Lithuania', 'Iceland', 'US East', 'US New York', 'US Chicago', 'US Texas', 'US Florida', 'US West', 'US Seattle',
    'CA Toronto', 'CA Montreal', 'CA Vancouver', 'Mexico', 'Brazil', 'JP Tokyo', 'Singapore', 'Hong Kong', 'India',
    'AU Sydney', 'AU Melbourne', 'New Zealand', 'South Africa', 'Israel', 'Turkey',
    # the rest of the pinned image's names (2026-12-25), sorted once; a name a newer image adds goes after them
    'AR Streaming Optimized', 'AT Streaming Optimized', 'AU Adelaide', 'AU Brisbane', 'AU Perth', 'AU Woolloomooloo',
    'Albania', 'Algeria', 'Andorra', 'Argentina', 'Armenia', 'Australia Streaming Optimized', 'Azerbaijan',
    'BE Streaming Optimized', 'BR Streaming Optimized', 'Bahamas', 'Bangladesh', 'Belarus', 'Bermuda', 'Bhutan',
    'Bolivia', 'Bosnia and Herzegovina', 'Brunei', 'CA Ontario', 'CA Ontario Streaming Optimized',
    'CH Streaming Optimized', 'CL Streaming Optimized', 'Cambodia', 'Cayman Islands', 'Chile', 'China', 'Colombia',
    'Costa Rica', 'Croatia', 'Cuba', 'Cyprus', 'DE Germany Streaming Optimized', 'DK Streaming Optimized',
    'Dominican Republic', 'ES Streaming Optimized', 'ES Valencia', 'Ecuador', 'Egypt', 'FI Streaming Optimized',
    'FR Streaming Optimized', 'Georgia', 'Ghana', 'Greenland', 'Guam', 'Guatemala', 'HU Streaming Optimized',
    'Honduras', 'IL Streaming Optimized', 'IT Naples', 'IT Streaming Optimized', 'Indonesia', 'Isle of Man',
    'JP Streaming Optimized', 'Jamaica', 'Jersey', 'KR Streaming Optimized', 'Kazakhstan', 'Kenya',
    'LT Streaming Optimized', 'LU Streaming Optimized', 'Laos', 'Lebanon', 'Liechtenstein', 'MX Streaming Optimized',
    'Macao', 'Malaysia', 'Malta', 'Moldova', 'Monaco', 'Mongolia', 'Montenegro', 'Morocco', 'Myanmar',
    'NL Netherlands Streaming Optimized', 'NZ Streaming Optimized', 'Nepal', 'Nigeria', 'North Macedonia',
    'PL Streaming Optimized', 'PT Streaming Optimized', 'Pakistan', 'Panama', 'Peru', 'Philippines', 'Puerto Rico',
    'Qatar', 'RO Streaming Optimized', 'RS Streaming Optimized', 'SE Streaming Optimized', 'SG Streaming Optimized',
    'SK Streaming Optimized', 'Saudi Arabia', 'Serbia', 'Slovakia', 'Slovenia', 'South Korea', 'Sri Lanka',
    'TW Streaming Optimized', 'Taiwan', 'Thailand', 'Trinidad and Tobago', 'UK Southampton', 'UK Streaming Optimized',
    'UK Tottenham', 'US Alabama', 'US Alaska', 'US Arkansas', 'US Atlanta', 'US Baltimore', 'US Brooklyn',
    'US California', 'US Connecticut', 'US Denver', 'US East Streaming Optimized', 'US Honolulu', 'US Houston',
    'US Idaho', 'US Indiana', 'US Iowa', 'US Kansas', 'US Kentucky', 'US Las Vegas', 'US Louisiana', 'US Maine',
    'US Massachusetts', 'US Michigan', 'US Minnesota', 'US Mississippi', 'US Missouri', 'US Montana', 'US Nebraska',
    'US New Hampshire', 'US New Mexico', 'US North Carolina', 'US North Dakota', 'US Ohio', 'US Oklahoma',
    'US Oregon', 'US Pennsylvania', 'US Rhode Island', 'US Salt Lake City', 'US Silicon Valley', 'US South Carolina',
    'US South Dakota', 'US Tennessee', 'US Vermont', 'US Virginia', 'US Washington DC', 'US West Streaming Optimized',
    'US West Virginia', 'US Wilmington', 'US Wisconsin', 'US Wyoming', 'Ukraine', 'United Arab Emirates', 'Uruguay',
    'Uzbekistan', 'Venezuela', 'Vietnam', 'ZA Streaming Optimized',
)
SUPPORTED = {n.lower(): n for n in REGION_ORDER}


def slug(region: str | None) -> str:
    """A region as a container and profile name part: lower case, letters and digits, `-` between."""
    if not region:
        return "auto"
    return re.sub(r"[^a-z0-9]+", "-", region.lower()).strip("-")[:24] or "auto"


def known(name: str | None) -> Region | None:
    """A region by its name as gluetun names it, else by a country's name or code (its first region in REGIONS: the
    model says "Japan", gluetun calls it "JP Tokyo")."""
    text = (name or "").strip().lower()
    return BY_NAME.get(text) or next((r for r in REGIONS if text and text in (r.country.lower(),
                                                                            r.country_name.lower())), None)


def supported(name: str | None) -> str | None:
    """A region name as the pinned gluetun image writes it (REGION_ORDER, case ignored), or None."""
    return SUPPORTED.get((name or "").strip().lower())


def canonical(name: str | None) -> str | None:
    """A region as gluetun names it: a name the pinned image knows, or a country by name or code (its first region
    in REGIONS); None when neither."""
    r = known(name)
    return r.name if r is not None else supported(name)


def closest(name: str, n: int = 3) -> list[str]:
    """The known regions nearest to a name: a country's (by name or code), else the closest spellings."""
    text = (name or "").strip().lower()
    by_country = [r.name for r in REGIONS if text in (r.country.lower(), r.country_name.lower())]
    if by_country:
        return by_country[:n]
    words: dict[str, str] = {}                    # a spelling -> the region it stands for (a country: its first)
    for r in REGIONS:
        words.setdefault(r.country_name.lower(), r.name)
    for r in REGION_ORDER:
        words.setdefault(r.lower(), r)
    found = difflib.get_close_matches(text, list(words), n=n * 2, cutoff=0.4)
    return list(dict.fromkeys(words[w] for w in found))[:n] or [r.name for r in REGIONS[:n]]


def setting() -> str | None:
    """SCOUT_VPN_REGION: the person's override (one region the pinned image knows, REGION_ORDER), as gluetun writes
    it, or None. Anything else is a VpnError with the closest names."""
    raw = os.environ.get(REGION_VAR, "").strip()
    if not raw:
        return None
    if not REGION_RE.fullmatch(raw):
        raise VpnError(f"{REGION_VAR}={raw[:40]!r} is not a plain region name; fix: one PIA region as gluetun names "
                       f"it (letters, spaces, dots, hyphens; e.g. {REGION_VAR}=\"DE Frankfurt\"), or leave it empty "
                       "for Scout to choose")
    name = supported(raw)
    if name is None:
        raise VpnError(f"{REGION_VAR}={raw[:40]!r} is no PIA region the pinned gluetun image knows; fix: one of "
                       f"{', '.join(closest(raw))} (scout/vpn.py REGION_ORDER lists them all), or leave it empty for "
                       "Scout to choose")
    return name


def _place(region: str) -> int:
    name = supported(region)
    if name is None:
        raise VpnError(f"no PIA region {str(region)[:40]!r} the pinned gluetun image knows; fix: one of "
                       f"{', '.join(closest(str(region)))}")
    return REGION_ORDER.index(name)


def port_for(region: str | None) -> int:
    """The region's proxy port on the VM's 127.0.0.1: the automatic container's AUTO_PROXY_PORT, else the region's
    own by its place in REGION_ORDER (stable: the order is only appended to). A name the image does not know: a
    VpnError."""
    if not region:
        return AUTO_PROXY_PORT
    return PROXY_PORTS[1 + _place(region)]


def browser_port_for(region: str) -> int:
    """The DevTools port of the region's derived browser profile, by the same place."""
    return BROWSER_PORTS[_place(region)]


def container_name(region: str | None) -> str:
    return f"{PREFIX}-{slug(region)}"


def run_args(region: str | None) -> list[str]:
    """`podman run`'s arguments for a region's container (None: gluetun's automatic choice), the label left out (it
    is their hash). Only its proxy is published, only on the VM's 127.0.0.1. No NET_RAW (gluetun's health check falls
    back to DNS)."""
    env = {"VPN_SERVICE_PROVIDER": "private internet access", "VPN_TYPE": "openvpn", "HTTPPROXY": "on",
           "HTTPPROXY_LISTENING_ADDRESS": f":{CONTAINER_PORT}"}
    if region:
        env["SERVER_REGIONS"] = region
    out = ["-d", "--name", container_name(region), "--cap-add", "NET_ADMIN", "--device", "/dev/net/tun",
           "-p", f"127.0.0.1:{port_for(region)}:{CONTAINER_PORT}"]
    for s in SECRETS:
        out += ["--secret", s]
    for k, v in env.items():
        out += ["-e", f"{k}={v}"]
    return out + [IMAGE]


def config_label(region: str | None) -> str:
    """A container's configuration: a hash of the image and every setting it runs with."""
    return hashlib.sha256(json.dumps(run_args(region)).encode()).hexdigest()


# -- what Scout keeps in SCOUT_HOME -----------------------------------------------------------------------------------

def path() -> Path:
    from .config import outside_repository, scout_home
    return outside_repository(scout_home() / FILE, "the VPN's notes")


@contextmanager
def _locked(p: Path) -> Iterator[None]:
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(p.with_name(p.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _read() -> dict:
    try:
        raw = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _update(change: Callable[[dict], None]) -> None:
    p = path()
    with _locked(p):
        data = _read()
        change(data)
        fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=p.name + ".", suffix=".tmp")    # 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=1)
            os.replace(tmp, p)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


def _host_key(host: Any) -> str:
    return hashlib.sha256(str(host.target).encode()).hexdigest()[:16]


def _used(host: Any, name: str) -> None:
    def change(d: dict) -> None:
        d.setdefault("used", {}).setdefault(_host_key(host), {})[name] = round(time.time(), 3)
    try:
        _update(change)
    except OSError:
        pass


def last_used(host: Any) -> dict[str, float]:
    return dict(_read().get("used", {}).get(_host_key(host), {}))


def reserve(host: Any, name: str) -> None:
    """This process uses a container (or is about to start it): no automatic removal takes it while the process
    lives and for RESERVE_SECONDS after its last use, which bridges the time before the task's record is saved with
    its region (liveness, `in_use_by_live_tasks`, then protects it). In $SCOUT_HOME/vpn.json, keyed by pid and the
    process's start time (a reused pid never holds one)."""
    from . import liveness
    me = {"start": liveness.own_start(), "at": round(time.time(), 3)}

    def change(d: dict) -> None:
        d.setdefault("reserved", {}).setdefault(_host_key(host), {}).setdefault(name, {})[str(os.getpid())] = me
    try:
        _update(change)
    except OSError as e:
        raise VpnError(f"cannot reserve the VPN container {name}: {e}; check SCOUT_HOME permissions") from e


def release(host: Any, name: str) -> None:
    """This process no longer needs the container (the automatic one, once the task's region is learnt)."""
    with _ENSURE_LOCK:
        _drop_lease(host, name)

    def change(d: dict) -> None:
        (d.get("reserved", {}).get(_host_key(host), {}).get(name) or {}).pop(str(os.getpid()), None)
    try:
        _update(change)
    except OSError:
        pass


def reserved(host: Any, *, others_only: bool = False) -> dict[str, list[int]]:
    """{container name: [pid, …]} of the live processes on this machine holding a fresh reservation (`reserve`);
    `others_only`: not this process's."""
    from . import liveness
    now, out = time.time(), {}
    for name, holders in (_read().get("reserved", {}).get(_host_key(host), {}) or {}).items():
        for pid_text, h in (holders or {}).items():
            try:
                pid = int(pid_text)
            except ValueError:
                continue
            if others_only and pid == os.getpid():
                continue
            if now - float((h or {}).get("at") or 0) > RESERVE_SECONDS:
                continue
            if pid != os.getpid() and (not h.get("start") or liveness.process_start(pid) != h.get("start")):
                continue
            out.setdefault(name, []).append(pid)
    return out


# -- the VM's own location (the `near` rule) ------------------------------------------------------------------------

LEARN_CODE = ("import json,urllib.request;"
              f"d=json.load(urllib.request.urlopen({ECHO_URL!r},timeout={LEARN_SECONDS - 10:g}));"
              "print(json.dumps({'country':d.get('country'),'loc':d.get('loc')}))")


def vm_location(host: Any, learn: bool = True) -> dict | None:
    """{"country": "DE", "loc": [lat, lon]} of the VM, learnt once (one direct request from the VM to ECHO_URL; only
    the country and the position come back, rounded to a degree here: the VM's address stays on the VM) and kept in
    $SCOUT_HOME/vpn.json. None when unknown (`learn=False`: never asked; the doctor)."""
    seen = _read().get("vm", {}).get(_host_key(host))
    if isinstance(seen, dict) and seen.get("country"):
        return seen
    if not learn:
        return None
    try:
        r = _ssh(host, ["python3", "-c", LEARN_CODE], timeout=LEARN_SECONDS)
        got = json.loads(r.stdout.decode(errors="replace").strip().splitlines()[-1]) if r.returncode == 0 else None
    except (VpnError, ValueError, IndexError):
        got = None
    if not isinstance(got, dict) or not re.fullmatch(r"[A-Z]{2}", str(got.get("country") or "")):
        return None
    loc = None
    try:
        lat, lon = (round(float(v)) for v in str(got.get("loc") or "").split(","))
        loc = [lat, lon]
    except ValueError:
        pass
    found = {"country": got["country"], "loc": loc, "at": round(time.time(), 3)}

    def change(d: dict) -> None:
        d.setdefault("vm", {})[_host_key(host)] = found
    try:
        _update(change)
    except OSError:
        pass
    return found


def _distance(a: tuple[float, float], b: tuple[float, float]) -> float:
    la1, lo1, la2, lo2 = (math.radians(v) for v in (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371 * math.asin(min(1.0, math.sqrt(h)))


def nearest(location: dict) -> Region | None:
    """PIA's region in that country (the nearest of them when the position is known), else the nearest region."""
    loc = location.get("loc")
    pos = (float(loc[0]), float(loc[1])) if isinstance(loc, (list, tuple)) and len(loc) == 2 else None
    same = [r for r in REGIONS if r.country == location.get("country")]
    pool = same or (list(REGIONS) if pos else [])
    if not pool:
        return None
    return min(pool, key=lambda r: _distance(pos, (r.lat, r.lon))) if pos else pool[0]


def region_from_log(lines: list[str]) -> Region | None:
    """The region of the country gluetun reports after a connect (its public-address line; the address is never
    kept): the first of REGIONS in that country."""
    for line in reversed(lines):
        m = PUBLIC_IP_LINE.search(line)
        if m:
            name = m.group(1).strip().lower()
            return next((r for r in REGIONS if r.country_name.lower() == name), None)
    return None


# -- choosing the task's region -------------------------------------------------------------------------------------

@dataclass
class Choice:
    region: str | None      # None: gluetun's automatic choice
    rule: str
    why: str

    def said(self) -> str:
        where = f"the region {self.region}" if self.region else "a region gluetun picks"
        return f"the vpn route exits in {where} ({self.rule}: {self.why})"


@dataclass
class RuleContext:
    rec: Any                # the task's record, or None (no task: `scout fetch`, the live check)
    host: Any
    learn: bool = True      # the `near` rule may learn the VM's location


@dataclass(frozen=True)
class RegionRule:
    name: str
    meaning: str
    choose: Callable[[RuleContext], "tuple[str | None, str] | None"]    # (region, why), or None: does not apply


def _by_setting(c: RuleContext):
    r = setting()
    return (r, f"{REGION_VAR}={r}, the person's override") if r else None


def _by_record(c: RuleContext):
    r = getattr(c.rec, "vpn_region", None) if c.rec is not None else None
    if not r:
        return None
    last = c.rec.state.get("vpn_region") or {}
    return r, "kept in the task's record" + (f" (chosen by {last['rule']})" if last.get("rule") else "")


def _by_slot(c: RuleContext):
    """The task's --slot is a site profile based on one region's profile: that region (its sign-ins live there)."""
    slot = getattr(c.rec, "slot", None) if c.rec is not None else None
    if not slot:
        return None
    try:
        from .browser.config import load_browser_config
        p = load_browser_config().profiles.get(slot)
    except Exception:  # noqa: BLE001 - a config that cannot be read: the browser itself says what is wrong
        return None
    region = supported(p.vpn_region) if p is not None and p.vpn_region else None
    return (region, f"the task's site profile {slot} exits there") if region else None


def _by_asked(c: RuleContext):
    asked = (c.rec.state.get("vpn_region_asked") or {}) if c.rec is not None else {}
    r = asked.get("region")
    r = known(r).name if r and known(r) else r              # gluetun's name for it (a country asked by name)
    return (r, f"the model asked for it: {str(asked.get('reason') or '')[:120]}") if r else None


def _by_near(c: RuleContext):
    loc = vm_location(c.host, learn=c.learn)
    r = nearest(loc) if loc else None
    if r is None:
        return None
    # Only the region chosen and how: the VM's own country stays in $SCOUT_HOME/vpn.json (never the record or trace)
    return r.name, "the region nearest to the VM, chosen by proximity: the exit looks like the VM's own place"


def _by_any(c: RuleContext):
    return None, ("nothing else is known: gluetun's automatic choice, then fixed for the task from the country it "
                  "reports")


REGION_RULES: tuple[RegionRule, ...] = (
    RegionRule("setting", "SCOUT_VPN_REGION is set: the person's override wins", _by_setting),
    RegionRule("record", "the task already has a region: it keeps it from its first run to its last", _by_record),
    RegionRule("slot", "the task's --slot is a site profile of one region: its sign-ins live in that region",
               _by_slot),
    RegionRule("asked", "the model asked for a region before the vpn route first opened for the task", _by_asked),
    RegionRule("near", "PIA's region in the VM's own country, else the nearest one (the VM's location, learnt once)",
               _by_near),
    RegionRule("any", "nothing else is known: gluetun's automatic choice, fixed for the task after the connect",
               _by_any),
)


def choose(rec: Any, host: Any, *, learn: bool = True) -> Choice:
    """The task's region by REGION_RULES (the first that applies decides). Changes nothing (see `fix`)."""
    c = RuleContext(rec, host, learn)
    for rule in REGION_RULES:
        got = rule.choose(c)
        if got is not None:
            return Choice(got[0], rule.name, got[1])
    raise AssertionError("the last region rule always applies")          # pragma: no cover


def fix(rec: Any, choice: Choice) -> bool:
    """The choice kept in the task's record when it has none yet (the person's override replaces it; the automatic
    choice never reaches here: `ready` learns its country first, `learn_region`). True when the record changed."""
    if rec is None or not choice.region or getattr(rec, "vpn_region", None) == choice.region:
        return False
    if rec.vpn_region and choice.rule != "setting":
        return False
    rec.vpn_region = choice.region
    rec.state["vpn_region"] = {"region": choice.region, "rule": choice.rule, "why": choice.why[:200],
                               "at": round(time.time(), 3)}
    rec.state.pop("vpn_region_asked", None)
    return True


def learn_region(host: Any, seconds: float | None = None) -> Region:
    """After the automatic container connected: the region of the country gluetun reports (its public-address line;
    the address is never kept), waited for within UP_SECONDS. No such line, or a country REGIONS has no region for:
    a VpnError (the route is not ready: a task never runs on the automatic container, whose country changes at
    every reconnect)."""
    limit = UP_SECONDS if seconds is None else seconds
    end = time.monotonic() + limit
    while True:
        st = state(host, container_name(None), with_log=True)
        r = region_from_log(st.log)
        if r is not None:
            return r
        if any(PUBLIC_IP_LINE.search(line) for line in st.log):
            raise VpnError("gluetun connected in a country Scout has no region for, so the task's region cannot be "
                           f"fixed; fix: set {REGION_VAR} to a PIA region (scout/vpn.py REGION_ORDER)")
        if time.monotonic() >= end:
            raise VpnError(f"gluetun did not say within {limit:.0f} s in which country it connected, so the task's "
                           f"region cannot be fixed; fix: set {REGION_VAR}, or try again")
        time.sleep(POLL_SECONDS)


# A reason that says the site refuses the VPN (or a bot check) is no reason for another region: a region change is
# never a way past a block (rule 10). The structural guard is the route verdict (per host, every region): this only
# says so at once. Plain words, read in lower case.
BLOCK_REASONS = re.compile(r"\b(block(s|ed|ing)?|refus(e|es|ed|ing)|forbidden|denied|banned|403|429|captcha|bot[- ]"
                           r"?(check|detect\w*)|detect(s|ed)? (the )?vpn|vpn (is )?(detected|not allowed)|"
                           r"rate[- ]limit\w*)\b", re.I)


def request_region(rec: Any, name: str, reason: str, prepare: Callable[[str], Any] | None = None) -> dict:
    """The model's request for another region for its task (the tool `vpn_region`). Checked (an unknown name is
    refused with the closest known ones; at most MAX_REGION_CHANGES a task; the person's SCOUT_VPN_REGION wins; a
    reason that speaks of a block is refused: never a way past one), then, once the task's route is open,
    `prepare(region)` makes the new region ready (its container up, the browser moved); only when it returns is the
    change recorded and counted (finding of 2026-12-25: a switch that failed still counted, and left the HTTP client
    and the browser in two regions). Its return value is said in the answer's `browser`. Never changes the routes
    or a gate."""
    from .routes import VPN
    if VPN not in (rec.routes or ()):
        return {"error": "this task does not list the vpn route: its region does not apply"}
    reason = " ".join(str(reason or "").split())[:300]
    if not reason:
        return {"error": "say why (a page that is not available in this country, content about one country)"}
    if BLOCK_REASONS.search(reason):
        return {"error": "a region change is not a way past a block: a site that refuses the VPN (or shows a bot "
                         "check) is handled by the task's routes (the next listed one), or reported, or handed to "
                         "a person; ask for another region only for content of another country"}
    found = canonical(name)
    if found is None:
        return {"error": f"no PIA region {str(name)[:40]!r}; the closest known ones: {', '.join(closest(name))}"}
    try:
        over = setting()
    except VpnError as e:
        return {"error": str(e)}
    if over:
        return {"error": f"the person set {REGION_VAR}={over}, which wins over a request: the region stays {over}"}
    current = rec.vpn_region or (rec.state.get("vpn_region_asked") or {}).get("region")
    if current and current.lower() == found.lower():
        return {"region": found, "changed": False, "note": "the task already exits there"}
    changes = rec.state.setdefault("vpn_region_changes", [])
    if len(changes) >= MAX_REGION_CHANGES:
        return {"error": f"the region was changed {len(changes)} times in this task already (at most "
                         f"{MAX_REGION_CHANGES}); it stays {current}"}
    done = None
    if rec.vpn_region and prepare is not None:
        try:
            done = prepare(found)
        except (VpnUnavailable, ValueError) as e:
            return {"error": f"the region stays {current}: {found} cannot be used now ({str(e)[:300]})",
                    "changed": False}
    at = round(time.time(), 3)
    changes.append({"from": current, "to": found, "reason": reason, "at": at})
    if rec.vpn_region:
        rec.vpn_region = found
        rec.state["vpn_region"] = {"region": found, "rule": "asked", "why": reason[:200], "at": at}
    else:
        rec.state["vpn_region_asked"] = {"region": found, "reason": reason, "at": at}
    r = known(found)
    out = {"region": found, "was": current, "changed": True, "changes_left": MAX_REGION_CHANGES - len(changes),
           "note": f"the task's vpn requests now leave from {r.country_name if r else found}; the routes and every "
                   "gate stay as they are (a site that refuses the VPN is the next listed route, not another region)"}
    if done:
        out["browser"] = str(done)
    return out


VPN_REGION_TOOL = {"type": "function", "function": {
    "name": "vpn_region",
    "description": "Ask for another VPN region (exit country) for this task, which goes through the vpn route: when a "
                   "page says it is not available in the current country, or the task is about one country's content. "
                   f"At most {MAX_REGION_CHANGES} changes a task; the person's SCOUT_VPN_REGION wins. Not a way "
                   "around a block: a site that refuses the VPN is handled by the task's routes.",
    "parameters": {"type": "object", "properties": {
        "region": {"type": "string", "description": "a PIA region name, e.g. 'DE Frankfurt', 'UK London', 'US East'"},
        "reason": {"type": "string", "description": "why this country"}}, "required": ["region", "reason"]}}}


# -- the derived browser profiles -----------------------------------------------------------------------------------

def derived_name(base: str, region: str) -> str:
    name = f"{base}-{slug(region)}"
    if len(name) <= 40:
        return name
    return name[:29] + "-" + hashlib.sha256(name.encode()).hexdigest()[:10]


def derive_profiles(cfg: Any) -> Any:
    """The browser config with one profile per region the pinned image knows (REGION_ORDER), derived from the vpn
    profile (`research-vpn-<slug>`: its own browser port, its proxy port the region's, `vpn_region` set), whatever
    SCOUT_VPN_REGION says now: a site profile or a task saved for one region still finds its profile. The vpn
    profile itself is the automatic container's (its proxy: AUTO_PROXY_PORT). Nothing when no vpn profile is
    configured. A configured profile that has a derived profile's name, or a port of the vpn's on the VM, is a
    ConfigError naming the file: a derived profile is never skipped or replaced (finding of 2026-12-25: an
    unproxied `research-vpn-de-frankfurt` was taken for the region's)."""
    from .browser.config import ConfigError
    names = cfg.search.vpn_profiles
    if not names or names[0] not in cfg.profiles:
        return cfg
    base = cfg.profiles[names[0]]
    proxy = urlparse(base.proxy or "")
    if proxy.scheme != "http" or proxy.hostname != "127.0.0.1":
        return cfg
    source = getattr(cfg, "source", "config/browsers.yaml")
    ours = set(PROXY_PORTS) | set(BROWSER_PORTS)
    for p in cfg.profiles.values():
        if p.host.name == base.host.name and p.port in ours:
            raise ConfigError(f"{source}: profile {p.name}: port {p.port} on {p.host.name} is one of the vpn "
                              f"route's (proxies and region browsers: scout/vpn.py PROXY_BLOCKS, BROWSER_BLOCKS); "
                              "fix: give it another port")
    profiles = dict(cfg.profiles)
    derived = []
    for region in REGION_ORDER:
        name = derived_name(base.name, region)
        if name in profiles:
            raise ConfigError(f"{source}: profile {name}: that name is the one Scout derives for the vpn region "
                              f"{region} (its proxy the region's VPN container); fix: rename the profile")
        profiles[name] = dataclasses.replace(base, name=name, port=browser_port_for(region),
                                             proxy=f"http://127.0.0.1:{port_for(region)}", vpn_region=region)
        derived.append(name)
    search = dataclasses.replace(cfg.search, vpn_profiles=tuple(names) + tuple(derived))
    return dataclasses.replace(cfg, profiles=profiles, search=search)


def profile_problem(cfg: Any, name: str, region: str | None) -> str | None:
    """Before a browser on the vpn route starts: None when the profile is the region's (derived for it, or a site
    profile based on one; the automatic one's for None), goes the vpn route and its proxy is the region's container
    on the VM's 127.0.0.1. Else why it must not start (a vpn browser without the region's proxy never starts)."""
    from .site_profiles import profile_route
    p = cfg.profiles.get(name)
    if p is None:
        return f"no browser profile {name}"
    if profile_route(cfg, name) != "vpn":
        return f"the profile {name} does not go the vpn route"
    want = supported(region) if region else None
    if region and want is None:
        return f"the task's region {str(region)[:40]!r} is no PIA region the pinned gluetun image knows"
    if (p.vpn_region or None) != want:
        return (f"the profile {name} exits in {p.vpn_region or 'the automatic region'}, and this task in "
                f"{want or 'the automatic region'}")
    proxy = f"http://127.0.0.1:{port_for(want)}"
    if (p.proxy or "") != proxy:
        return f"the profile {name} has the proxy {p.proxy or 'none'}, not the region's {proxy}"
    return None


def profile_for(cfg: Any, region: str | None) -> str:
    """The browser profile of a region: the derived one, or the vpn profile itself for the automatic choice; checked
    by `profile_problem` (a VpnError when it is not the region's)."""
    names = cfg.search.vpn_profiles
    if not names:
        raise VpnError("config/browsers.yaml names no search.vpn_profile; fix: set search.vpn_profile: research-vpn")
    name = derived_name(names[0], region) if region else names[0]
    if name not in cfg.profiles:
        raise VpnError(f"no browser profile for the region {region}; fix: check that search.vpn_profile's proxy is "
                       f"http://127.0.0.1:{AUTO_PROXY_PORT}")
    problem = profile_problem(cfg, name, region)
    if problem:
        raise VpnError(f"the vpn browser is not started: {problem}; fix: check config/browsers.yaml's "
                       "search.vpn_profile and its proxy")
    return name


# -- the failures ---------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Failure:
    name: str
    pattern: re.Pattern
    cause: str
    fix: str                  # may name {secrets}, {secrets_rm} and {target}
    example: str              # a text it must recognise (tests)
    in_log: bool = False      # gluetun's own log can show it (else only podman's output: a pull, a run)


# What podman or gluetun's log says, read in order: the first match decides. A log line is matched, never shown
# (gluetun logs the exit's public address).
FAILURES: tuple[Failure, ...] = (
    Failure("podman-missing",
            re.compile(r"podman: (command )?not found|podman: No such file|^podman=missing", re.I | re.M),
            "podman is not installed on the VM", "rerun deploy/browser-vm/setup.sh on the VM (it installs podman)",
            "sh: 1: podman: not found"),
    Failure("auth", re.compile(r"AUTH_FAILED"),
            "PIA refused the credentials (AUTH_FAILED): the podman secrets hold a wrong user name or password",
            "create both secrets again with the right values ({secrets}; docs/SETUP.md §7.4): `ssh {target} podman "
            "secret rm {secrets_rm}`, then the two `read -rs` commands there",
            "2026-12-23T10:00:00Z ERROR [openvpn] AUTH: Received control message: AUTH_FAILED", in_log=True),
    Failure("no-tun", re.compile(r"/dev/net/tun|TUN device is not available", re.I),
            "the VM has no usable TUN device for the container",
            "on the VM, check that /dev/net/tun exists with mode 0666 (`ls -l /dev/net/tun`; `sudo modprobe tun` "
            "loads it)", 'Error: crun: error gathering device information while adding custom device "/dev/net/tun"', in_log=True),
    Failure("region", re.compile(r"region value .* is not valid|server_regions? .*not valid|no server found", re.I),
            "PIA (gluetun) has no region by that name",
            "unset SCOUT_VPN_REGION, or set it to one of gluetun's PIA region names (`ssh {target} podman logs` of the "
            "container lists them); a name in scout/vpn.py's REGIONS that gluetun does not know is fixed there",
            'ERROR VPN settings: server selection: region value "Atlantis" is not valid', in_log=True),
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


def explain(text: str, *, log: bool = False) -> Failure | None:
    """The first failure the text shows. `log`: the text is gluetun's own log, read only for the failures it can
    show (`in_log`): OpenVPN's own warnings (a TLS handshake that failed, a timeout) are gluetun retrying, never a
    pull or a disk problem (the live check of 2026-12-23 read "TLS handshake failed" as a failed image pull)."""
    return next((f for f in FAILURES if (f.in_log or not log) and f.pattern.search(text or "")), None)


def _fix(f: Failure, host: Any) -> str:
    return f.fix.format(secrets=" and ".join(SECRETS), secrets_rm=" ".join(SECRETS), target=_ssh_shown(host))


def _ssh_shown(host: Any) -> str:
    """How the person reaches the VM as Scout does (`ssh -i <key> -o IdentitiesOnly=yes -- user@vm`), as one shell
    text (the values from config/browsers.yaml and .env at run time; none in the repository)."""
    return shlex.join([*host.ssh_opts, "--", host.target])


def secret_fix(host: Any, missing: list[str]) -> str:
    """The command the person runs on their own machine for each missing secret: the value read from the terminal
    without echo and sent on ssh's stdin, never on a command line or in a file."""
    cmds = [f"read -rs P && printf %s \"$P\" | ssh {_ssh_shown(host)} podman secret create {name} -; unset P"
            for name in missing]
    return ("create the missing podman secret" + ("s" if len(missing) > 1 else "") + " on the VM, as its Scout user "
            "(type the value after each command; nothing is shown): " + " ; then ".join(f"`{c}`" for c in cmds)
            + " (docs/SETUP.md §7.4)")


# -- the containers on the VM ---------------------------------------------------------------------------------------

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


# One ssh call. Prints `podman=ok|missing`, one `secret=<name>` per secret that exists (names only: `podman secret
# ls` never shows a value), `image=yes|no`, one `other=<name>|<state>` per scout-vpn container, the asked one's
# `container=<status>|<label>` (or `missing|`) and for a running one `health=healthy|unhealthy|none`, then (`$4` =
# yes) the log's tail after `log:`.
STATE_SCRIPT = r"""
if ! command -v podman >/dev/null 2>&1; then echo podman=missing; exit 0; fi
echo podman=ok
podman secret ls --format '{{.Name}}' 2>/dev/null | sed 's/^/secret=/'
if podman image exists "$1" 2>/dev/null; then echo image=yes; else echo image=no; fi
podman ps -a --format '{{.Names}}|{{.State}}' 2>/dev/null | grep "^$6" | sed 's/^/other=/'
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
    name: str = ""
    region: str | None = None
    podman: bool = True
    secrets: set[str] = field(default_factory=set)
    image: bool = False
    status: str = "missing"               # running / exited / created / … / missing
    label: str = ""
    health: str | None = None             # healthy / unhealthy / none (no health check defined) / None (not running)
    others: dict[str, str] = field(default_factory=dict)     # every scout-vpn container: its state
    log: list[str] = field(default_factory=list, repr=False)  # the log's tail when asked: matched, never shown

    @property
    def running(self) -> bool:
        return self.status == "running"

    @property
    def current(self) -> bool:
        return self.label == config_label(self.region)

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
                if DOWN_WORDS.search(line) or explain(line, log=True):
                    return False
        return False

    def failure(self) -> Failure | None:
        return explain("\n".join(self.log), log=True)

    def shown(self) -> str:
        """For the doctor and the notes: never a log line."""
        parts = [f"the container {self.name} is {self.status}"]
        if self.running:
            parts.append("its tunnel is up" if self.up else "its tunnel is not up")
            if not self.current:
                parts.append("with an older configuration")
        parts.append("the image is there" if self.image else "the image is not pulled yet")
        return ", ".join(parts)


def state(host: Any, name: str | None = None, *, region: str | None = None, with_log: bool = False,
          timeout: float = STATE_SECONDS) -> State:
    """A container on the VM (`name`, else the region's), and every scout-vpn container, in one ssh call."""
    name = name or container_name(region)
    if region is None and name != container_name(None):
        region = next((r for r in REGION_ORDER if container_name(r) == name), None)
    script_args = [IMAGE, name, LABEL, "yes" if with_log else "no", str(LOG_LINES), PREFIX]
    r = _ssh(host, ["sh", "-c", STATE_SCRIPT, "scout-vpn", *script_args], timeout=timeout)
    if r.returncode == 255:
        raise VpnError(f"ssh {host.target} failed: {r.stderr.decode(errors='replace').strip()[-300:]}; fix: run "
                       "`python -m scout doctor`")
    out = State(name=name, region=region)
    for line in r.stdout.decode(errors="replace").splitlines():
        if line.startswith("log:"):
            out.log.append(line[4:])
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if key == "podman":
            out.podman = value == "ok"
        elif key == "secret":
            out.secrets.add(value)
        elif key == "image":
            out.image = value == "yes"
        elif key == "other":
            other, _, st = value.partition("|")
            out.others[other] = st or "?"
        elif key == "container":
            status, _, label = value.partition("|")
            out.status, out.label = status or "missing", label.strip()
        elif key == "health":
            out.health = value
    if r.returncode != 0 and out.podman and not r.stdout.strip():
        raise VpnError(f"asking podman about {name} on the VM failed: {r.stderr.decode(errors='replace')[-300:]}; "
                       "fix: run `python -m scout doctor`")
    if not out.podman:
        f = explain("podman=missing")
        raise VpnError(f"{f.cause}; fix: {f.fix}")
    return out


def _say(text: str) -> None:
    print(f"scout: {text}", file=sys.stderr, flush=True)


_ADDRESS = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b|\b[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7}\b", re.I)


def _no_address(text: str) -> str:
    """podman's own words, with any address in them taken out (an error never shows the VPN's exit)."""
    return _ADDRESS.sub("<address>", text)


def _failed(host: Any, what: str, text: str, name: str = PREFIX) -> VpnError:
    f = explain(text)
    if f is not None:
        return VpnError(f"{what}: {f.cause}; fix: {_fix(f, host)}")
    tail = " | ".join(line.strip() for line in (text or "").strip().splitlines()[-2:])
    return VpnError(f"{what} (podman said: {_no_address(tail)[-300:] or 'nothing'}); fix: read `ssh "
                    f"{_ssh_shown(host)} podman logs {name}` on the VM, or run `python scripts/vpn_check.py`")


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


def start(host: Any, region: str | None) -> None:
    """A region's container, removed first (any state), then started with the current configuration."""
    name = container_name(region)
    _ssh(host, ["podman", "rm", "-f", "--ignore", name], timeout=RUN_SECONDS)
    r = _ssh(host, ["podman", "run", "--label", f"{LABEL}={config_label(region)}", *run_args(region)],
             timeout=RUN_SECONDS)
    if r.returncode != 0 and re.search(rb"already in use", r.stderr):
        return                            # another Scout run started it a moment ago: wait_up decides
    if r.returncode != 0:
        raise _failed(host, f"starting the VPN container {name} failed", r.stderr.decode(errors="replace"), name)


def stop(host: Any, region: str | None = None, *, name: str | None = None) -> None:
    """For the person and the tests: a container removed (Scout itself leaves them running between tasks)."""
    name = name or container_name(region)
    r = _ssh(host, ["podman", "rm", "-f", "--ignore", name], timeout=RUN_SECONDS)
    if r.returncode != 0:
        raise _failed(host, f"removing the VPN container {name} failed", r.stderr.decode(errors="replace"), name)
    with _ENSURE_LOCK:
        _drop_lease(host, name)


def wait_up(host: Any, region: str | None, seconds: float | None = None) -> State:
    """Until the region's tunnel is up; a failure the log names, a container that stopped, or the time limit: a
    VpnError."""
    limit = UP_SECONDS if seconds is None else seconds
    end = time.monotonic() + limit
    name = container_name(region)
    while True:
        st = state(host, region=region, with_log=True)
        if st.up:
            return st
        f = st.failure()
        if f is not None:
            raise VpnError(f"the VPN container {name} did not connect: {f.cause}; fix: {_fix(f, host)}")
        if not st.running:
            raise VpnError(f"the VPN container {name} stopped ({st.status}) before its tunnel came up; fix: read "
                           f"`ssh {_ssh_shown(host)} podman logs {name}` on the VM")
        if time.monotonic() >= end:
            raise VpnError(f"the VPN tunnel of {name} did not come up within {limit:.0f} s (the container runs, PIA "
                           f"did not connect); fix: run `python scripts/vpn_check.py`, or read `ssh {_ssh_shown(host)} "
                           f"podman logs {name}` on the VM")
        time.sleep(POLL_SECONDS)


def live_owners() -> dict[str, set[str]]:
    """{container name: {task id, …}} of the regions live tasks on this machine use (run.json alive, liveness)."""
    from . import liveness
    from .task import TaskRecord, tasks_dir
    out: dict[str, set[str]] = {}
    root = tasks_dir()
    if not root.is_dir():
        return out
    for folder in root.iterdir():
        info = liveness.read(folder)
        if info is None or liveness.alive(info) is False:
            continue
        try:
            rec = TaskRecord.load(folder.name)
        except (OSError, ValueError, TypeError):
            continue
        if "vpn" in (rec.routes or ()):
            out.setdefault(container_name(getattr(rec, "vpn_region", None)), set()).add(rec.id)
    return out


def in_use_by_live_tasks() -> dict[str, str]:
    """{container name: a task id} of the regions live tasks on this machine use."""
    return {name: sorted(ids)[0] for name, ids in live_owners().items()}


def owners(host: Any, name: str, *, task: str | None = None, others_only: bool = False) -> list[str]:
    """Who uses a container now, for every automatic removal: live tasks (but `task`, the one asking) and live
    processes holding a reservation (`others_only`: but this one). Empty: it may be removed."""
    who = [f"task {t}" for t in sorted(live_owners().get(name, set()) - {task})]
    who += [f"process {p}" for p in reserved(host, others_only=others_only).get(name, [])]
    if not who:
        if others_only:
            _drop_lease(host, name)  # under the VM inventory lock, before checking for other clients
        if _leased_elsewhere(host, name):
            who.append("another Scout process on the VM")
    return who


def make_room(host: Any, st: State, notify: Callable[[str], Any]) -> None:
    """Before a new container starts: at most MAX_VPN_CONTAINERS on the VM. One no live task uses is removed, a stopped
    one first, then the least recently used; none can be: a VpnError (the route cannot be used now)."""
    others = {n: s for n, s in st.others.items() if n != st.name}
    if len(others) < MAX_VPN_CONTAINERS:
        return
    busy = {n: owners(host, n) for n in others}
    used = last_used(host)
    free = sorted((n for n in others if not busy[n]),
                  key=lambda n: (others[n] == "running", used.get(n, 0.0)))
    need = len(others) - MAX_VPN_CONTAINERS + 1
    if len(free) < need:
        who = sorted({w for ws in busy.values() for w in ws})
        raise VpnError(f"the VM already runs {len(others)} VPN containers (at most {MAX_VPN_CONTAINERS}) and live "
                       f"tasks use them ({', '.join(who)}); fix: wait until one of them ends, "
                       "or run this task in one of their regions (SCOUT_VPN_REGION)")
    for name in free[:need]:
        notify(f"removing the VPN container {name} (no live task uses it) to make room for {st.name}")
        stop(host, name=name)


LOCK_OPEN = ("import fcntl,os,sys\n"
             f"p=os.path.join(os.path.expanduser('~'),{VM_LOCK_FILE!r})\n"
             "os.makedirs(os.path.dirname(p),mode=0o700,exist_ok=True)\n"
             "fd=os.open(p,os.O_CREAT|os.O_RDWR,0o600)\n"
             )
LOCK_CODE = (LOCK_OPEN +
             "fcntl.flock(fd,fcntl.LOCK_EX)\n"
             "print('locked',flush=True)\n"
             "sys.stdin.read()\n")


@contextmanager
def vm_lock(host: Any, timeout: float | None = None, *, shared: str | None = None) -> Iterator[subprocess.Popen]:
    """One ensure at a time on the VM, for every Scout process on every machine (the inventory, the removals and the
    start under it; finding of 2026-12-25: two processes each started a fourth container): an flock on the VM, held
    by a small python3 over ssh (rule 8) until its standard input closes. A holder that dies (ssh lost) releases it
    by itself. Waiting longer than LOCK_SECONDS is a VpnError."""
    import select
    limit = LOCK_SECONDS if timeout is None else timeout
    code = LOCK_CODE
    if shared:
        code = code.replace(VM_LOCK_FILE, _lease_path(shared)).replace("LOCK_EX", "LOCK_SH")
    argv = ["ssh", *hosts.SSH_OPTS, *host.ssh_opts, "--", host.target, shlex.join(["python3", "-c", code])]
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as e:
        raise VpnError(f"ssh could not be started ({e}); fix: install OpenSSH's client") from None
    try:
        got, end = b"", time.monotonic() + limit
        while b"\n" not in got:
            left = end - time.monotonic()
            if left <= 0:
                raise VpnError(f"another Scout has held the VPN lock on the VM for over {limit:.0f} s (it is "
                               "starting a VPN container); fix: try again in a few minutes")
            ready_fds, _, _ = select.select([proc.stdout], [], [], min(left, 1.0))
            if ready_fds:
                chunk = os.read(proc.stdout.fileno(), 64)
                if not chunk:
                    err = (proc.stderr.read() or b"").decode(errors="replace").strip()
                    raise VpnError(f"the VPN lock on the VM could not be taken ({err[-300:] or 'ssh ended'}); fix: "
                                   "run `python -m scout doctor`")
                got += chunk
        if got.strip() != b"locked":
            raise VpnError("the VPN lock on the VM answered something else; fix: run `python -m scout doctor`")
        yield proc
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(5)


# Every client takes a shared per-container lock while still holding the VM inventory
# lock. Only the inventory lock holder may check for an exclusive lock and remove.
_LEASES: dict[tuple[str, str], tuple[ExitStack, subprocess.Popen]] = {}


def _lease_path(name: str) -> str:
    return VM_LOCK_FILE + "." + hashlib.sha256(name.encode()).hexdigest()


def _leased_elsewhere(host: Any, name: str) -> bool:
    code = LOCK_OPEN.replace(VM_LOCK_FILE, _lease_path(name)) + (
        "try: fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)\n"
        "except BlockingIOError: sys.exit(3)\n")
    result = _ssh(host, ["python3", "-c", code], timeout=LOCK_SECONDS)
    if result.returncode not in (0, 3):
        raise VpnError("cannot check VPN use on the VM; run python -m scout doctor")
    return result.returncode == 3


def _drop_lease(host: Any, name: str) -> None:
    key = host.target, name
    with _LOCK:
        _ENSURED.pop(key, None)
    held = _LEASES.pop(key, None)
    if held:
        held[0].close()


def _hold_lease(host: Any, name: str) -> None:
    key = host.target, name
    if key in _LEASES and _LEASES[key][1].poll() is None:
        return
    _drop_lease(host, name)
    stack = ExitStack()
    proc = stack.enter_context(vm_lock(host, shared=name))
    _LEASES[key] = stack, proc


def ensure(host: Any, region: str | None = None, notify: Callable[[str], Any] | None = None, *,
           task: str | None = None) -> str:
    """A region's container (None: the automatic one) running with the current configuration and its tunnel up.
    What was done: "current" (nothing), "started", "restarted" (another configuration, or stopped), "pulled" (the
    image first). A VpnError names the cause and the fix. One at a time in this process."""
    with _ENSURE_LOCK, vm_lock(host):
        return _ensure(host, region, notify or _say, task)


def _ensure(host: Any, region: str | None, notify: Callable[[str], Any], task: str | None = None) -> str:
    st = state(host, region=region)
    if st.missing_secrets:
        raise VpnError(f"the VPN's credentials are not on the VM: no podman secret {' or '.join(st.missing_secrets)} "
                       f"for the Scout user; fix: {secret_fix(host, st.missing_secrets)}")
    reserve(host, st.name)                 # before anything: no other Scout's make_room takes it from now on
    if st.running and st.current:
        if not st.up:
            wait_up(host, region)          # gluetun reconnects by itself, inside its region
        _remember(host, region)
        return "current"
    if st.status != "missing":             # even a stopped container may belong to a live task
        who = owners(host, st.name, task=task, others_only=True)
        if who:
            raise VpnError(f"the VPN container {st.name} needs replacement, and {', '.join(who)} "
                           "uses it now: Scout does not remove it under them; fix: wait until it ends (then it is "
                           "started again with the current configuration), or run `python -m scout stop` on it")
    done = "started" if st.status == "missing" else "restarted"
    if not st.image:
        pull(host, notify)
        done = "pulled"
    if st.status == "missing":
        make_room(host, st, notify)
    else:
        notify(f"the VPN container {st.name} is {st.status}" + ("" if st.current else ", with an older configuration")
               + ": starting it again")
    start(host, region)
    wait_up(host, region)
    notify(f"the VPN container {st.name} is up ({'region ' + region if region else 'automatic region'})")
    _remember(host, region)
    return done


# -- this process's memory of a passed ensure ------------------------------------------------------------------------

_ENSURED: dict[tuple[str, str], tuple[float, str]] = {}
_LOCK = threading.Lock()
_ENSURE_LOCK = threading.RLock()


def _remember(host: Any, region: str | None) -> None:
    name = container_name(region)
    _hold_lease(host, name)
    with _LOCK:
        _ENSURED[(host.target, name)] = (time.monotonic(), config_label(region))
    _used(host, name)
    reserve(host, name)


def forget() -> None:
    with _ENSURE_LOCK:
        with _LOCK:
            _ENSURED.clear()
        for stack, _ in _LEASES.values():
            stack.close()
        _LEASES.clear()


@contextmanager
def switch_destination(host: Any, region: str, notify: Callable[[str], Any], *, task: str) -> Iterator[None]:
    """Keep the destination only if preparation succeeds. Reservations are process-wide, so serialize
    the ownership check through browser startup with other ensures in this process."""
    name = container_name(region)
    with _ENSURE_LOCK:
        held = (host.target, name) in _LEASES or os.getpid() in reserved(host).get(name, ())
        try:
            ensure_cached(host, region, notify, task=task)
            yield
        except BaseException:
            if not held:
                release(host, name)
            raise


def ensure_cached(host: Any, region: str | None = None, notify: Callable[[str], Any] | None = None, *,
                  task: str | None = None) -> str:
    """`ensure`, unless one passed for this host, region and configuration less than FRESH_SECONDS ago (each HTTP
    client of a task opens the route: one ssh call each would add up). When the tunnel went down since, requests
    through it fail and the verdicts say so."""
    with _ENSURE_LOCK:
        with _LOCK:
            seen = _ENSURED.get((host.target, container_name(region)))
        lease = _LEASES.get((host.target, container_name(region)))
        if (seen and lease and lease[1].poll() is None and seen[1] == config_label(region)
                and time.monotonic() - seen[0] < FRESH_SECONDS):
            reserve(host, container_name(region))          # still used by this process
            return "current"
        return ensure(host, region, notify, task=task)


# -- where the containers run, the tunnel and the check -------------------------------------------------------------

def vpn_host(cfg: Any = None) -> Any:
    """The host of the vpn route's browser profile (`search.vpn_profile` as configured, in both SCOUT_WHERE modes):
    the browser VM, where the containers run. A VpnError names the fix when none is configured."""
    if cfg is None:
        from .browser.config import load_browser_config
        cfg = load_browser_config()
    name = (cfg.search.vpn_profiles or (None,))[0]
    if not name:
        raise VpnError("config/browsers.yaml names no search.vpn_profile, so the vpn route has no host; fix: set "
                       "search.vpn_profile: research-vpn (a profile on the browser VM)")
    host = cfg.profile(name).host
    if host.kind != "ssh":
        raise VpnError(f"the vpn profile {name} is on {host.name}, not on the browser VM: the VPN containers run on "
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
def proxy_url(host: Any, port: int | None = None) -> Iterator[str]:
    """An HTTP proxy URL on this machine that reaches a proxy port of the VM's 127.0.0.1 through an SSH tunnel."""
    local = hosts.free_port()
    remote = AUTO_PROXY_PORT if port is None else port
    proc = subprocess.Popen(
        ["ssh", *hosts.SSH_OPTS, *host.ssh_opts, "-N", "-o", "ExitOnForwardFailure=yes",
         "-L", f"127.0.0.1:{local}:127.0.0.1:{remote}", "--", host.target],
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


def ready(rec: Any, host: Any, notify: Callable[[str], Any] | None = None, *, cached: bool = True) -> str:
    """The task's region chosen (REGION_RULES), its container ensured, then the region fixed in its record. With no
    rule but `any`, the automatic container connects first and the region is the country gluetun reports
    (`learn_region`); that region's own container is then the one used. Returns the concrete region in use: the vpn
    is never ready without one, and the region returned is the one whose proxy the task uses."""
    notify = notify or _say
    task = getattr(rec, "id", None)
    ens = ensure_cached if cached else ensure
    choice = choose(rec, host)
    if choice.region is None:
        ens(host, None, notify, task=task)
        found = learn_region(host)
        release(host, container_name(None))           # the automatic container was only asked where it went
        choice = Choice(found.name, "any", f"gluetun's automatic choice connected in {found.country_name}")
    ens(host, choice.region, notify, task=task)
    changed = fix(rec, choice)
    if changed or (rec is None and _said.add_once(choice.said())):
        notify(choice.said())
    return choice.region


class RegionTransport(httpx.BaseTransport):
    """The vpn route's transport for one HTTP client: each request goes through the proxy of the task's current region
    (a region the model asked for applies to the next request), each region's tunnel opened once on the client's
    stack. A region that cannot be used now is a connection failure (N1's verdict: the next listed route)."""

    def __init__(self, stack: ExitStack, rec: Any, host: Any, notify: Callable[[str], Any]):
        self.stack, self.rec, self.host, self.notify = stack, rec, host, notify
        self.inner: dict[str, httpx.BaseTransport] = {}
        self.fixed: str | None = None            # the region `ready` gave when the client opened (no task)
        self.lock = threading.Lock()

    def region(self) -> str | None:
        over = setting()
        if over:
            return over
        if self.rec is not None and getattr(self.rec, "vpn_region", None):
            return self.rec.vpn_region
        return self.fixed

    def open(self, region: str | None) -> httpx.BaseTransport:
        from . import net
        key = slug(region)
        with self.lock:
            t = self.inner.get(key)
            if t is None:
                ensure_cached(self.host, region, self.notify)
                url = self.stack.enter_context(proxy_url(self.host, port_for(region)))
                t = self.inner[key] = net._inner(url)
            return t

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        try:
            region = self.region()
            if not region:                  # never the automatic container: its country changes at each reconnect
                raise VpnError("the task has no vpn region fixed yet")
            t = self.open(region)
        except VpnUnavailable as e:
            raise httpx.ConnectError(f"the vpn route cannot be used now: {e}", request=request) from None
        return t.handle_request(request)

    def close(self) -> None:
        for t in self.inner.values():
            t.close()


def open_route(stack: ExitStack, notify: Callable[[str], Any] | None = None) -> httpx.BaseTransport:
    """The route's `open` for the task `routes.TASK` names (None: no task): its region ready, then a RegionTransport
    with that region's tunnel open."""
    notify = notify or _say
    host = vpn_host()
    rec = TASK.get()
    region = ready(rec, host, notify)
    t = RegionTransport(stack, rec, host, notify)
    t.fixed = region
    t.open(t.region())
    return t


def check_route(notify: Callable[[str], Any] | None = None) -> str | None:
    """The route's start check for the task `routes.TASK` names: its region chosen and fixed, its container ensured
    (started or pulled when needed, its tunnel up), then the proxy answering one CONNECT through the SSH tunnel. None
    when it passed; else the problem with the fix."""
    notify = notify or _say
    rec = TASK.get()
    try:
        host = vpn_host()
        region = ready(rec, host, notify, cached=False)     # the container it ensured (None: the automatic one)
        with proxy_url(host, port_for(region)) as url:
            problem = connect_check(url)
    except VpnUnavailable as e:
        return str(e)
    if problem is not None:
        return (f"the VPN proxy does not answer through the tunnel ({problem}); fix: run `python -m scout doctor`, "
                "or `python scripts/vpn_check.py`")
    return None


def region_note(rec: Any) -> str | None:
    """The run's note: the task's region, the rule that chose it and why (None: the task has none yet)."""
    if rec is None or not getattr(rec, "vpn_region", None):
        return None
    last = rec.state.get("vpn_region") or {}
    return (f"the vpn route exits in the region {rec.vpn_region} ({last.get('rule', 'record')}: "
            f"{last.get('why', 'kept in the task record')}); gluetun's reconnects stay in that region")


class _Once:
    def __init__(self):
        self.seen: set[str] = set()

    def add_once(self, text: str) -> bool:
        if text in self.seen:
            return False
        self.seen.add(text)
        return True


_said = _Once()
