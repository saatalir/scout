"""V2 S1: site profiles. A persistent browser profile for the sites a person signs in to, so a sign-in made in one
task is there in the next and sites do not share cookies.

    python -m scout profile add mybank --site mybank.example [--site D2 …] [--base research]
    python -m scout profile list
    python -m scout profile remove mybank          # the entry only; its browser data stays (the path is printed)
    python -m scout run --slot mybank "…"          # a task that uses it from the start (fixed per task)

A site profile is a copy of a base profile from config/browsers.yaml (default: the non-Tor profile of the current
`where` pair) with its own persistent data and its own port, unique among the profiles of that host. They are
personal (the sites a person signs in to), so they live in `$SCOUT_HOME/site-profiles.yaml`
(`SCOUT_SITE_PROFILES_FILE`), never in the repository; a local site profile keeps its browser data in
`$SCOUT_HOME/site-profiles/<name>`, a VM one in the helper's own folder for it there (`~/profiles/<name>`).
`load_browser_config()` merges them in, so `start_profile`, the VM helper and `open_browser` work unchanged.

A site profile's sites are stored domains as the vault keeps them (scout/sitematch.py): a page belongs to a site
profile when its host is one of its sites or a subdomain of one (http or https only); the most specific site wins.

A site profile goes the route of its base (`profile_route`): through Tor when its base is a Tor profile, through the
VPN when its base is the vpn profile (V2 N2), else directly. A task never uses a site profile whose route differs
from its browser's route: it does not move there (the tool result says why), and a `--slot` that contradicts it is
refused at start. The same site may belong to several site profiles when their routes differ (one per route), so a
task of any route has one to move to. `move_for` is the one rule for when a task's browser moves.
"""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import os
import socket
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import yaml

from . import sitematch
from .config import HomeError, outside_repository, scout_home

NAME_RE_TEXT = r"^[a-z0-9][a-z0-9_-]{0,39}$"     # the VM helper's rule for profile names (deploy/browser-vm)
PORT_START = 9400                                # site profiles take the first free port from here, per host


class SiteProfileError(ValueError):
    pass


@dataclass(frozen=True)
class SiteProfile:
    name: str
    sites: tuple[str, ...]          # stored domains (scout/sitematch.py): each matches itself and its subdomains
    base: str                       # the profile in config/browsers.yaml it copies
    port: int


@dataclass(frozen=True)
class Move:
    """What `move_for` decided for a page: move to `to`, or stay (`to` is None) for the reason `why`."""
    site: str
    to: str | None = None
    why: str = ""
    gate: str | None = None         # when a safety gate (scout/hints.py GATES) is why the task stays


# -- the file ---------------------------------------------------------------------------------------------------

def profiles_file() -> Path:
    """SCOUT_SITE_PROFILES_FILE, else $SCOUT_HOME/site-profiles.yaml; never inside the repository. Reading the
    browser config never creates SCOUT_HOME; `profile add` does."""
    home = scout_home(create=False)
    raw = os.environ.get("SCOUT_SITE_PROFILES_FILE", "").strip()
    return outside_repository(Path(raw), "SCOUT_SITE_PROFILES_FILE") if raw else home / "site-profiles.yaml"


def data_dir(name: str) -> Path:
    """Where a local site profile keeps its browser data: under SCOUT_HOME, never in the repository."""
    return scout_home(create=False) / "site-profiles" / name


FIX = "Fix or remove it, or use `python -m scout profile remove`."


def _checked(name, p, err) -> SiteProfile:
    """One entry of the file, every field checked; `err(msg, name)` makes the ConfigError."""
    import re
    if not isinstance(name, str) or not re.fullmatch(NAME_RE_TEXT, name):
        raise err("bad name: use lowercase letters, digits, - and _ (up to 40)", name)
    if not isinstance(p, dict):
        raise err("an entry is a mapping with sites, base and port", name)
    sites = p.get("sites")
    if not isinstance(sites, list) or not sites or not all(isinstance(x, str) for x in sites):
        raise err("sites must be a non-empty list of domains", name)
    try:
        sites = tuple(dict.fromkeys(sitematch.normalize_domain(x) for x in sites))
    except sitematch.SiteError as e:
        raise err(str(e), name) from None
    base, port = p.get("base"), p.get("port")
    if not isinstance(base, str) or not base:
        raise err("base must be the name of a profile in config/browsers.yaml", name)
    if not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535:
        raise err(f"port must be a whole number from 1024 to 65535, not {port!r}", name)
    return SiteProfile(name=name, sites=sites, base=base, port=port)


