"""V2 N2: the vpn route (PIA through gluetun on the browser VM, one container per region), offline.

A fake VM: ssh runs locally (tests/fake_ssh.py: commands through `sh`, `-L` tunnels as TCP forwarders), podman is
tests/fake_podman.py (the VPN containers' secrets, pull, run with labels, ps, inspect, health check, logs, rm), the
VM's own location comes from a fake `python3` that answers the one learning request ($FAKE_VM_LOCATION), and each
region's proxy port is a fake HTTP proxy on 127.0.0.1 that answers every request itself, saying its region and the
host it was asked for (nothing leaves this machine). The fake podman secrets hold a known fake value: it must
appear in no record, log, error or command line; neither may the fake exit address gluetun's log names.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import httpx
import pytest
import yaml

import scout.agent
import scout.net as net
from scout import doctor, liveness, routes, site_profiles, vpn
from scout.browser.config import load_browser_config
from scout.task import TaskRecord

from test_phase1 import FakeLLM, call, mock_client

ROOT = Path(__file__).resolve().parent.parent
SECRET_USER = "p1234567-fake-user"
SECRET_PASSWORD = "Pia-Fake-Secret-31337"            # the fake secret: never anywhere Scout writes or shows
FAKE_EXIT = "203.0.113.77"                           # the address the fake gluetun log names: never shown
FAST = dict(policy=net.RetryPolicy(attempts=1, base=0, sleep=lambda s: None))
DE = '{"country": "DE", "loc": "50.11,8.68"}'
REAL_PORT_FOR = vpn.port_for


class FakeProxy:
    """An HTTP proxy on 127.0.0.1 that answers itself: a plain http request with a small page naming its region and
    the host it was asked for; a CONNECT with 403 (refused, as for the start check's probe). `refuse`: hosts answered
    403; `down`: every connection closed at once (the tunnel is down: gluetun fails closed)."""

    def __init__(self, label: str = "auto"):
        self.label = label
        self.s = socket.socket()
        self.s.bind(("127.0.0.1", 0))
        self.s.listen(32)
        self.port = self.s.getsockname()[1]
        self.seen: list[tuple[str, str]] = []
        self.refuse: set[str] = set()
        self.down = False
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(c,), daemon=True).start()

    def _handle(self, c):
        with c:
            if self.down:
                return
            c.settimeout(5)
            data = b""
            try:
                while b"\r\n\r\n" not in data:
                    chunk = c.recv(4096)
                    if not chunk:
                        return
                    data += chunk
            except OSError:
                return
            method, target, _ = data.split(b"\r\n", 1)[0].decode().split(" ", 2)
            if method == "CONNECT":
                self.seen.append(("CONNECT", target))
                c.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return
            host = urlparse(target).hostname or "?"
            self.seen.append((method, host))
            status = 403 if host in self.refuse else 200
            body = (f"<html><head><title>Through the VPN</title></head><body><p>{host} through the vpn "
                    f"[{self.label}]</p></body></html>")
            if status == 403:
                body = "VPN exits are blocked"
            c.sendall((f"HTTP/1.1 {status} X\r\nContent-Type: text/html\r\nContent-Length: {len(body)}\r\n"
                       f"Connection: close\r\n\r\n{body}").encode())

    def close(self):
        self.s.close()


@pytest.fixture
def vm(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "ssh").symlink_to(ROOT / "tests" / "fake_ssh.py")
    podman = bindir / "podman"
    podman.write_text(f"#!/bin/sh\nexec {sys.executable} {ROOT / 'tests' / 'fake_podman.py'} \"$@\"\n")
    podman.chmod(0o755)
    py = bindir / "python3"            # the VM's python3: the learning request answered here, anything else is real
    py.write_text("#!/bin/sh\nif [ \"$1\" = -c ] && printf %s \"$2\" | grep -q ipinfo; then\n"
                  "  [ -n \"$FAKE_VM_LOCATION\" ] || exit 1\n  printf '%s\\n' \"$FAKE_VM_LOCATION\"\n"
                  "  echo learnt >> \"$FAKE_PODMAN_DIR/learnt.log\"; exit 0\nfi\n"
                  f"exec {sys.executable} \"$@\"\n")
    py.chmod(0o755)
    state = tmp_path / "podman"
    (state / "secrets").mkdir(parents=True)
    (state / "secrets" / "openvpn_user").write_text(SECRET_USER)
    (state / "secrets" / "openvpn_password").write_text(SECRET_PASSWORD)
    argv_log = tmp_path / "ssh-argv.log"
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setenv("FAKE_PODMAN_DIR", str(state))
    monkeypatch.setenv("FAKE_SSH_ARGV", str(argv_log))
    monkeypatch.setenv("FAKE_SSH_HOME", str(tmp_path / "vm-home"))     # the VM's home (its VPN lock): never ours
    monkeypatch.setenv("FAKE_VPN_SAYS", "ok")
    monkeypatch.setenv("FAKE_VM_LOCATION", DE)
    monkeypatch.delenv("SCOUT_VPN_REGION", raising=False)
    proxies: dict[str, FakeProxy] = {}

    def proxy_for(region):
        key = vpn.slug(region)
        if key not in proxies:
            proxies[key] = FakeProxy(key)
        return proxies[key]
    monkeypatch.setattr(vpn, "port_for", lambda region: proxy_for(region).port)
    monkeypatch.setattr(vpn, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(vpn, "UP_SECONDS", 3.0)
    monkeypatch.setattr(vpn, "_said", vpn._Once())
    cfg = tmp_path / "browsers.yaml"
    cfg.write_text(yaml.safe_dump({
        "hosts": {"browser-vm": {"kind": "ssh", "address": "vm", "user": "scout", "helper": "scout-browser"},
                  "local": {"kind": "local"}},
        "profiles": {"research": {"host": "browser-vm", "port": 9301},
                     "research-tor": {"host": "browser-vm", "port": 9302, "proxy": "socks5://127.0.0.1:9050"},
                     "research-vpn": {"host": "browser-vm", "port": 9303,
                                      "proxy": f"http://127.0.0.1:{proxy_for(None).port}"},
                     "local-research": {"host": "local", "port": 9311}},
        "search": {"profile": "research", "tor_profile": "research-tor", "vpn_profile": "research-vpn",
                   "local_profile": "local-research", "tor": "ask", "where": "vm"}}))
    monkeypatch.setenv("SCOUT_BROWSERS_FILE", str(cfg))
    monkeypatch.setenv("SCOUT_WHERE", "vm")
    monkeypatch.setitem(routes.ROUTES, "vpn", routes.real_vpn_route)      # the real route, on the fake VM
    v = SimpleNamespace(tmp=tmp_path, state=state, argv_log=argv_log, mp=monkeypatch, proxies=proxies,
                        proxy=proxy_for)
    v.host = vpn.vpn_host()
    v.calls = lambda: [json.loads(line) for line in (state / "calls.log").read_text().splitlines()] \
        if (state / "calls.log").exists() else []
    v.ran = lambda verb: [c for c in v.calls() if c[0] == verb]
    v.container = lambda region=None: json.loads(
        (state / "containers" / vpn.container_name(region) / "run.json").read_text())
    v.running = lambda: sorted(p.name for p in (state / "containers").iterdir()) \
        if (state / "containers").exists() else []
    v.pulled = lambda: (state / "pulled.txt").read_text().split() if (state / "pulled.txt").exists() else []
    v.says = lambda mode: monkeypatch.setenv("FAKE_VPN_SAYS", mode)
    v.learnt = lambda: len((state / "learnt.log").read_text().split()) if (state / "learnt.log").exists() else 0
    yield v
    for p in proxies.values():
        p.close()


def no_secret_in(*texts: str) -> None:
    for t in texts:
        assert SECRET_PASSWORD not in t and SECRET_USER not in t and FAKE_EXIT not in t


def everything_written(v, rec: TaskRecord | None = None) -> str:
    """The command lines ssh was given, every file of the task folder and of SCOUT_HOME, and the fake podman's own
    call log."""
    parts = [v.argv_log.read_text() if v.argv_log.exists() else "",
             (v.state / "calls.log").read_text() if (v.state / "calls.log").exists() else ""]
    home = Path(os.environ["SCOUT_HOME"])
    for folder in ([rec.dir] if rec is not None else []) + ([home] if home.exists() else []):
        parts += [p.read_text(errors="replace") for p in folder.rglob("*") if p.is_file()]
    return "\n".join(parts)


def record(listed, **state) -> TaskRecord:
    rec = TaskRecord.create("Find papers on hydrogen.", routes=listed)
    rec.state.update(state)
    return rec


# -- the tables and the settings --------------------------------------------------------------------------------------

def test_the_route_table_holds_the_vpn_route():
    r = routes.real_vpn_route
    assert r.built and r.browser and r.profile_key == "vpn_profile" and r.open is routes._open_vpn
    assert r.check is routes._check_vpn and r.attempts >= 2 and r.timeout.connect and r.max_elapsed
    assert issubclass(routes.VpnUnavailable, routes.RouteUnavailable)
    assert not issubclass(routes.VpnUnavailable, net.TorUnavailable)


@pytest.mark.parametrize("failure", vpn.FAILURES, ids=lambda f: f.name)
def test_every_failure_recognises_its_example_and_is_not_hidden(failure):
    found = vpn.explain(failure.example)
    assert found is not None and found.name == failure.name
    assert failure.cause and failure.fix
    host = SimpleNamespace(target="scout@vm", ssh_opts=[])
    assert "{" not in vpn._fix(failure, host)


def test_the_region_table_and_the_region_rules_are_well_formed():
    import re
    names = [r.name for r in vpn.REGIONS]
    assert len(names) == len(set(n.lower() for n in names))
    assert len({vpn.slug(n) for n in names}) == len(names)                  # one container and profile name each
    for r in vpn.REGIONS:
        assert re.fullmatch(r"[A-Z]{2}", r.country) and r.country_name and -90 <= r.lat <= 90 and -180 <= r.lon <= 180
        assert vpn.REGION_RE.fullmatch(r.name)
        name = f"research-vpn-{vpn.slug(r.name)}"
        assert len(name) <= 40 and re.fullmatch(site_profiles.NAME_RE_TEXT, name)   # the VM helper's rule
    assert [r.name for r in vpn.REGION_RULES] == ["setting", "record", "slot", "asked", "near", "any"]
    assert all(r.meaning and callable(r.choose) for r in vpn.REGION_RULES)
    assert vpn.MAX_VPN_CONTAINERS >= 2 and vpn.MAX_REGION_CHANGES >= 1


def test_each_container_publishes_only_its_proxy_on_the_vm_loopback_and_pins_the_image():
    assert vpn.IMAGE.startswith("docker.io/qmcgaw/gluetun@sha256:") and len(vpn.IMAGE.split("@sha256:")[1]) == 64
    for region in (None, "DE Frankfurt", "UK London"):
        args = vpn.run_args(region)
        assert args[-1] == vpn.IMAGE and args[args.index("--name") + 1] == vpn.container_name(region)
        published = [args[i + 1] for i, a in enumerate(args) if a == "-p"]
        assert published == [f"127.0.0.1:{vpn.port_for(region)}:{vpn.CONTAINER_PORT}"]
        assert args[args.index("--cap-add") + 1] == "NET_ADMIN" and args.count("--cap-add") == 1   # no NET_RAW
        assert "--device" in args and "/dev/net/tun" in args
        assert [args[i + 1] for i, a in enumerate(args) if a == "--secret"] == list(vpn.SECRETS)
        env = [args[i + 1] for i, a in enumerate(args) if a == "-e"]
        assert "VPN_SERVICE_PROVIDER=private internet access" in env and "HTTPPROXY=on" in env
        assert not any(e.startswith(("OPENVPN_USER=", "OPENVPN_PASSWORD=")) for e in env)   # only by podman secret
        assert sum(e.startswith("SERVER_REGIONS=") for e in env) == (1 if region else 0)
        assert (f"SERVER_REGIONS={region}" in env) == bool(region)
    assert len({vpn.config_label(r) for r in ("DE Frankfurt", "UK London", None)}) == 3
    assert vpn.container_name(None) == "scout-vpn-auto"
    assert vpn.container_name("DE Frankfurt") == "scout-vpn-de-frankfurt"


def test_the_port_ranges_collide_with_nothing(monkeypatch):
    monkeypatch.setenv("SCOUT_WHERE", "vm")
    cfg = load_browser_config(ROOT / "config" / "browsers.yaml")
    proxy = {REAL_PORT_FOR(None)} | {REAL_PORT_FOR(r) for r in vpn.REGION_ORDER}
    browser = {vpn.browser_port_for(r) for r in vpn.REGION_ORDER}
    assert len(proxy) == len(vpn.REGION_ORDER) + 1 and proxy <= set(vpn.PROXY_PORTS)
    assert len(browser) == len(vpn.REGION_ORDER) and browser <= set(vpn.BROWSER_PORTS)
    assert len(set(vpn.PROXY_PORTS)) == len(vpn.PROXY_PORTS) and len(set(vpn.BROWSER_PORTS)) == len(vpn.BROWSER_PORTS)
    assert not set(vpn.PROXY_PORTS) & set(vpn.BROWSER_PORTS)
    fixed = {p.port for p in cfg.profiles.values() if not p.vpn_region} | {9050}
    for r in (vpn.PROXY_PORTS, vpn.BROWSER_PORTS):
        assert not set(r) & fixed
        assert max(r) < site_profiles.PORT_START and not set(r) & set(range(6100, 6200))   # live views
    assert vpn.CONTAINER_PORT not in (8000, 9999, 53)                  # gluetun's own servers stay unpublished


# The ports every region had before REGION_ORDER (9111 + its place in REGIONS): they never move.
BEFORE = ["DE Frankfurt", "DE Berlin", "UK London", "UK Manchester", "France", "Netherlands", "Belgium", "Luxembourg",
          "Switzerland", "Austria", "IT Milano", "ES Madrid", "Portugal", "Ireland", "Denmark", "Norway",
          "SE Stockholm", "FI Helsinki", "Poland", "Czech Republic", "Hungary", "Romania", "Bulgaria", "Greece",
          "Estonia", "Latvia", "Lithuania", "Iceland", "US East", "US New York", "US Chicago", "US Texas",
          "US Florida", "US West", "US Seattle", "CA Toronto", "CA Montreal", "CA Vancouver", "Mexico", "Brazil",
          "JP Tokyo", "Singapore", "Hong Kong", "India", "AU Sydney", "AU Melbourne", "New Zealand", "South Africa",
          "Israel", "Turkey"]


def test_every_supported_region_has_its_own_stable_ports(monkeypatch):
    """Finding 9: Albania and Algeria (both in the pinned image) shared the override's ports 9199 and 9299."""
    real = {line.strip() for line in FIXTURE.read_text().splitlines() if line.strip()}
    assert set(vpn.REGION_ORDER) == real and len(vpn.REGION_ORDER) == len(real)          # every name, once
    assert list(vpn.REGION_ORDER[:len(BEFORE)]) == BEFORE                                # never reordered
    assert {r.name for r in vpn.REGIONS} <= set(vpn.REGION_ORDER)
    assert len({vpn.slug(r) for r in vpn.REGION_ORDER}) == len(vpn.REGION_ORDER)       # one container name each
    assert len(vpn.PROXY_PORTS) - 1 >= len(vpn.REGION_ORDER) and len(vpn.BROWSER_PORTS) >= len(vpn.REGION_ORDER)
    for i, name in enumerate(BEFORE):                                                    # the old ports kept
        assert (REAL_PORT_FOR(name), vpn.browser_port_for(name)) == (9111 + i, 9211 + i)
    assert REAL_PORT_FOR("Albania") != REAL_PORT_FOR("Algeria")
    assert vpn.browser_port_for("Albania") != vpn.browser_port_for("Algeria")
    assert (REAL_PORT_FOR("Albania"), REAL_PORT_FOR("ZA Streaming Optimized")) == (9167, 7236)   # pinned
    assert REAL_PORT_FOR("albania") == REAL_PORT_FOR("Albania")                         # case ignored
    with pytest.raises(vpn.VpnError, match="Atlantis"):
        REAL_PORT_FOR("Atlantis")
    monkeypatch.setenv("SCOUT_VPN_REGION", "algeria")
    assert vpn.setting() == "Algeria"
    monkeypatch.setenv("SCOUT_VPN_REGION", "Atlantis")
    with pytest.raises(vpn.VpnError, match="no PIA region the pinned gluetun image knows"):
        vpn.setting()


def test_a_saved_region_s_profile_resolves_whatever_the_override_says(monkeypatch):
    monkeypatch.setenv("SCOUT_WHERE", "vm")
    monkeypatch.setenv("SCOUT_VPN_REGION", "Algeria")
    cfg = load_browser_config(ROOT / "config" / "browsers.yaml")
    al, ag = cfg.profile("research-vpn-albania"), cfg.profile("research-vpn-algeria")
    assert al.vpn_region == "Albania" and ag.vpn_region == "Algeria"
    assert al.port != ag.port and al.proxy != ag.proxy
    assert vpn.profile_for(cfg, "Albania") == "research-vpn-albania"
    sp = site_profiles.SiteProfile(name="shop-al", sites=("shop.example",), base="research-vpn-albania", port=9400)
    assert site_profiles.merge(cfg, {"shop-al": sp}, source=Path("sp.yaml")).profile("shop-al").vpn_region == "Albania"
    from scout.browser.config import ConfigError
    with pytest.raises(ConfigError, match="VPN proxy"):
        site_profiles.merge(cfg, {"shop-al": replace(sp, port=REAL_PORT_FOR("Albania"))}, source=Path("sp.yaml"))


def test_the_research_vpn_profile_and_its_derived_region_profiles(monkeypatch):
    monkeypatch.setenv("SCOUT_WHERE", "vm")
    monkeypatch.delenv("SCOUT_VPN_REGION", raising=False)
    cfg = load_browser_config(ROOT / "config" / "browsers.yaml")
    p, tor = cfg.profile("research-vpn"), cfg.profile("research-tor")
    assert cfg.search.vpn_profile == "research-vpn" and cfg.search.vpn_profiles[0] == "research-vpn"
    assert p.host.kind == "ssh" and p.host.name == tor.host.name and p.vpn_region is None
    assert p.proxy == f"http://127.0.0.1:{vpn.PROXY_PORTS[0]}" and p.timezone == "UTC"
    assert set(p.flags) == set(tor.flags) | {"--proxy-bypass-list=<-loopback>"}
    assert any("host-resolver-rules" in f for f in p.flags) and "--disable-quic" in p.flags
    d = cfg.profile("research-vpn-de-frankfurt")
    assert d.vpn_region == "DE Frankfurt" and d.proxy == f"http://127.0.0.1:{vpn.port_for('DE Frankfurt')}"
    assert d.flags == p.flags and d.host == p.host and d.port == vpn.browser_port_for("DE Frankfurt")
    assert len(cfg.search.vpn_profiles) == len(vpn.REGION_ORDER) + 1
    ports = [q.port for q in cfg.profiles.values() if q.host.name == p.host.name]
    assert len(ports) == len(set(ports))                                   # no two profiles of the VM share a port
    assert site_profiles.profile_route(cfg, "research-vpn-de-frankfurt") == "vpn"
    assert site_profiles.profile_way(cfg, "research-vpn-de-frankfurt") == "vpn:de-frankfurt"
    assert site_profiles.profile_way(cfg, "research-vpn") == "vpn:auto"
    assert site_profiles.profile_way(cfg, "research-tor") == "tor"
    assert site_profiles.profile_way(cfg, "research") == "direct"
    assert vpn.profile_for(cfg, "UK London") == "research-vpn-uk-london" and vpn.profile_for(cfg, None) == "research-vpn"
    assert site_profiles.site_profiles(cfg) == []                          # derived profiles are not site profiles
    from scout.browser.hosts import helper_start_args
    args = helper_start_args(d)
    assert args[args.index("--proxy") + 1] == d.proxy                     # the VM's browser uses the proxy directly
    monkeypatch.setenv("SCOUT_VPN_REGION", "Albania")                     # an override REGIONS does not hold
    cfg = load_browser_config(ROOT / "config" / "browsers.yaml")
    assert cfg.profile("research-vpn-albania").proxy.endswith(f":{REAL_PORT_FOR('Albania')}")


def test_a_profile_named_like_a_derived_one_or_on_a_vpn_port_is_refused(tmp_path, monkeypatch):
    """Finding 1: an unproxied `research-vpn-de-frankfurt` in the config was silently kept and then started for a
    VPN-only task, without --proxy."""
    monkeypatch.setenv("SCOUT_WHERE", "vm")
    raw = yaml.safe_load((ROOT / "config" / "browsers.yaml").read_text())
    vm_host = raw["profiles"]["research-vpn"]["host"]
    for extra, says in (({"research-vpn-de-frankfurt": {"host": vm_host, "port": 9350}}, "rename the profile"),
                        ({"mine": {"host": vm_host, "port": 9211}}, "port 9211"),
                        ({"mine": {"host": vm_host, "port": 7200}}, "port 7200")):
        cfg = dict(raw, profiles={**raw["profiles"], **extra})
        f = tmp_path / "b.yaml"
        f.write_text(yaml.safe_dump(cfg))
        from scout.browser.config import ConfigError
        with pytest.raises(ConfigError, match=says) as e:
            load_browser_config(f)
        assert str(f) in str(e.value) and "fix:" in str(e.value)


def test_a_vpn_browser_starts_only_with_the_task_region_s_proxy(vm, monkeypatch):
    cfg = load_browser_config()
    assert vpn.profile_problem(cfg, "research-vpn-de-frankfurt", "DE Frankfurt") is None
    assert vpn.profile_problem(cfg, "research-vpn", None) is None
    assert "does not go the vpn route" in vpn.profile_problem(cfg, "research", "DE Frankfurt")
    assert "exits in UK London" in vpn.profile_problem(cfg, "research-vpn-uk-london", "DE Frankfurt")
    bad = replace(cfg, profiles={**cfg.profiles, "research-vpn-de-frankfurt": replace(
        cfg.profiles["research-vpn-de-frankfurt"], proxy=None)})
    assert "proxy none" in vpn.profile_problem(bad, "research-vpn-de-frankfurt", "DE Frankfurt")
    with pytest.raises(vpn.VpnError, match="not started"):
        vpn.profile_for(bad, "DE Frankfurt")
    rec = record(["vpn"], browser_route="vpn")
    rec.vpn_region = "DE Frankfurt"
    s = scout.agent.Scout(rec, llm=FakeLLM([]), client_factory=mock_client)
    ensured = []
    monkeypatch.setattr(vpn, "ensure_cached", lambda *a, **k: ensured.append(a))
    for wrong in ("research", "research-vpn-uk-london", "research-vpn"):
        with pytest.raises(ValueError, match="browser is not started"):
            s._vpn_ready(wrong)
    assert ensured == []                                                # nothing started for a wrong profile
    monkeypatch.setattr(scout.agent, "BrowserRunner", lambda *a, **k: pytest.fail("a browser was started"))
    monkeypatch.setattr(scout.agent.Scout, "_route_profile", lambda self, cfg: "research")
    with pytest.raises(ValueError, match="browser is not started"):
        s.browser
    s._vpn_ready("research-vpn-de-frankfurt")
    assert len(ensured) == 1


def test_in_local_mode_the_browser_takes_the_next_listed_route_and_the_vpn_keeps_its_host(monkeypatch):
    monkeypatch.setenv("SCOUT_WHERE", "local")
    cfg = load_browser_config(ROOT / "config" / "browsers.yaml")
    assert cfg.search.vpn_profile is None and cfg.search.vpn_profiles[0] == "research-vpn"
    assert vpn.vpn_host(cfg).kind == "ssh"
    monkeypatch.setenv("SCOUT_BROWSERS_FILE", str(ROOT / "config" / "browsers.yaml"))
    rec = TaskRecord.create("q", routes=["vpn", "direct"])
    routes.choose(rec, {"vpn": None, "direct": None})
    assert rec.state["browser_route"] == "direct"


def test_the_region_setting_is_checked(monkeypatch):
    monkeypatch.setenv("SCOUT_VPN_REGION", "DE Frankfurt")
    assert vpn.setting() == "DE Frankfurt"
    for bad in ("x;rm -rf /", "$(id)", "a" * 60, "1abc", "DE,US"):
        monkeypatch.setenv("SCOUT_VPN_REGION", bad)
        with pytest.raises(vpn.VpnError, match="SCOUT_VPN_REGION") as e:
            vpn.setting()
        assert "fix:" in str(e.value)


# -- choosing the region ---------------------------------------------------------------------------------------------

def test_each_region_rule(vm, monkeypatch):
    rec = record(["vpn"])
    c = vpn.choose(rec, vm.host)                                          # near: the VM is in Germany, near Frankfurt
    assert (c.region, c.rule) == ("DE Frankfurt", "near") and "proximity" in c.why
    assert vpn.fix(rec, c) and rec.vpn_region == "DE Frankfurt" and rec.state["vpn_region"]["rule"] == "near"
    assert vpn.choose(rec, vm.host).rule == "record"                      # kept from now on
    monkeypatch.setenv("SCOUT_VPN_REGION", "UK London")                   # the person's override wins
    c = vpn.choose(rec, vm.host)
    assert (c.region, c.rule) == ("UK London", "setting")
    monkeypatch.delenv("SCOUT_VPN_REGION")
    fresh = record(["vpn"], vpn_region_asked={"region": "Japan", "reason": "a Japanese catalogue"})
    c = vpn.choose(fresh, vm.host)
    assert (c.region, c.rule) == ("JP Tokyo", "asked") and "Japanese catalogue" in c.why
    vpn.fix(fresh, c)
    assert fresh.vpn_region == "JP Tokyo" and "vpn_region_asked" not in fresh.state


def test_the_record_and_the_trace_never_hold_the_vm_s_own_country(vm, monkeypatch):
    """Finding 10: with the VM in UA, task.json and the trace said `nearest to the VM (UA)`."""
    import re
    monkeypatch.setenv("FAKE_VM_LOCATION", '{"country": "UA", "loc": "50.45,30.52"}')
    monkeypatch.setattr(routes, "start_check", routes.real_start_check)
    notes: list[str] = []
    rec = scout.agent.Scout(record(["vpn"]), llm=FakeLLM([[call("finish", report="done")]]),
                            client_factory=lambda r: mock_client(), notify=notes.append, verify=False).run()
    assert rec.vpn_region and "proximity" in rec.state["vpn_region"]["why"]
    written = "\n".join(p.read_text(errors="replace") for p in rec.dir.rglob("*") if p.is_file())
    assert not re.search(r"\bUA\b", written + "\n".join(notes))
    assert '"UA"' in vpn.path().read_text()                              # kept in SCOUT_HOME only


def test_a_region_slot_gives_the_task_its_region(vm):
    cfg = load_browser_config()
    de = site_profiles.SiteProfile(name="bank-de", sites=("bank.example",), base="research-vpn-de-frankfurt",
                                   port=9401)
    rec = record(["vpn"])
    rec.slot = "bank-de"
    vm.mp.setattr("scout.browser.config.load_browser_config", lambda *a: site_profiles.merge(
        cfg, {"bank-de": de}, source=vm.tmp / "sp.yaml"))
    c = vpn.choose(rec, vm.host)
    assert (c.region, c.rule) == ("DE Frankfurt", "slot")


def test_near_takes_the_nearest_region_when_the_vm_s_country_has_none():
    assert vpn.nearest({"country": "LI", "loc": [47, 9.5]}).name == "Switzerland"
    assert vpn.nearest({"country": "DE", "loc": [53, 13]}).name == "DE Berlin"     # the nearest of the country's own
    assert vpn.nearest({"country": "US", "loc": None}).name == "US East"           # no position: the first one
    assert vpn.nearest({"country": "LI", "loc": None}) is None                     # nothing to go by


def test_the_vm_s_location_is_learnt_once_kept_in_scout_home_and_holds_no_address(vm):
    assert vpn.vm_location(vm.host, learn=False) is None                   # the doctor never asks
    got = vpn.vm_location(vm.host)
    assert got["country"] == "DE" and got["loc"] == [50, 9] and vm.learnt() == 1
    assert vpn.vm_location(vm.host) == got and vm.learnt() == 1            # cached: asked once
    kept = vpn.path().read_text()
    assert "DE" in kept and "50.11" not in kept and vm.host.target not in kept
    assert oct(vpn.path().stat().st_mode & 0o777) == "0o600"
    assert str(vpn.path()).startswith(os.environ["SCOUT_HOME"])


def test_any_when_nothing_is_known_then_fixed_from_the_country_gluetun_reports(vm, monkeypatch):
    monkeypatch.delenv("FAKE_VM_LOCATION")
    monkeypatch.setenv("FAKE_VPN_COUNTRY", "Germany")
    rec = record(["vpn"])
    c = vpn.choose(rec, vm.host)
    assert (c.region, c.rule) == (None, "any")
    notes = []
    assert vpn.ready(rec, vm.host, notes.append) == "DE Frankfurt"     # the automatic one told where; then its own
    assert vm.running() == ["scout-vpn-auto", "scout-vpn-de-frankfurt"]
    assert rec.vpn_region == "DE Frankfurt" and rec.state["vpn_region"]["rule"] == "any"
    assert any("connected in Germany" in n for n in notes)
    no_secret_in(*notes)


def test_the_vpn_is_never_ready_on_the_automatic_container_and_checks_the_proxy_it_uses(vm, monkeypatch):
    """Finding 7: a healthy automatic container with no public-address line yet served requests with no region; with
    a Germany line the start check passed on the automatic proxy, and opening Frankfurt then failed."""
    monkeypatch.delenv("FAKE_VM_LOCATION")
    monkeypatch.setattr(vpn, "UP_SECONDS", 0.3)
    vm.says("noip")
    rec = record(["vpn"])
    with pytest.raises(vpn.VpnError, match="did not say .* in which country"):
        vpn.ready(rec, vm.host, lambda t: None)
    assert rec.vpn_region is None
    with pytest.raises(routes.RouteUnavailable):
        with net.http_client(net.TaskRoutes(["vpn"], routes.Verdicts(), rec), **FAST) as c:
            c.get("http://a.example/")
    assert vm.proxy(None).seen == [] and rec.vpn_region is None          # nothing served without a region
    t = vpn.RegionTransport(None, record(["vpn"]), vm.host, lambda t: None)
    with pytest.raises(httpx.ConnectError, match="no vpn region"):
        t.handle_request(httpx.Request("GET", "http://a.example/"))
    vm.says("ok")
    monkeypatch.setenv("FAKE_VPN_COUNTRY", "Germany")
    fresh = TaskRecord.create("q", routes=["vpn"])
    assert routes.real_start_check(fresh) == {"vpn": None} and fresh.vpn_region == "DE Frankfurt"
    assert vm.proxy("DE Frankfurt").seen == [("CONNECT", vpn.PROBE_TARGET)]   # the proxy the task will use
    assert vm.proxy(None).seen == []


def test_the_record_keeps_its_region_across_a_resume(vm, monkeypatch):
    monkeypatch.setattr(routes, "start_check", routes.real_start_check)
    rec = scout.agent.Scout(record(["vpn"]), llm=FakeLLM([[call("finish", report="done")]]),
                            client_factory=lambda r: mock_client(), verify=False).run()
    assert rec.status == "done" and rec.vpn_region == "DE Frankfurt"
    again = TaskRecord.load(rec.id)
    assert again.vpn_region == "DE Frankfurt" and again.state["vpn_region"]["rule"] == "near"
    vpn.forget()
    vpn.path().unlink()                                                  # the VM moved: it would be near elsewhere
    monkeypatch.setenv("FAKE_VM_LOCATION", '{"country": "US", "loc": "40.7,-74"}')
    notes = []
    again.status = "running"
    out = scout.agent.Scout(again, llm=FakeLLM([[call("finish", report="done")]]),
                            client_factory=lambda r: mock_client(), notify=notes.append, verify=False).run()
    assert out.vpn_region == "DE Frankfurt" and vm.learnt() == 1          # the record's, never asked again
    assert any("exits in the region DE Frankfurt" in n for n in notes)


def test_an_old_record_loads_with_no_region():
    rec = TaskRecord.create("old", routes=["vpn"])
    raw = json.loads((rec.dir / "task.json").read_text())
    raw.pop("vpn_region")
    (rec.dir / "task.json").write_text(json.dumps(raw))
    assert TaskRecord.load(rec.id).vpn_region is None


# -- the model's request ---------------------------------------------------------------------------------------------

def test_the_model_s_request_within_and_beyond_the_limit():
    rec = record(["vpn"])
    rec.vpn_region = "DE Frankfurt"
    out = vpn.request_region(rec, "uk london", "the BBC page says it is only available in the UK")
    assert out["changed"] and out["region"] == "UK London" and out["was"] == "DE Frankfurt"
    assert rec.vpn_region == "UK London" and rec.state["vpn_region"]["rule"] == "asked"
    assert rec.state["vpn_region_changes"][0]["reason"].startswith("the BBC page")
    assert vpn.request_region(rec, "UK London", "again")["changed"] is False              # no change, not counted
    assert vpn.request_region(rec, "Japan", "a Japanese archive")["changes_left"] == 0
    over = vpn.request_region(rec, "France", "a French catalogue")
    assert "at most 2" in over["error"] and rec.vpn_region == "JP Tokyo"
    assert len(rec.state["vpn_region_changes"]) == vpn.MAX_REGION_CHANGES
    assert rec.routes == ["vpn"]                                                           # never the routes


def test_the_model_s_request_is_refused_with_the_closest_names_and_when_the_person_decided(monkeypatch):
    monkeypatch.delenv("SCOUT_VPN_REGION", raising=False)
    rec = record(["vpn"])
    out = vpn.request_region(rec, "Germny", "German content")
    assert "no PIA region" in out["error"] and "DE " in out["error"]
    by_country = vpn.request_region(record(["vpn"]), "Germany", "German content")   # a country: its first region
    assert by_country["changed"] and by_country["region"] == "DE Frankfurt"
    assert "say why" in vpn.request_region(rec, "Japan", " ")["error"]
    assert "does not list the vpn" in vpn.request_region(record(["tor"]), "Japan", "x")["error"]
    monkeypatch.setenv("SCOUT_VPN_REGION", "DE Berlin")
    assert "wins over a request" in vpn.request_region(rec, "Japan", "x")["error"]
    monkeypatch.delenv("SCOUT_VPN_REGION")
    early = vpn.request_region(rec, "Japan", "a Japanese archive")             # before the route opened: asked
    assert early["changed"] and rec.vpn_region is None and rec.state["vpn_region_asked"]["region"] == "JP Tokyo"


def test_the_tool_is_offered_only_while_the_task_lists_the_vpn():
    def names(s):
        return [t["function"]["name"] for t in s._offered()]
    assert "vpn_region" in names(scout.agent.Scout(record(["vpn", "direct"]), llm=FakeLLM([]),
                                                   client_factory=mock_client))
    assert "vpn_region" not in names(scout.agent.Scout(record(["tor", "direct"]), llm=FakeLLM([]),
                                                       client_factory=mock_client))
    assert "vpn_region" not in names(scout.agent.Scout(record(["vpn"], parent="t0"), llm=FakeLLM([]),
                                                       client_factory=mock_client))     # never in a sub-agent


def test_a_sub_agent_cannot_change_its_region_even_by_calling_the_tool(vm):
    """Finding 8: `_offered` hid the tool from a child, and the dispatch still took the call."""
    rec = record(["vpn"], parent="t0")
    rec.vpn_region = "DE Frankfurt"
    s = scout.agent.Scout(rec, llm=FakeLLM([]), client_factory=mock_client)
    out = s.call(mock_client(), "vpn_region", {"region": "France", "reason": "French content"})
    assert "not for a sub-agent" in out["error"]
    assert rec.vpn_region == "DE Frankfurt" and "vpn_region_changes" not in rec.state


def test_a_region_asked_mid_run_applies_to_the_next_request(vm):
    rec = record(["vpn"])
    with net.http_client(net.TaskRoutes(["vpn"], routes.Verdicts(), rec), **FAST) as c:
        assert "[de-frankfurt]" in c.get("http://a.example/").text
        s = scout.agent.Scout(rec, llm=FakeLLM([]), client_factory=mock_client)
        out = s.call(c, "vpn_region", {"region": "UK London", "reason": "UK-only content"})
        assert out["changed"] and rec.vpn_region == "UK London"
        assert "[uk-london]" in c.get("http://a.example/").text
    assert sorted(vm.running()) == ["scout-vpn-de-frankfurt", "scout-vpn-uk-london"]
    assert "UK-only content" in (rec.dir / "events.jsonl").read_text()


# -- the containers ----------------------------------------------------------------------------------------------

def test_ensure_pulls_starts_and_then_leaves_a_healthy_current_container_alone(vm):
    notes: list[str] = []
    assert vm.pulled() == []
    assert vpn.ensure(vm.host, "DE Frankfurt", notes.append) == "pulled"
    assert vm.pulled() == [vpn.IMAGE]
    run = vm.container("DE Frankfurt")
    assert run[run.index("--label") + 1] == f"{vpn.LABEL}={vpn.config_label('DE Frankfurt')}"
    assert any("pulled in" in n for n in notes) and any("is up" in n for n in notes)
    before = len(vm.calls())
    assert vpn.ensure(vm.host, "DE Frankfurt", notes.append) == "current"
    assert not [c for c in vm.calls()[before:] if c[0] in ("run", "pull", "rm")]     # nothing started again
    no_secret_in(*notes, everything_written(vm))


def test_ensure_restarts_another_configuration_or_a_stopped_container(vm):
    (vm.state / "pulled.txt").write_text(vpn.IMAGE + "\n")
    assert vpn.ensure(vm.host, "UK London", lambda t: None) == "started" and not vm.ran("pull")
    run_json = vm.state / "containers" / "scout-vpn-uk-london" / "run.json"
    run = json.loads(run_json.read_text())
    run[run.index("--label") + 1] = f"{vpn.LABEL}=an-older-configuration"
    run_json.write_text(json.dumps(run))
    notes: list[str] = []
    assert vpn.ensure(vm.host, "UK London", notes.append) == "restarted"
    assert any("older configuration" in n for n in notes) and vm.ran("rm")
    (vm.state / "containers" / "scout-vpn-uk-london" / "status").write_text("exited")   # e.g. the VM rebooted
    assert vpn.ensure(vm.host, "UK London", lambda t: None) == "restarted"
    assert vpn.state(vm.host, region="UK London").running


def test_ensure_waits_while_the_tunnel_comes_up(vm):
    (vm.state / "pulled.txt").write_text(vpn.IMAGE + "\n")
    vm.says("late")                                                 # healthy from the third check on
    assert vpn.ensure(vm.host, "DE Frankfurt", lambda t: None) == "started"
    vm.says("nohealth")                                             # no health check: gluetun's log line decides
    vpn.stop(vm.host, "DE Frankfurt")
    assert vpn.ensure(vm.host, "DE Frankfurt", lambda t: None) == "started"
    assert vpn.state(vm.host, region="DE Frankfurt", with_log=True).up


def test_a_log_whose_last_word_is_a_reconnect_is_not_up():
    st = vpn.State(status="running", health="none", label=vpn.config_label(None),
                   log=["x Initialization Sequence Completed", "x [healthcheck] program has been unhealthy for 6s: "
                        "restarting VPN"])
    assert not st.up and st.current
    st.log.append("x Initialization Sequence Completed")
    assert st.up
    assert not vpn.State(status="exited", health="healthy").up


def test_ensure_cached_asks_the_vm_once_in_a_while(vm):
    vpn.ensure(vm.host, "DE Frankfurt", lambda t: None)
    n = len(vm.calls())
    assert vpn.ensure_cached(vm.host, "DE Frankfurt", lambda t: None) == "current" and len(vm.calls()) == n
    vm.mp.setattr(vpn, "FRESH_SECONDS", 0.0)
    vpn.ensure_cached(vm.host, "DE Frankfurt", lambda t: None)
    assert len(vm.calls()) > n


def test_clients_opened_at_once_start_a_container_once(vm):
    (vm.state / "pulled.txt").write_text(vpn.IMAGE + "\n")
    errors: list = []

    def opener():
        try:
            vpn.ensure_cached(vm.host, "DE Frankfurt", lambda t: None)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=opener) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert errors == [] and len(vm.ran("run")) == 1


