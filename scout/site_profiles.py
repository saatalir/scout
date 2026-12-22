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

A site profile based on a Tor profile routes through Tor. A task never uses a site profile whose route differs from
its Tor choice: it does not move there (the tool result says why), and a `--slot` that contradicts it is refused at
start. `move_for` is the one rule for when a task's browser moves to a site profile.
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

from .config import outside_repository, scout_home

NAME_RE_TEXT = r"^[a-z0-9][a-z0-9_-]{0,39}$"     # the VM helper's rule for profile names (deploy/browser-vm)
PORT_START = 9400                                # site profiles take the first free port from here, per host


class SiteProfileError(ValueError):
    pass


@dataclass(frozen=True)
class SiteProfile:
    name: str
    sites: tuple[str, ...]          # registrable domains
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


def read(path: Path | None = None) -> dict[str, SiteProfile]:
    path = path or profiles_file()
    if not path.exists():
        return {}
    try:
        raw = yaml.safe_load(path.read_text()) or {}
        out = {}
        for name, p in (raw.get("profiles") or {}).items():
            out[str(name)] = SiteProfile(name=str(name), sites=tuple(str(s) for s in p["sites"]),
                                         base=str(p["base"]), port=int(p["port"]))
        return out
    except (yaml.YAMLError, KeyError, TypeError, ValueError, AttributeError) as e:
        raise SiteProfileError(f"{path}: not a site-profiles file ({type(e).__name__}: {e}). Fix or remove it, "
                               "or use `python -m scout profile remove`.") from None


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
    owner: dict[str, str] = {}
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
        for s in sp.sites:
            if s in owner:
                raise err(f"the site {s} also belongs to {owner[s]}")
            owner[s] = sp.name
        merged[sp.name] = dataclasses.replace(
            base, name=sp.name, port=sp.port, base=sp.base, sites=sp.sites,
            data_dir=str(data_dir(sp.name)) if base.host.kind == "local" else None)
    return dataclasses.replace(cfg, profiles=merged)


def routes_through_tor(cfg, name: str) -> bool:
    """A profile routes through Tor when it is one of the config's Tor profiles, or a site profile based on one."""
    p = cfg.profiles.get(name)
    return ((p.base if p is not None and p.base else name) in cfg.search.tor_profiles)


def site_of(value: str) -> str:
    from .vault import VaultError, normalize_domain
    try:
        return normalize_domain(value)
    except VaultError as e:
        raise SiteProfileError(str(e)) from None


def site_profiles(cfg) -> list:
    return [p for p in cfg.profiles.values() if p.base]


# -- the rules a task follows ---------------------------------------------------------------------------------

def _route(tor: bool) -> str:
    return "through Tor" if tor else "directly (not through Tor)"


def move_for(cfg, url: str, *, current: str, tor: bool) -> Move | None:
    """The one rule for moving a task's browser to a site profile: the URL's registrable domain belongs to a site
    profile that is not the current one. The task stays (Move.to is None, Move.why says why) when that site
    profile's route differs from the task's Tor choice (a task never changes its route: a gate) or when it runs on
    another host than the task's browser (a task never changes where its browser runs: SCOUT_WHERE). None: nothing
    to do."""
    try:
        site = site_of(url)
    except SiteProfileError:
        return None
    target = next((p for p in site_profiles(cfg) if site in p.sites), None)
    if target is None or target.name == current:
        return None
    if routes_through_tor(cfg, target.name) != bool(tor):
        return Move(site=site, gate="site-profile-tor", why=(
            f"the site profile {target.name} for {site} goes {_route(not tor)}, and this task's Tor choice is "
            f"{'on' if tor else 'off'}: Scout stays in {current} (a task never changes its route). For a sign-in "
            f"kept across tasks with Tor {'on' if tor else 'off'}, the user adds a site profile based on the "
            f"{'Tor' if tor else 'non-Tor'} profile"))
    here = cfg.profiles.get(current)
    if here is not None and here.host.name != target.host.name:
        return Move(site=site, why=(
            f"the site profile {target.name} for {site} runs on {target.host.name}, and this task's browser runs on "
            f"{here.host.name}: Scout stays in {current}. `--slot {target.name}` picks it for a whole task"))
    return Move(site=site, to=target.name)


def slot_problem(cfg, slot: str, tor: bool) -> str | None:
    """`--slot`: the site profile must exist and route as the task's Tor choice says. None when it may be used."""
    p = cfg.profiles.get(slot)
    if p is None or not p.base:
        have = ", ".join(sorted(x.name for x in site_profiles(cfg))) or "none"
        return f"no site profile {slot!r} (site profiles: {have}; see `python -m scout profile list`)"
    if routes_through_tor(cfg, slot) != bool(tor):
        return (f"the site profile {slot} goes {_route(not tor)}, and this task's Tor choice is "
                f"{'on' if tor else 'off'}: a task never changes its route")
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
    if not re.match(NAME_RE_TEXT, name or ""):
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
        for p in site_profiles(cfg):
            taken = sorted(set(p.sites) & set(doms))
            if taken:
                raise SiteProfileError(f"{', '.join(taken)} already belongs to the site profile {p.name}")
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