def read(path: Path | None = None) -> dict[str, SiteProfile]:
    """The site profiles in the file, each checked (name, sites, base, port); any problem is a ConfigError that
    names the file and the profile."""
    from .browser.config import ConfigError
    path = path or profiles_file()

    def err(msg: str, name=None) -> ConfigError:
        return ConfigError(f"{path}: " + (f"site profile {name}: " if name is not None else "") + f"{msg}. {FIX}")
    if not path.exists():
        return {}
    try:
        raw = yaml.safe_load(path.read_text())
    except (yaml.YAMLError, OSError, UnicodeDecodeError) as e:
        raise err(f"not a site-profiles file ({type(e).__name__})") from None
    raw = {} if raw is None else raw
    if not isinstance(raw, dict):
        raise err("not a site-profiles file (expected a mapping with 'profiles')")
    profiles = raw.get("profiles")
    profiles = {} if profiles is None else profiles
    if not isinstance(profiles, dict):
        raise err("'profiles' must be a mapping of names to site profiles")
    return {name: _checked(name, p, err) for name, p in profiles.items()}


def _write(profiles: dict[str, SiteProfile], path: Path) -> None:
    body = {"profiles": {p.name: {"sites": list(p.sites), "base": p.base, "port": p.port}
                         for p in sorted(profiles.values(), key=lambda p: p.name)}}
    text = ("# Site profiles (python -m scout profile add/list/remove). Personal: never in the repository.\n"
            + yaml.safe_dump(body, sort_keys=False))
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


# -- merged into the browser config ---------------------------------------------------------------------------

def merge(cfg, profiles: dict[str, SiteProfile] | None = None, source: Path | None = None):
    """The browser config with the site profiles added, each a copy of its base with its own name, port, sites and
    (local host) data folder. A mistake in the file is a ConfigError that names it."""
    from .browser.config import ConfigError
    source = source or profiles_file()
    profiles = read(source) if profiles is None else profiles
    if not profiles:
        return cfg
    merged = dict(cfg.profiles)
    used = {(p.host.name, p.port): p.name for p in cfg.profiles.values() if p.port}
    from .vpn import PROXY_PORTS
    for name in getattr(cfg.search, "vpn_profiles", ())[:1]:
        if name in cfg.profiles:
            for port in PROXY_PORTS:
                used.setdefault((cfg.profiles[name].host.name, port), "a VPN proxy")
    owner: dict[tuple[str, str], str] = {}           # (site, route) -> site profile: one per site and route
    for sp in profiles.values():
        def err(msg: str) -> ConfigError:
            return ConfigError(f"{source}: site profile {sp.name}: {msg}")
        if sp.name in cfg.profiles:
            raise err("config/browsers.yaml already has a profile of that name")
        base = cfg.profiles.get(sp.base)
        if base is None:
            raise err(f"unknown base profile {sp.base!r}; have {sorted(cfg.profiles)}")
        if not sp.port:
            raise err("a site profile needs its own port")
        clash = used.get((base.host.name, sp.port))
        if clash:
            raise err(f"port {sp.port} is also used by {clash} on {base.host.name}")
        used[(base.host.name, sp.port)] = sp.name
        route = profile_way(cfg, sp.base)
        for s in sp.sites:
            if (s, route) in owner:
                raise err(f"the site {s} also belongs to {owner[(s, route)]}, which goes the same way "
                          f"({_route(route) if route != 'direct' else 'not through Tor'})")
            owner[(s, route)] = sp.name
        folder = None
        if base.host.kind == "local":
            try:
                folder = str(outside_repository(data_dir(sp.name), "a site profile's data folder"))
            except HomeError as e:
                raise err(str(e)) from None
        merged[sp.name] = dataclasses.replace(
            base, name=sp.name, port=sp.port, base=sp.base, sites=sp.sites, data_dir=folder)
    return dataclasses.replace(cfg, profiles=merged)


def routes_through_tor(cfg, name: str) -> bool:
    """A profile routes through Tor when it is one of the config's Tor profiles, or a site profile based on one."""
    return profile_route(cfg, name) == "tor"


def profile_route(cfg, name: str) -> str:
    """The route a profile goes (scout/routes.py's names): "tor" for a Tor profile, "vpn" for the vpn profile (V2 N2),
    else "direct"; a site profile goes its base's."""
    p = cfg.profiles.get(name)
    base = p.base if p is not None and p.base else name
    if base in cfg.search.tor_profiles:
        return "tor"
    if base in getattr(cfg.search, "vpn_profiles", ()):
        return "vpn"
    return "direct"