def live(rec: TaskRecord) -> None:
    """The task looks live on this machine: run.json of this very process."""
    rec.save()
    liveness.write(rec.dir)


def seed(vm, name: str, status: str = "running") -> None:
    d = vm.state / "containers" / name
    (d / "Downloads").mkdir(parents=True)
    (d / "run.json").write_text(json.dumps(["run", "--name", name, "--label", f"{vpn.LABEL}=x"]))
    (d / "status").write_text(status)


def test_two_tasks_in_two_regions_at_once(vm):
    a, b = record(["vpn"]), record(["vpn"])
    a.vpn_region, b.vpn_region = "DE Frankfurt", "UK London"
    live(a)
    live(b)
    with net.http_client(net.TaskRoutes(["vpn"], routes.Verdicts(), a), **FAST) as ca, \
            net.http_client(net.TaskRoutes(["vpn"], routes.Verdicts(), b), **FAST) as cb:
        assert "[de-frankfurt]" in ca.get("http://x.example/").text
        assert "[uk-london]" in cb.get("http://x.example/").text
        assert "[de-frankfurt]" in ca.get("http://y.example/").text
    assert vm.running() == ["scout-vpn-de-frankfurt", "scout-vpn-uk-london"]
    assert vpn.in_use_by_live_tasks() == {"scout-vpn-de-frankfurt": a.id, "scout-vpn-uk-london": b.id}


def test_the_container_limit_removes_the_least_recently_used_free_one_never_a_live_task_s(vm):
    (vm.state / "pulled.txt").write_text(vpn.IMAGE + "\n")
    for name in ("scout-vpn-japan", "scout-vpn-france", "scout-vpn-it-milano"):
        seed(vm, name)
    busy = record(["vpn"])
    busy.vpn_region = "Japan"
    live(busy)
    vpn._update(lambda d: d.setdefault("used", {}).setdefault(vpn._host_key(vm.host), {}).update(
        {"scout-vpn-it-milano": 1000.0, "scout-vpn-france": 2000.0}))  # france used later: it-milano goes first
    # (explicit times: two _used calls in a row can fall in the same millisecond and tie)
    notes: list[str] = []
    vpn.ensure(vm.host, "DE Frankfurt", notes.append)
    assert vm.running() == ["scout-vpn-de-frankfurt", "scout-vpn-france", "scout-vpn-japan"]
    assert any("removing the VPN container scout-vpn-it-milano" in n for n in notes)
    seed(vm, "scout-vpn-spain", status="exited")                         # a stopped one goes first
    vpn.ensure(vm.host, "UK London", notes.append)
    assert "scout-vpn-spain" not in vm.running() and "scout-vpn-japan" in vm.running()
    assert "scout-vpn-uk-london" in vm.running()