def profile_way(cfg, name: str) -> str:
    """Where a profile's traffic leaves: "tor", "direct", or for the vpn "vpn:<region slug>" (V2 N2: a profile derived
    for one region, or a site profile based on one; "vpn:auto" for the automatic region's). Two profiles of different
    ways are never swapped for each other."""
    route = profile_route(cfg, name)
    if route != "vpn":
        return route
    from .vpn import slug
    p = cfg.profiles.get(name)
    return f"vpn:{slug(p.vpn_region if p is not None else None)}"


def _want(route) -> str:
    """A task's browser way: a route name or way ("vpn" alone is the automatic region's), or the old Tor bool (True
    = tor, False = direct)."""
    if isinstance(route, str):
        return "vpn:auto" if route == "vpn" else route
    return "tor" if route else "direct"


def site_of(value: str) -> str:
    """A site as a site profile keeps it: sitematch.normalize_domain (the vault's rule)."""
    try:
        return sitematch.normalize_domain(value)
    except sitematch.SiteError as e:
        raise SiteProfileError(str(e)) from None


def site_profiles(cfg) -> list:
    return [p for p in cfg.profiles.values() if p.base]


# -- the rules a task follows ---------------------------------------------------------------------------------

def _region_of(way: str) -> str:
    return way.split(":", 1)[1] if way.startswith("vpn:") else ""


def _route(route) -> str:
    way = _want(route)
    if way.startswith("vpn:"):
        return f"through the VPN ({_region_of(way)})"
    return {"tor": "through Tor"}.get(way, "directly (not through Tor)")


def _choice(route) -> str:
    """How a message names the task's route: the old words for Tor on and off."""
    way = _want(route)
    if way.startswith("vpn:"):
        return f"route is the vpn, region {_region_of(way)}"
    return {"tor": "Tor choice is on", "direct": "Tor choice is off"}.get(way, f"route is {way}")


def _kept(route) -> str:
    way = _want(route)
    if way.startswith("vpn:"):
        return f"on the vpn route in the region {_region_of(way)}"
    return {"tor": "with Tor on", "direct": "with Tor off"}.get(way, f"on the {way} route")


def _base_word(route) -> str:
    way = _want(route)
    if way.startswith("vpn:"):
        return f"vpn ({_region_of(way)})"
    return {"tor": "Tor", "direct": "non-Tor"}.get(way, way)


def move_for(cfg, url: str, *, current: str, tor) -> Move | None:
    """The one rule for moving a task's browser to a site profile. `tor` is the task's browser route (a route name;
    the old Tor bool still reads: True = tor, False = direct). The site profiles the URL belongs to
    (sitematch.owners: its host is one of their sites or a subdomain of one, most specific first) that go the task's
    route are the candidates; the first one on the host of the task's browser is where the browser moves, unless it
    is already there. The task stays (Move.to is None, Move.why says why) when the only site profiles for the page
    go another route (a task never changes its route: a gate) or run on another host than the task's browser (a
    task never changes where its browser runs: SCOUT_WHERE). None: nothing to do."""
    want = _want(tor)
    found = sitematch.owners(url, {p.name: p.sites for p in site_profiles(cfg)})
    if not found:
        return None
    same = [(name, site) for name, site in found if profile_way(cfg, name) == want]
    if not same:
        name, site = found[0]
        return Move(site=site, gate="site-profile-tor", why=(
            f"the site profile {name} for {site} goes {_route(profile_way(cfg, name))}, and this task's "
            f"{_choice(want)}: Scout stays in {current} (a task never changes its route). For a sign-in kept across "
            f"tasks {_kept(want)}, the user adds a site profile for {site} based on the {_base_word(want)} profile"))
    here = cfg.profiles.get(current)
    on_host = [(n, s) for n, s in same if here is None or cfg.profiles[n].host.name == here.host.name]
    if not on_host:
        name, site = same[0]
        return Move(site=site, why=(
            f"the site profile {name} for {site} runs on {cfg.profiles[name].host.name}, and this task's browser "
            f"runs on {here.host.name}: Scout stays in {current}. `--slot {name}` picks it for a whole task"))
    name, site = on_host[0]
    return None if name == current else Move(site=site, to=name)


def slot_problem(cfg, slot: str, tor) -> str | None:
    """`--slot`: the site profile must exist and go the task's browser way (`tor`: a way such as "vpn:de-frankfurt",
    a route name, or the old Tor bool; a bare "vpn" is a vpn task whose region is not known yet: the route alone is
    checked, and the region once it is, by the agent). None when it may be used."""
    p = cfg.profiles.get(slot)
    if p is None or not p.base:
        have = ", ".join(sorted(x.name for x in site_profiles(cfg))) or "none"
        return f"no site profile {slot!r} (site profiles: {have}; see `python -m scout profile list`)"
    if tor == "vpn":                     # N2: the task's vpn region is not known yet (before its run): the route
        if profile_route(cfg, slot) != "vpn":                      # alone here; the region is checked at the run
            return (f"the site profile {slot} goes {_route(profile_way(cfg, slot))}, and this task's browser goes "
                    "the vpn route: a task never changes its route")
        return None
    if profile_way(cfg, slot) != _want(tor):
        return (f"the site profile {slot} goes {_route(profile_way(cfg, slot))}, and this task's {_choice(tor)}: a "
                "task never changes its route")
    return None


# -- the commands -----------------------------------------------------------------------------------------------

def _port_is_free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def next_port(cfg, host) -> int:
    """The first port from PORT_START that no profile on the host uses (and, on this machine, nothing listens on)."""
    used = {p.port for p in cfg.profiles.values() if p.host.name == host.name and p.port}
    port = PORT_START
    while port in used or (host.kind == "local" and not _port_is_free(port)):
        port += 1
    return port


def add(name: str, sites: list[str], base: str | None = None, cfg=None) -> SiteProfile:
    """A new site profile; its data folder (local host) is made under SCOUT_HOME with mode 0700."""
    import re
    from .browser.config import load_browser_config
    if not re.fullmatch(NAME_RE_TEXT, name or ""):
        raise SiteProfileError(f"bad profile name {name!r}: use lowercase letters, digits, - and _ (up to 40)")
    doms = tuple(dict.fromkeys(site_of(s) for s in sites or []))
    if not doms:
        raise SiteProfileError("a site profile needs at least one site (--site example.com)")
    scout_home()                                       # made with mode 0700 if it is not there yet
    path = profiles_file()
    with _locked(path):
        cfg = cfg or load_browser_config()             # with the site profiles already there
        if name in cfg.profiles:
            raise SiteProfileError(f"there is already a profile {name!r}")
        base = base or cfg.search.profile
        b = cfg.profiles.get(base)
        if b is None:
            raise SiteProfileError(f"unknown base profile {base!r}; have {sorted(cfg.profiles)}")
        if b.base:
            raise SiteProfileError(f"{base} is itself a site profile: base a site profile on a profile of "
                                   "config/browsers.yaml")
        route = profile_way(cfg, base)                 # one site profile per site and way (route, vpn region)
        for p in site_profiles(cfg):
            taken = sorted(set(p.sites) & set(doms))
            if taken and profile_way(cfg, p.name) == route:
                raise SiteProfileError(f"{', '.join(taken)} already belongs to the site profile {p.name}, which goes "
                                       f"the same way ({_route(route)}); a second one for a site must go another way")
        sp = SiteProfile(name=name, sites=doms, base=base, port=next_port(cfg, b.host))
        profiles = read(path)
        profiles[name] = sp
        _write(profiles, path)
    if b.host.kind == "local":
        d = data_dir(name)
        for folder in (d.parent, d):                   # private: cookies and sign-ins
            folder.mkdir(exist_ok=True, mode=0o700)
            os.chmod(folder, 0o700)
    return sp


def where_data_is(cfg, sp: SiteProfile) -> str:
    base = cfg.profiles.get(sp.base)
    if base is None or base.host.kind == "local":
        return str(data_dir(sp.name))
    return f"~/profiles/{sp.name} on the host {base.host.name} (its helper's folder)"


def remove(name: str) -> tuple[SiteProfile, str]:
    """Remove the entry; no browser data is deleted. Returns the profile and where its data is."""
    from .browser.config import load_browser_config
    path = profiles_file()
    with _locked(path):
        profiles = read(path)
        sp = profiles.pop(name, None)
        if sp is None:
            raise SiteProfileError(f"no site profile {name!r}")
        try:
            where = where_data_is(load_browser_config(), sp)
        except Exception:  # noqa: BLE001 - the entry goes anyway; say where local data would be
            where = str(data_dir(name))
        _write(profiles, path)
    return sp, where