def test_at_the_limit_with_every_container_in_use_the_route_cannot_be_used_now(vm, monkeypatch):
    (vm.state / "pulled.txt").write_text(vpn.IMAGE + "\n")
    for region in ("Japan", "France", "IT Milano"):
        seed(vm, vpn.container_name(region))
        r = record(["vpn"])
        r.vpn_region = region
        live(r)
    with pytest.raises(vpn.VpnError, match="at most 3") as e:
        vpn.ensure(vm.host, "DE Frankfurt", lambda t: None)
    assert "wait until one of them ends" in str(e.value)
    assert vm.running() == ["scout-vpn-france", "scout-vpn-it-milano", "scout-vpn-japan"]
    monkeypatch.setattr(routes, "start_check", routes.real_start_check)  # a new vpn-only task waits: route-down
    rec = scout.agent.Scout(record(["vpn"]), llm=FakeLLM([[call("finish", report="x")]]),
                            client_factory=lambda r: mock_client()).run()
    assert rec.status == "waiting" and rec.pause_reason == "route-down" and "at most 3" in rec.report


CHILD = """
import sys, json
sys.path.insert(0, {root!r})
from scout import vpn
try:
    print(json.dumps({{"ok": vpn.ensure(vpn.vpn_host(), {region!r}, lambda t: None)}}))
except vpn.VpnError as e:
    print(json.dumps({{"error": str(e)}}))
sys.stdout.flush()
sys.stdin.readline()  # keep the reservation live until the parent releases this process
"""


def ensure_in_another_process(region: str):
    import subprocess
    return subprocess.Popen([sys.executable, "-c", CHILD.format(root=str(ROOT), region=region)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=dict(os.environ))


def answer(proc) -> dict:
    out, err = proc.communicate(timeout=120)
    assert proc.returncode == 0, err.decode()
    return json.loads(out.decode().strip().splitlines()[-1])


def test_two_scout_processes_never_exceed_the_container_limit(vm):
    """Finding 3: the lock was per process; two processes on one inventory each started a container (4 of 3)."""
    (vm.state / "pulled.txt").write_text(vpn.IMAGE + "\n")
    for region in ("Japan", "IT Milano"):
        seed(vm, vpn.container_name(region))
        r = record(["vpn"])
        r.vpn_region = region
        live(r)
    vm.mp.setenv("FAKE_PODMAN_PS_DELAY", "1")         # both read the inventory before either starts (without a lock)
    a, b = ensure_in_another_process("France"), ensure_in_another_process("UK London")
    import select
    try:
        got = []
        for proc in (a, b):
            assert select.select([proc.stdout], [], [], 120)[0], "ensure never returned"
            got.append(json.loads(proc.stdout.readline()))
    finally:
        for proc in (a, b):
            proc.communicate(timeout=10)
    assert len(vm.running()) == vpn.MAX_VPN_CONTAINERS
    assert sorted("ok" in g for g in got) == [False, True]
    assert "at most 3" in next(g["error"] for g in got if "error" in g)


def test_a_container_being_started_by_another_process_is_never_evicted(vm):
    """Finding 4: the start ensured the container before the task's region was saved, so liveness did not protect
    it yet (scout-vpn-auto was evicted during the startup of another task)."""
    (vm.state / "pulled.txt").write_text(vpn.IMAGE + "\n")
    for region in ("Japan", "IT Milano"):
        seed(vm, vpn.container_name(region))
        r = record(["vpn"])
        r.vpn_region = region
        live(r)
    vpn.ensure(vm.host, None, lambda t: None)          # this process starts a task: its region is not saved yet
    got = answer(ensure_in_another_process("France"))
    assert "at most 3" in got["error"] and "process" in got["error"]
    assert "scout-vpn-auto" in vm.running() and "scout-vpn-france" not in vm.running()
    vpn.release(vm.host, "scout-vpn-auto")             # once this process lets it go, it may be taken
    assert "ok" in answer(ensure_in_another_process("France"))
    assert "scout-vpn-auto" not in vm.running()


@pytest.mark.parametrize("status", ["running", "exited"])
def test_a_container_of_another_configuration_is_not_replaced_under_a_live_task(vm, status):
    """Finding 4: the replacement path ran `podman rm -f` on a running container whose live owner was visible."""
    (vm.state / "pulled.txt").write_text(vpn.IMAGE + "\n")
    seed(vm, "scout-vpn-de-frankfurt", status=status)  # label "x": another configuration, running
    owner = record(["vpn"])
    owner.vpn_region = "DE Frankfurt"
    live(owner)
    with pytest.raises(vpn.VpnError, match=f"task {owner.id} uses it now"):
        vpn.ensure(vm.host, "DE Frankfurt", lambda t: None, task="another-task")
    assert not vm.ran("rm") and not vm.ran("run")
    assert vpn.ensure(vm.host, "DE Frankfurt", lambda t: None, task=owner.id) == "restarted"   # its own task may
    assert vpn.state(vm.host, region="DE Frankfurt").current


# -- failures ------------------------------------------------------------------------------------------------------

def test_missing_secrets_name_the_stdin_command_and_nothing_is_started(vm):
    (vm.state / "secrets" / "openvpn_password").unlink()
    with pytest.raises(vpn.VpnError) as e:
        vpn.ensure(vm.host, "DE Frankfurt", lambda t: None)
    msg = str(e.value)
    assert "no podman secret openvpn_password" in msg and "openvpn_user" not in msg.split("fix:")[0]
    assert 'read -rs P && printf %s "$P" | ssh -- scout@vm podman secret create openvpn_password -' in msg
    assert not vm.ran("run") and not vm.ran("pull")
    no_secret_in(msg, everything_written(vm))


@pytest.mark.parametrize("mode, says", [
    ("auth", "AUTH_FAILED"),
    ("notun", "TUN device"),
    ("region", "no region by that name"),
    ("slow", "did not come up within"),
])
def test_a_failure_gives_its_cause_and_fix_and_never_a_secret_or_an_address(vm, mode, says):
    vm.says(mode)
    with pytest.raises(vpn.VpnError) as e:
        vpn.ensure(vm.host, "DE Frankfurt", lambda t: None)
    msg = str(e.value)
    assert says in msg and "fix:" in msg
    if mode == "auth":
        assert "openvpn_user and openvpn_password" in msg
    no_secret_in(msg, everything_written(vm))


def test_a_pull_that_fails_says_why(vm):
    vm.mp.setenv("FAKE_PODMAN_PULL_FAIL", "Error: initializing source docker://qmcgaw/gluetun: pinging container "
                                         "registry registry-1.docker.io: dial tcp 198.51.100.4:443: i/o timeout")
    with pytest.raises(vpn.VpnError, match="could not download the gluetun image") as e:
        vpn.ensure(vm.host, "DE Frankfurt", lambda t: None)
    assert "198.51.100.4" not in str(e.value) and not vm.ran("run")


def test_podman_missing_and_ssh_failing_are_named(vm, monkeypatch):
    (vm.tmp / "bin" / "podman").unlink()
    with pytest.raises(vpn.VpnError, match="podman is not installed on the VM"):
        vpn.state(vm.host)
    monkeypatch.setenv("FAKE_SSH_SAY", "vm=refused")
    with pytest.raises(vpn.VpnError, match="ssh scout@vm failed"):
        vpn.state(vm.host)


def test_every_ssh_call_keeps_scouts_options_and_the_target_after_the_double_dash(vm):
    from scout.browser import hosts
    vpn.ready(record(["vpn"]), vm.host, lambda t: None)
    with vpn.proxy_url(vm.host, vpn.port_for("DE Frankfurt")) as url:
        assert url.startswith("http://127.0.0.1:")
    lines = [line.split("\x1f") for line in vm.argv_log.read_text().splitlines()
             if line.startswith("-o")]                     # an ssh call's first line (a script's lines follow it)
    assert lines
    for argv in lines:
        assert argv[:len(hosts.SSH_OPTS)] == hosts.SSH_OPTS and argv[argv.index("--") + 1] == "scout@vm"
    tunnels = [a for a in lines if "-L" in a]
    assert tunnels and all(a[a.index("-L") + 1].startswith("127.0.0.1:")
                           and ":127.0.0.1:" in a[a.index("-L") + 1] for a in tunnels)


# -- the route: requests ---------------------------------------------------------------------------------------------

@pytest.fixture
def spy(monkeypatch):
    """Which proxies the routes' transports were made with: None is a direct transport."""
    made: list = []
    real = net._inner

    def inner(proxy):
        made.append(proxy)
        if proxy is None:
            return httpx.MockTransport(lambda r: httpx.Response(200, json={"route": "direct"}))
        return real(proxy)
    monkeypatch.setattr(net, "_inner", inner)
    return made


def test_the_route_opens_and_every_vpn_request_goes_through_its_proxy_and_none_direct(vm, spy):
    with net.http_client(["vpn"], **FAST) as c:
        r = c.get("http://papers.example/x")
        assert r.status_code == 200 and "papers.example through the vpn [de-frankfurt]" in r.text
        assert c.get("http://no-such-host.invalid/y").status_code == 200    # resolved behind the proxy, not here
    assert vm.proxy("DE Frankfurt").seen == [("GET", "papers.example"), ("GET", "no-such-host.invalid")]
    assert len(spy) == 1 and spy[0].startswith("http://127.0.0.1:")         # one transport, the proxy's: no direct
    assert vm.running() == ["scout-vpn-de-frankfurt"]                       # the route started the container


def test_an_https_request_is_a_connect_that_carries_the_host_name(vm, spy):
    with net.http_client(["vpn"], **FAST) as c:
        with pytest.raises(httpx.ProxyError):
            c.get("https://secret-site.invalid/")
    assert ("CONNECT", "secret-site.invalid:443") in vm.proxy("DE Frankfurt").seen


def test_a_host_refused_on_the_vpn_moves_to_the_next_listed_route(vm, spy):
    vm.proxy("DE Frankfurt").refuse.add("blocks-vpn.example")
    v = routes.Verdicts()
    with net.http_client(["vpn", "direct"], verdicts=v, **FAST) as c:
        assert c.get("http://blocks-vpn.example/a").json() == {"route": "direct"}
        assert "through the vpn" in c.get("http://fine.example/").text
    assert v.bad("blocks-vpn.example", "vpn") and not v.bad("fine.example", "vpn")


def test_with_the_tunnel_down_requests_fail_and_go_only_to_a_listed_route(vm, spy):
    vpn.ensure(vm.host, "DE Frankfurt", lambda t: None)
    vm.proxy("DE Frankfurt").down = True
    with net.http_client(["vpn"], **FAST) as c:
        with pytest.raises(httpx.TransportError):
            c.get("http://down.example/")
    assert spy == [spy[0]] and spy[0] is not None                         # never a direct transport
    v = routes.Verdicts()
    with net.http_client(["vpn", "direct"], verdicts=v, **FAST) as c:
        assert c.get("http://down.example/").json() == {"route": "direct"}
    assert v.bad("down.example", "vpn")


def test_a_region_that_cannot_be_opened_mid_client_is_a_connection_failure(vm, spy):
    rec = record(["vpn"])
    v = routes.Verdicts()
    with net.http_client(net.TaskRoutes(["vpn", "direct"], v, rec), **FAST) as c:
        assert "[de-frankfurt]" in c.get("http://a.example/").text
        vm.says("auth")
        rec.vpn_region = "UK London"                                       # its container will not connect
        assert c.get("http://a.example/").json() == {"route": "direct"}    # the next listed route, never another
    assert v.bad("a.example", "vpn")


def test_vpn_then_tor_goes_to_tor_and_never_direct(vm, monkeypatch):
    seen = []

    @contextmanager
    def fake_tor():
        yield "socks5://127.0.0.1:1"
    monkeypatch.setattr(net, "tor_proxy_url", fake_tor)

    class Failing(httpx.BaseTransport):
        def handle_request(self, request):
            seen.append("vpn")
            raise httpx.ConnectError("the tunnel is down", request=request)
    monkeypatch.setitem(routes.ROUTES, "vpn", replace(routes.real_vpn_route, open=lambda stack: Failing()))

    def inner(proxy):
        route = "tor" if proxy and proxy.startswith("socks5") else "direct"

        def handler(request):
            seen.append(route)
            return httpx.Response(200, json={"route": route})
        return httpx.MockTransport(handler)
    monkeypatch.setattr(net, "_inner", inner)
    with net.http_client(["vpn", "tor"], **FAST) as c:
        assert c.get("http://x.example/").json() == {"route": "tor"}
    assert seen == ["vpn", "tor"]


# -- the start check and the run -------------------------------------------------------------------------------------

def test_the_start_check_chooses_the_region_and_asks_the_proxy_one_connect(vm):
    rec = TaskRecord.create("q", routes=["vpn"])
    assert routes.real_start_check(rec) == {"vpn": None}
    assert rec.state["browser_route"] == "vpn" and rec.tor is False and rec.vpn_region == "DE Frankfurt"
    assert vm.proxy("DE Frankfurt").seen == [("CONNECT", vpn.PROBE_TARGET)]   # its own loopback: no third party


def test_the_connect_check():
    p = FakeProxy()
    try:
        assert vpn.connect_check(f"http://127.0.0.1:{p.port}") is None
        p.down = True
        assert vpn.connect_check(f"http://127.0.0.1:{p.port}") is not None
    finally:
        p.close()
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.close()
    assert "Error" in (vpn.connect_check(f"http://127.0.0.1:{port}") or "")


def test_a_vpn_only_task_stops_route_down_when_the_check_fails_and_never_goes_direct(vm, monkeypatch):
    monkeypatch.setattr(routes, "start_check", routes.real_start_check)
    vm.says("auth")
    opened = []

    def factory(task_routes):
        opened.append(task_routes)
        return mock_client()
    rec = scout.agent.Scout(record(["vpn"]), llm=FakeLLM([[call("finish", report="x")]]),
                            client_factory=factory).run()
    assert rec.status == "waiting" and rec.pause_reason == "route-down" and opened == []
    assert "AUTH_FAILED" in rec.report and "never takes a route" in rec.report
    no_secret_in(everything_written(vm, rec))


def test_vpn_then_direct_goes_on_directly_after_the_vpn_fails(vm, monkeypatch):
    monkeypatch.setattr(routes, "start_check", routes.real_start_check)
    vm.says("notun")
    got, notes = [], []

    def factory(task_routes):
        got.append(task_routes)
        return mock_client()
    rec = scout.agent.Scout(record(["vpn", "direct"]), llm=FakeLLM([[call("finish", report="done")]]),
                            client_factory=factory, notify=notes.append, verify=False).run()
    assert rec.status == "done" and rec.state["browser_route"] == "direct"
    assert got[0].names == ["vpn", "direct"] and got[0].verdicts.unavailable("vpn") and got[0].rec is rec
    assert any("vpn route is not used in this run" in n for n in notes)
    no_secret_in(everything_written(vm, rec))


def test_vpn_then_tor_goes_to_tor_when_the_vpn_fails(vm, monkeypatch):
    monkeypatch.setattr(routes, "start_check", routes.real_start_check)
    monkeypatch.setitem(routes.ROUTES, "tor", replace(routes.ROUTES["tor"], check=lambda: None))
    vm.says("region")
    rec = scout.agent.Scout(record(["vpn", "tor"]), llm=FakeLLM([[call("finish", report="done")]]),
                            client_factory=lambda r: mock_client(), verify=False).run()
    assert rec.status == "done" and rec.state["browser_route"] == "tor" and rec.tor is True


def test_a_whole_run_on_the_vpn_fetches_through_its_region_and_records_no_secret(vm, monkeypatch, spy):
    monkeypatch.setattr(routes, "start_check", routes.real_start_check)
    llm = FakeLLM([[call("fetch_page", url="http://papers.example/hydrogen")],
                   [call("vpn_region", region="UK London", reason="a UK-only archive")],
                   [call("fetch_page", url="http://papers.example/uk")], [call("finish", report="done")]])
    notes: list[str] = []
    rec = scout.agent.Scout(record(["vpn"]), llm=llm, verify=False, notify=notes.append).run()
    assert rec.status == "done" and rec.state["browser_route"] == "vpn" and rec.vpn_region == "UK London"
    assert ("GET", "papers.example") in vm.proxy("DE Frankfurt").seen
    assert ("GET", "papers.example") in vm.proxy("UK London").seen and None not in spy
    fetched = [s for s in rec.steps if s.tool == "fetch_page"]
    assert "de-frankfurt" in fetched[0].summary and "uk-london" in fetched[1].summary
    assert any("exits in the region DE Frankfurt (near" in n for n in notes)
    no_secret_in(everything_written(vm, rec))


# -- the browser on the vpn route ------------------------------------------------------------------------------------

def test_the_browser_opens_the_region_s_profile_after_its_container_is_ensured(vm, monkeypatch):
    asked = []
    real = vpn.ensure_cached
    monkeypatch.setattr(vpn, "ensure_cached", lambda host, region=None, notify=None, **kw: asked.append(region)
                        or real(host, region, notify, **kw))
    rec = record(["vpn"], browser_route="vpn")
    rec.vpn_region = "UK London"
    s = scout.agent.Scout(rec, llm=FakeLLM([]), client_factory=mock_client)
    started = []
    monkeypatch.setattr(scout.agent, "BrowserRunner", lambda profile, setup=None: started.append(
        (profile, list(asked))) or SimpleNamespace(add_guard=lambda g: None, profile=profile))
    s.browser
    assert started == [("research-vpn-uk-london", ["UK London", "UK London"])]
    assert s._browser_way() == "vpn:uk-london"


def test_a_vpn_that_cannot_be_ensured_refuses_the_browser_never_another_route(vm, monkeypatch):
    vm.says("auth")
    s = scout.agent.Scout(record(["vpn", "direct"], browser_route="vpn"), llm=FakeLLM([]),
                          client_factory=mock_client)
    monkeypatch.setattr(scout.agent, "BrowserRunner", lambda *a, **k: pytest.fail("a browser was started"))
    with pytest.raises(ValueError, match="vpn route cannot be used.*AUTH_FAILED"):
        s.browser


def test_a_region_change_moves_an_open_vpn_browser(vm):
    rec = record(["vpn"], browser_route="vpn")
    rec.vpn_region = "DE Frankfurt"
    s = scout.agent.Scout(rec, llm=FakeLLM([]), client_factory=mock_client)
    moved = []
    s._browser = SimpleNamespace(profile="research-vpn-de-frankfurt", close=lambda: None)
    s._new_browser = lambda to: SimpleNamespace(profile=to, start=lambda: moved.append(to))
    out = s._vpn_region({"region": "Japan", "reason": "a Japanese archive"})
    assert out["changed"] and moved == ["research-vpn-jp-tokyo"] and "moved to research-vpn-jp-tokyo" in out["browser"]


def test_a_region_switch_that_fails_changes_nothing(vm):
    """Finding 5: Frankfurt to France hit a capacity error, and still said `changed: true` and used a change; the
    HTTP client went to France while the browser stayed in Frankfurt."""
    rec = record(["vpn"], browser_route="vpn")
    rec.vpn_region = "DE Frankfurt"
    s = scout.agent.Scout(rec, llm=FakeLLM([]), client_factory=mock_client)
    moved = []
    s._browser = SimpleNamespace(profile="research-vpn-de-frankfurt", close=lambda: None)
    s._new_browser = lambda to: SimpleNamespace(profile=to, start=lambda: moved.append(to))
    vm.says("auth")                                                     # France's container will not connect
    out = s._vpn_region({"region": "France", "reason": "a French catalogue"})
    assert "error" in out and not out.get("changed") and "stays DE Frankfurt" in out["error"]
    assert rec.vpn_region == "DE Frankfurt" and rec.state.get("vpn_region_changes", []) == [] and moved == []
    assert "scout-vpn-france" not in vpn.reserved(vm.host)
    t = vpn.RegionTransport(None, rec, vm.host, lambda t: None)
    assert t.region() == "DE Frankfurt"                                 # HTTP stays with the browser
    vm.says("ok")
    out = s._vpn_region({"region": "France", "reason": "a French catalogue"})
    assert out["changed"] and moved == ["research-vpn-france"] and rec.vpn_region == "France"
    assert len(rec.state["vpn_region_changes"]) == 1


def test_a_site_that_refused_the_vpn_browser_is_not_retried_from_another_region(vm, spy):
    """Finding 2: a 403 in Frankfurt, an accepted switch to France, a second navigation to the same host."""
    rec = record(["vpn", "direct"], browser_route="vpn")
    rec.vpn_region = "DE Frankfurt"
    s = scout.agent.Scout(rec, llm=FakeLLM([]), client_factory=mock_client)
    opened = []

    def call(name, a, approve=None):
        opened.append(a["url"])
        return {"url": a["url"], "title": "Access denied", "http_status": 403}
    s._browser = SimpleNamespace(profile="research-vpn-de-frankfurt", call=call, page=None,
                                 view=SimpleNamespace(url="https://shop.example/denied", title="Denied", text="x"),
                                 close=lambda: None)
    s._new_browser = lambda to: SimpleNamespace(profile=to, start=lambda: None)
    s._browser_call("browser_open", {"url": "https://shop.example/item"})
    assert routes.verdicts_of(rec).bad("shop.example", "vpn")
    assert "region change is not a way past a block" in s._vpn_region(
        {"region": "France", "reason": "the site blocks VPN exits in Germany"})["error"]
    assert s._vpn_region({"region": "France", "reason": "French content"})["changed"]   # allowed, and yet:
    out = s._browser_call("browser_open", {"url": "https://shop.example/other"})
    assert "refused this task's vpn route" in out["error"] and "fetch_page" in out["error"]
    assert opened == ["https://shop.example/item"]                      # never opened again on the vpn
    with net.http_client(net.TaskRoutes(["vpn", "direct"], routes.verdicts_of(rec), rec), **FAST) as c:
        assert c.get("http://shop.example/x").json() == {"route": "direct"}   # the next listed route
    alone = record(["vpn"], browser_route="vpn")
    routes.verdicts_of(alone).record("shop.example", "vpn", False, "403")
    s2 = scout.agent.Scout(alone, llm=FakeLLM([]), client_factory=mock_client)
    assert "hand_to_human" in s2._vpn_refused_host("https://shop.example/")["error"]


def test_web_search_on_the_vpn_route_uses_the_region_s_profile(vm):
    asked = []

    async def search(query, **kw):
        asked.append(kw)
        return SimpleNamespace(results=[], tor=False, needs_human=False, live_view=None)
    rec = record(["vpn"], browser_route="vpn")
    rec.vpn_region = "France"
    s = scout.agent.Scout(rec, llm=FakeLLM([]), client_factory=mock_client, web_search_fn=search)
    out = s._web_search({"query": "q"})
    assert "error" not in out and asked[0]["profile"] == "research-vpn-france" and asked[0]["tor"] is False


def test_a_vpn_task_never_moves_to_a_site_profile_of_another_way(vm):
    cfg = load_browser_config()
    direct = site_profiles.SiteProfile(name="bank", sites=("bank.example",), base="research", port=9400)
    de = site_profiles.SiteProfile(name="bank-de", sites=("bank.example",), base="research-vpn-de-frankfurt",
                                   port=9401)
    cfg2 = site_profiles.merge(cfg, {"bank": direct, "bank-de": de}, source=vm.tmp / "sp.yaml")
    assert cfg2.profile("bank-de").vpn_region == "DE Frankfurt"
    assert site_profiles.profile_way(cfg2, "bank-de") == "vpn:de-frankfurt"
    here = "research-vpn-de-frankfurt"
    assert site_profiles.move_for(cfg2, "https://bank.example/", current=here, tor="vpn:de-frankfurt").to == "bank-de"
    m = site_profiles.move_for(cfg2, "https://bank.example/", current="research-vpn-uk-london", tor="vpn:uk-london")
    assert m.to is None and m.gate == "site-profile-tor" and "region uk-london" in m.why
    assert site_profiles.move_for(cfg2, "https://bank.example/", current="research", tor=False).to == "bank"
    assert site_profiles.slot_problem(cfg2, "bank", "vpn:de-frankfurt")
    assert not site_profiles.slot_problem(cfg2, "bank-de", "vpn:de-frankfurt")
    assert site_profiles.slot_problem(cfg2, "bank-de", "vpn:uk-london")
    uk = site_profiles.SiteProfile(name="bank-uk", sites=("bank.example",), base="research-vpn-uk-london", port=9402)
    site_profiles.merge(cfg, {"bank-de": de, "bank-uk": uk}, source=vm.tmp / "sp.yaml")   # one per site and way


def test_region_site_profiles_work_for_sign_in_resume_and_slot(vm):
    """Finding 6: a Frankfurt task with a matching `bank-de` profile: sign-in refused to make a site profile,
    resume dropped the saved one, and both slot checks refused `bank-de` as if the task were `vpn:auto`."""
    import scout.cli as cli
    site_profiles.add("bank-de", ["bank.example"], base="research-vpn-de-frankfurt")
    site_profiles.add("bank", ["bank.example"], base="research")
    assert not cli._slot_refused("bank-de", cli._browser_goes_tor(["vpn"]))          # run: the region comes later
    assert cli._slot_refused("bank", cli._browser_goes_tor(["vpn"]))                 # another route: refused
    rec = record(["vpn"], browser_route="vpn")
    rec.vpn_region = "DE Frankfurt"
    assert cli._browser_way_of(rec) == "vpn:de-frankfurt" and not cli._slot_refused("bank-de", cli._browser_way_of(rec))
    rec.vpn_region = "UK London"
    assert cli._slot_refused("bank-de", cli._browser_way_of(rec))                    # the region is checked
    rec.vpn_region = "DE Frankfurt"
    rec.state["browser_profile"] = "bank-de"                                         # resume: the saved one
    s = scout.agent.Scout(rec, llm=FakeLLM([]), client_factory=mock_client)
    assert s._resumed_profile(load_browser_config(), "research-vpn-de-frankfurt") == "bank-de"
    moved = []

    def switch(to):
        left, b.profile = b.profile, to
        moved.append(to)
        return left
    b = s._browser = SimpleNamespace(profile="research-vpn-de-frankfurt", page=None, switch=switch,
                                     _goto=lambda url: None, run=lambda coro, timeout=0: {"ok": True})
    entry = SimpleNamespace(site="shop.example", domains=("shop.example",))
    assert s._sign_in_profile(entry, "https://shop.example/login") is None          # sign-in: made and moved
    made = load_browser_config().profile(moved[0])
    assert made.base == "research-vpn-de-frankfurt" and made.vpn_region == "DE Frankfurt"
    assert site_profiles.profile_way(load_browser_config(), moved[0]) == "vpn:de-frankfurt"


# -- the doctor ------------------------------------------------------------------------------------------------------

def vpn_probe(c: doctor.Context) -> doctor.Result:
    p = next(p for p in doctor.PROBES if p.name == "vpn")
    return p.check(c)


@pytest.fixture
def doctor_vm(vm, monkeypatch):
    """The doctor's vm-ssh check answered as passed for the fake VM (its own tests are tests/test_v2_n9.py)."""
    t = SimpleNamespace(host=vm.host, ssh=SimpleNamespace(connected=True))
    check = SimpleNamespace(applies=True, bad=False, stopped=False, passed=False, chosen=None,
                            try_for=lambda name: t)
    monkeypatch.setattr(doctor, "vm", lambda ctx: check)
    return vm


def test_the_vpn_probe_runs_only_when_the_vpn_is_among_the_routes(doctor_vm, monkeypatch):
    assert "vpn" in [p.name for p in doctor.PROBES]
    monkeypatch.delenv("SCOUT_ROUTES", raising=False)
    monkeypatch.setenv("SCOUT_TOR", "ask")
    assert vpn_probe(doctor.Context()).status == "SKIP"
    assert vpn_probe(doctor.Context(routes=["tor", "direct"])).status == "SKIP"
    before = len(doctor_vm.calls())
    assert vpn_probe(doctor.Context(routes=["tor"])).status == "SKIP" and len(doctor_vm.calls()) == before
    monkeypatch.setenv("SCOUT_ROUTES", "vpn,direct")
    monkeypatch.delenv("SCOUT_TOR")
    r = vpn_probe(doctor.Context())
    assert r.status == "WARN" and "starts it by itself" in r.detail and not doctor_vm.ran("run")   # nothing started
    assert doctor_vm.learnt() == 0                                         # the doctor never asks the VM's location


def test_the_vpn_probe_checks_the_task_s_region_and_names_each_failure(doctor_vm):
    rec = record(["vpn"])
    rec.vpn_region = "UK London"
    vpn.ensure(doctor_vm.host, "UK London", lambda t: None)
    r = vpn_probe(doctor.Context(routes=["vpn"], task=rec))
    assert r.status == "OK" and "no secret was read" in r.detail and "UK London" in r.detail
    assert vpn_probe(doctor.Context(routes=["vpn"], task=rec, vpn_region="Japan")).status == "WARN"   # not running
    assert vpn_probe(doctor.Context(routes=["vpn"], vpn_region="Japn!")).status == "FAIL"
    doctor_vm.says("auth")
    r = vpn_probe(doctor.Context(routes=["vpn"], task=rec))
    assert r.status == "FAIL" and "AUTH_FAILED" in r.detail and "openvpn_password" in r.fix
    no_secret_in(r.detail, r.fix)
    doctor_vm.says("ok")
    doctor_vm.proxy("UK London").down = True
    r = vpn_probe(doctor.Context(routes=["vpn"], task=rec))
    assert r.status == "FAIL" and "does not answer through the tunnel" in r.detail
    (doctor_vm.state / "secrets" / "openvpn_user").unlink()
    r = vpn_probe(doctor.Context(routes=["vpn"], task=rec))
    assert r.status == "FAIL" and "podman secret create openvpn_user -" in r.fix
    no_secret_in(r.detail, r.fix, everything_written(doctor_vm))


def test_doctor_task_reads_the_task_s_routes_and_region(monkeypatch):
    import scout.cli
    seen = []
    monkeypatch.setattr(doctor, "run", lambda c: seen.append(c) or [])
    rec = TaskRecord.create("q", routes=["vpn", "direct"])
    assert scout.cli.main(["doctor", "--task", rec.id, "--region", "Japan"]) == 0
    assert seen[0].routes == ["vpn", "direct"] and seen[0].task.id == rec.id and seen[0].vpn_region == "Japan"


def test_complete_carries_the_region():
    from scout import complete
    from scout.task import TaskRecord
    old = TaskRecord.create("get the data", routes=["vpn", "direct"])
    old.vpn_region = "DE Frankfurt"
    old.leads = [{"id": "l1", "url": "https://example.org/d.zip", "reason": "outage", "status": "open",
                  "attempts": 1, "retry_at": 0}]
    old.status, old.pause_reason = "partial", "step-cap"
    old.save()
    new = complete.make(old.id)
    assert new.vpn_region == "DE Frankfurt" and TaskRecord.load(new.id).vpn_region == "DE Frankfurt"


# -- the orchestrator's live check of 2026-12-23 ---------------------------------------------------------------------

FIXTURE = Path(__file__).parent / "fixtures" / "gluetun-pia-regions.txt"


def test_every_built_in_region_is_one_the_pinned_gluetun_image_knows():
    real = {line.strip() for line in FIXTURE.read_text().splitlines() if line.strip()}
    assert len(real) > 150
    assert [r.name for r in vpn.REGIONS if r.name not in real] == []
    assert vpn.known("Japan").name == "JP Tokyo" and vpn.known("jp").name == "JP Tokyo"   # a country stands for one
    assert vpn.known("greece").name == "Greece" and vpn.known("Atlantis") is None


def test_openvpn_s_own_warnings_in_gluetun_s_log_are_gluetun_retrying_not_a_failure():
    """Live: a UK London server did not finish its TLS handshake; "TLS handshake failed" was read as a failed pull."""
    log = ["2026-12-23T20:40:10Z WARN [openvpn] TLS Error: TLS key negotiation failed to occur within 20 seconds "
           "(check your network connectivity)", "2026-12-23T20:40:10Z INFO [openvpn] TLS Error: TLS handshake failed",
           "2026-12-23T20:40:10Z INFO [openvpn] SIGTERM[soft,tls-error] received, process exiting"]
    assert vpn.explain("\n".join(log), log=True) is None
    assert vpn.explain("Error: initializing source docker://x: TLS handshake timeout").name == "pull"   # podman's
    assert vpn.explain("ERROR [openvpn] AUTH: Received control message: AUTH_FAILED", log=True).name == "auth"
    assert {f.name for f in vpn.FAILURES if f.in_log} == {"auth", "no-tun", "region"}


def test_vpn_browser_loopback_never_goes_direct_even_when_the_proxy_dies():
    from playwright.sync_api import sync_playwright, Error
    proxy, origin = FakeProxy("proxy"), FakeProxy("origin")
    flags = load_browser_config(ROOT / "config" / "browsers.yaml").profile("research-vpn").flags
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(args=[*flags, f"--proxy-server=http://127.0.0.1:{proxy.port}"])
            page = browser.new_page()
            url = f"http://127.0.0.1:{origin.port}"
            page.goto(url + "/first")
            assert "[proxy]" in page.content()
            proxy.down = True
            with pytest.raises(Error):
                page.goto(url + "/second", timeout=5000)
            browser.close()
        assert not origin.seen
    finally:
        proxy.close()
        origin.close()


def test_vm_lease_outlives_the_inventory_lock_across_independent_clients(vm, monkeypatch):
    vpn.ensure(vm.host, "Japan", lambda _: None)
    # This second client shares only the VM, neither local reservations nor task records.
    monkeypatch.setenv("SCOUT_HOME", str(vm.tmp / "second-client"))
    for region in ("France", "IT Milano"):
        seed(vm, vpn.container_name(region))
        r = record(["vpn"])
        r.vpn_region = region
        live(r)
    got = answer(ensure_in_another_process("UK London"))
    assert "at most 3" in got["error"] and "scout-vpn-japan" in vm.running()
    vpn.release(vm.host, "scout-vpn-japan")
    assert "ok" in answer(ensure_in_another_process("UK London"))


def test_region_change_opens_a_tab_before_retiring_the_previous_browser(vm, monkeypatch):
    from scout.browser.agent_tools import BrowserRunner
    rec = record(["vpn"], browser_route="vpn")
    rec.vpn_region = "DE Frankfurt"
    s = scout.agent.Scout(rec, llm=FakeLLM([]), client_factory=mock_client)
    old = s._browser = SimpleNamespace(profile="research-vpn-de-frankfurt", close=lambda: pytest.fail("lost old tab"))
    monkeypatch.setattr(vpn, "ensure_cached", lambda *a, **k: None)
    async def fail(self):
        raise RuntimeError("no CDP")
    monkeypatch.setattr(BrowserRunner, "_ensure", fail)
    out = s._vpn_region({"region": "France", "reason": "French catalogue"})
    assert not out["changed"] and "startup failed" in out["error"]
    assert s._browser is old and not rec.state["vpn_region_changes"] and rec.vpn_region == "DE Frankfurt"


def test_vpn_redirect_checked_before_each_document_request_even_after_region_change(vm, monkeypatch):
    import asyncio
    rec = record(["vpn"], browser_route="vpn")
    rec.vpn_region = "DE Frankfurt"
    s = scout.agent.Scout(rec, llm=FakeLLM([]), client_factory=mock_client)
    routes.verdicts_of(rec).record("shop.example", "vpn", False, "HTTP 403", refused=True)
    rec.vpn_region = "France"
    runner = s._new_browser("research-vpn-france")
    calls = []
    async def send(method, args):
        calls.append(method)
    try:
        for host in ("allowed.example", "shop.example"):
            asyncio.run(runner._paused(SimpleNamespace(send=send), {
                "resourceType": "Document", "requestId": host, "request": {"url": f"https://{host}/"}}))
        assert calls == ["Fetch.continueRequest", "Fetch.failRequest"]
    finally:
        runner.close()


def test_long_custom_profile_preserves_region_identity(tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_WHERE", "vm")
    raw = yaml.safe_load((ROOT / "config" / "browsers.yaml").read_text())
    base = "custom-vpn-" + "x" * 22
    raw["profiles"][base] = raw["profiles"].pop("research-vpn")
    raw["search"]["vpn_profile"] = base
    cfg = tmp_path / "custom.yaml"
    cfg.write_text(yaml.safe_dump(raw))
    profiles = load_browser_config(cfg).profiles
    for region in ("US East", "US East Streaming Optimized"):
        name = vpn.derived_name(base, region)
        assert len(name) <= 40 and profiles[name].vpn_region == region


def test_failed_destinations_leave_room_for_another_switch(vm):
    rec = record(["vpn"], browser_route="vpn")
    rec.vpn_region = "DE Frankfurt"
    s = scout.agent.Scout(rec, llm=FakeLLM([]), client_factory=mock_client)
    old = s._browser = SimpleNamespace(profile="research-vpn-de-frankfurt", close=lambda: None)
    vpn.ensure(vm.host, rec.vpn_region, lambda _: None)

    def fail():
        raise RuntimeError("no CDP")

    s._new_browser = lambda to: SimpleNamespace(profile=to, start=fail, close=lambda: None)
    for region in ("France", "UK London"):
        out = s._vpn_region({"region": region, "reason": "local catalogue"})
        assert "startup failed" in out["error"] and s._browser is old
        assert set(vpn.reserved(vm.host)) == {"scout-vpn-de-frankfurt"}
        assert not vpn._leased_elsewhere(vm.host, vpn.container_name(region))
    # A destination already in use by this process must keep its lease on failure.
    vpn.ensure(vm.host, "France", lambda _: None)
    assert "startup failed" in s._vpn_region({"region": "France", "reason": "local catalogue"})["error"]
    assert vpn._leased_elsewhere(vm.host, "scout-vpn-france")
    s._new_browser = lambda to: SimpleNamespace(profile=to, start=lambda: None)
    assert s._vpn_region({"region": "Japan", "reason": "local catalogue"})["changed"]
    assert set(vm.running()) == {"scout-vpn-de-frankfurt", "scout-vpn-france", "scout-vpn-jp-tokyo"}


def test_failed_switch_leaves_another_process_using_the_destination(vm):
    import select
    other = ensure_in_another_process("France")
    try:
        assert select.select([other.stdout], [], [], 120)[0]
        assert "ok" in json.loads(other.stdout.readline())
        # The child uses the normal port table, while the parent fixture uses temporary ports.
        vm.mp.setattr(vpn, "port_for", lambda region: vpn.PROXY_PORTS[1 + vpn._place(region)])
        with pytest.raises(ValueError, match="no CDP"):
            with vpn.switch_destination(vm.host, "France", lambda _: None, task="switch"):
                raise ValueError("no CDP")
        assert vpn.reserved(vm.host)["scout-vpn-france"] == [other.pid]
        assert vpn._leased_elsewhere(vm.host, "scout-vpn-france")
    finally:
        other.communicate(timeout=10)
