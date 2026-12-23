"""V2 N2: the vpn route (PIA through gluetun on the browser VM), offline.

A fake VM: ssh runs locally (tests/fake_ssh.py: commands through `sh`, `-L` tunnels as TCP forwarders), podman is
tests/fake_podman.py (the VPN container's secrets, pull, run with labels, inspect, health check, logs, rm), and the
VM's proxy port is a fake HTTP proxy on 127.0.0.1 that answers every request itself, recording the host it was
asked for (nothing leaves this machine). The fake podman secrets hold a known fake value: it must appear in no
record, log, error or command line.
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
from scout import doctor, routes, site_profiles, vpn
from scout.browser.config import load_browser_config, parse_browser_config
from scout.task import TaskRecord

from test_phase1 import FakeLLM, call, mock_client

ROOT = Path(__file__).resolve().parent.parent
SECRET_USER = "p1234567-fake-user"
SECRET_PASSWORD = "Pia-Fake-Secret-31337"            # the fake secret: never anywhere Scout writes or shows
FAKE_EXIT = "203.0.113.77"                           # the address the fake gluetun log names: never shown
FAST = dict(policy=net.RetryPolicy(attempts=1, base=0, sleep=lambda s: None))


class FakeProxy:
    """An HTTP proxy on 127.0.0.1 that answers itself: a plain http request with a small page naming the host it was
    asked for; a CONNECT with 403 (refused, as for the start check's probe). `refuse`: hosts answered 403; `down`:
    every connection closed at once (the VPN's tunnel is down: gluetun fails closed)."""

    def __init__(self):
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
            body = f"<html><head><title>Through the VPN</title></head><body><p>{host} through the vpn</p></body></html>"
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
    state = tmp_path / "podman"
    (state / "secrets").mkdir(parents=True)
    (state / "secrets" / "openvpn_user").write_text(SECRET_USER)
    (state / "secrets" / "openvpn_password").write_text(SECRET_PASSWORD)
    argv_log = tmp_path / "ssh-argv.log"
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setenv("FAKE_PODMAN_DIR", str(state))
    monkeypatch.setenv("FAKE_SSH_ARGV", str(argv_log))
    monkeypatch.setenv("FAKE_VPN_SAYS", "ok")
    monkeypatch.delenv("SCOUT_VPN_REGION", raising=False)
    proxy = FakeProxy()
    monkeypatch.setattr(vpn, "PROXY_PORT", proxy.port)
    monkeypatch.setattr(vpn, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(vpn, "UP_SECONDS", 3.0)
    cfg = tmp_path / "browsers.yaml"
    cfg.write_text(yaml.safe_dump({
        "hosts": {"browser-vm": {"kind": "ssh", "address": "vm", "user": "scout", "helper": "scout-browser"},
                  "local": {"kind": "local"}},
        "profiles": {"research": {"host": "browser-vm", "port": 9301},
                     "research-tor": {"host": "browser-vm", "port": 9302, "proxy": "socks5://127.0.0.1:9050"},
                     "research-vpn": {"host": "browser-vm", "port": 9303, "proxy": f"http://127.0.0.1:{proxy.port}"},
                     "local-research": {"host": "local", "port": 9311}},
        "search": {"profile": "research", "tor_profile": "research-tor", "vpn_profile": "research-vpn",
                   "local_profile": "local-research", "tor": "ask", "where": "vm"}}))
    monkeypatch.setenv("SCOUT_BROWSERS_FILE", str(cfg))
    monkeypatch.setitem(routes.ROUTES, "vpn", routes.real_vpn_route)      # the real route, on the fake VM
    v = SimpleNamespace(tmp=tmp_path, state=state, proxy=proxy, argv_log=argv_log, mp=monkeypatch)
    v.host = vpn.vpn_host()
    v.calls = lambda: [json.loads(line) for line in (state / "calls.log").read_text().splitlines()] \
        if (state / "calls.log").exists() else []
    v.ran = lambda verb: [c for c in v.calls() if c[0] == verb]
    v.container = lambda: json.loads((state / "containers" / vpn.NAME / "run.json").read_text())
    v.pulled = lambda: (state / "pulled.txt").read_text().split() if (state / "pulled.txt").exists() else []
    v.says = lambda mode: monkeypatch.setenv("FAKE_VPN_SAYS", mode)
    yield v
    proxy.close()


def no_secret_in(*texts: str) -> None:
    for t in texts:
        assert SECRET_PASSWORD not in t and SECRET_USER not in t and FAKE_EXIT not in t


def everything_written(v, rec: TaskRecord | None = None) -> str:
    """The command lines ssh was given, every file of the task folder, and the fake podman's own call log."""
    parts = [v.argv_log.read_text() if v.argv_log.exists() else "",
             (v.state / "calls.log").read_text() if (v.state / "calls.log").exists() else ""]
    if rec is not None:
        parts += [p.read_text(errors="replace") for p in rec.dir.rglob("*") if p.is_file()]
    return "\n".join(parts)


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


def test_the_container_publishes_only_the_proxy_on_the_vm_loopback_and_pins_the_image():
    args = vpn.run_args()
    assert vpn.IMAGE.startswith("docker.io/qmcgaw/gluetun@sha256:") and len(vpn.IMAGE.split("@sha256:")[1]) == 64
    assert args[-1] == vpn.IMAGE
    published = [args[i + 1] for i, a in enumerate(args) if a == "-p"]
    assert published == [f"127.0.0.1:{vpn.PROXY_PORT}:{vpn.CONTAINER_PORT}"]
    assert args[args.index("--cap-add") + 1] == "NET_ADMIN" and args.count("--cap-add") == 1     # no NET_RAW
    assert "--device" in args and "/dev/net/tun" in args
    assert [args[i + 1] for i, a in enumerate(args) if a == "--secret"] == list(vpn.SECRETS)
    env = [args[i + 1] for i, a in enumerate(args) if a == "-e"]
    assert "VPN_SERVICE_PROVIDER=private internet access" in env and "HTTPPROXY=on" in env
    assert not any(e.startswith(("OPENVPN_USER=", "OPENVPN_PASSWORD=")) for e in env)       # only by podman secret


def test_the_proxy_port_collides_with_nothing_scout_uses_on_the_vm():
    cfg = load_browser_config(ROOT / "config" / "browsers.yaml")
    ports = {p.port for p in cfg.profiles.values()}
    assert vpn.PROXY_PORT not in ports and vpn.PROXY_PORT != 9050
    assert not site_profiles.PORT_START <= vpn.PROXY_PORT < site_profiles.PORT_START + 1000
    assert not 6100 <= vpn.PROXY_PORT < 6200                           # the desktops' live views (scout-browser)
    assert vpn.CONTAINER_PORT not in (8000, 9999, 53)                  # gluetun's own servers stay unpublished


def test_the_research_vpn_profile_and_its_flags(monkeypatch):
    monkeypatch.setenv("SCOUT_WHERE", "vm")
    cfg = load_browser_config(ROOT / "config" / "browsers.yaml")
    p, tor = cfg.profile("research-vpn"), cfg.profile("research-tor")
    assert cfg.search.vpn_profile == "research-vpn" and cfg.search.vpn_profiles == ("research-vpn",)
    assert p.host.kind == "ssh" and p.host.name == tor.host.name
    assert p.proxy == f"http://127.0.0.1:{vpn.PROXY_PORT}" and p.timezone == "UTC"
    assert p.flags == tor.flags and any("host-resolver-rules" in f for f in p.flags) and "--disable-quic" in p.flags
    assert p.port not in {q.port for q in cfg.profiles.values() if q.name != p.name and q.host.name == p.host.name}
    rec = TaskRecord.create("q", routes=["vpn"])
    assert routes.browser_profile(cfg, rec) == ("research-vpn", "vpn")
    assert site_profiles.profile_route(cfg, "research-vpn") == "vpn"
    assert site_profiles.profile_route(cfg, "research-tor") == "tor"
    assert site_profiles.profile_route(cfg, "research") == "direct"
    from scout.browser.hosts import helper_start_args
    args = helper_start_args(p)
    assert args[args.index("--proxy") + 1] == p.proxy                  # the VM's browser uses the proxy directly


def test_in_local_mode_the_browser_takes_the_next_listed_route_and_the_vpn_keeps_its_host(monkeypatch):
    monkeypatch.setenv("SCOUT_WHERE", "local")
    cfg = load_browser_config(ROOT / "config" / "browsers.yaml")
    assert cfg.search.vpn_profile is None and cfg.search.vpn_profiles == ("research-vpn",)
    assert vpn.vpn_host(cfg).kind == "ssh"
    monkeypatch.setenv("SCOUT_BROWSERS_FILE", str(ROOT / "config" / "browsers.yaml"))
    rec = TaskRecord.create("q", routes=["vpn", "direct"])
    routes.choose(rec, {"vpn": None, "direct": None})
    assert rec.state["browser_route"] == "direct"


def test_the_region_setting(monkeypatch):
    base = vpn.config_label()
    assert not any(a.startswith("SERVER_REGIONS=") for a in vpn.run_args())
    assert "changes at every reconnect" in vpn.region_note()
    monkeypatch.setenv("SCOUT_VPN_REGION", "DE Frankfurt")
    assert "SERVER_REGIONS=DE Frankfurt" in vpn.run_args() and vpn.config_label() != base
    assert "DE Frankfurt" in vpn.region_note()
    for bad in ("x;rm -rf /", "$(id)", "a" * 60, "1abc", "DE,US"):
        monkeypatch.setenv("SCOUT_VPN_REGION", bad)
        with pytest.raises(vpn.VpnError, match="SCOUT_VPN_REGION") as e:
            vpn.run_args()
        assert "fix:" in str(e.value)


# -- ensure: the container on the VM -----------------------------------------------------------------------------------

def test_ensure_pulls_starts_and_then_leaves_a_healthy_current_container_alone(vm):
    notes: list[str] = []
    assert vm.pulled() == []
    assert vpn.ensure(vm.host, notes.append) == "pulled"
    assert vm.pulled() == [vpn.IMAGE]
    run = vm.container()
    assert run[run.index("--label") + 1] == f"{vpn.LABEL}={vpn.config_label()}"
    assert any("pulled in" in n for n in notes) and any("is up" in n for n in notes)
    before = len(vm.calls())
    assert vpn.ensure(vm.host, notes.append) == "current"
    after = vm.calls()[before:]
    assert not [c for c in after if c[0] in ("run", "pull", "rm")]                 # nothing started again
    no_secret_in(*notes, everything_written(vm))


def test_ensure_starts_a_missing_container_and_restarts_another_configuration_or_a_stopped_one(vm):
    (vm.state / "pulled.txt").write_text(vpn.IMAGE + "\n")
    assert vpn.ensure(vm.host, lambda t: None) == "started" and not vm.ran("pull")
    vm.mp.setenv("SCOUT_VPN_REGION", "UK London")                  # another configuration: removed and started again
    notes: list[str] = []
    assert vpn.ensure(vm.host, notes.append) == "restarted"
    assert "SERVER_REGIONS=UK London" in vm.container() and vm.ran("rm")
    assert any("older configuration" in n for n in notes)
    (vm.state / "containers" / vpn.NAME / "status").write_text("exited")          # stopped (e.g. the VM rebooted)
    assert vpn.ensure(vm.host, lambda t: None) == "restarted"
    assert vpn.state(vm.host).running


def test_ensure_waits_while_the_tunnel_comes_up(vm):
    (vm.state / "pulled.txt").write_text(vpn.IMAGE + "\n")
    vm.says("late")                                                 # healthy from the third check on
    assert vpn.ensure(vm.host, lambda t: None) == "started"
    vm.says("nohealth")                                             # no health check: gluetun's log line decides
    vpn.stop(vm.host)
    assert vpn.ensure(vm.host, lambda t: None) == "started" and vpn.state(vm.host, with_log=True).up


def test_ensure_cached_asks_the_vm_once_in_a_while(vm):
    vpn.ensure(vm.host, lambda t: None)
    n = len(vm.calls())
    assert vpn.ensure_cached(vm.host, lambda t: None) == "current" and len(vm.calls()) == n
    vm.mp.setattr(vpn, "FRESH_SECONDS", 0.0)
    vpn.ensure_cached(vm.host, lambda t: None)
    assert len(vm.calls()) > n


def test_clients_opened_at_once_start_the_container_once(vm):
    (vm.state / "pulled.txt").write_text(vpn.IMAGE + "\n")
    errors: list = []

    def opener():
        try:
            vpn.ensure_cached(vm.host, lambda t: None)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=opener) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert errors == [] and len(vm.ran("run")) == 1


def test_a_log_whose_last_word_is_a_reconnect_is_not_up():
    st = vpn.State(status="running", health="none", label=vpn.config_label(),
                   log=["x Initialization Sequence Completed", "x [healthcheck] program has been unhealthy for 6s: "
                        "restarting VPN"])
    assert not st.up and st.current
    st.log.append("x Initialization Sequence Completed")
    assert st.up
    assert not vpn.State(status="exited", health="healthy").up


def test_missing_secrets_name_the_stdin_command_and_nothing_is_started(vm):
    (vm.state / "secrets" / "openvpn_password").unlink()
    with pytest.raises(vpn.VpnError) as e:
        vpn.ensure(vm.host, lambda t: None)
    msg = str(e.value)
    assert "no podman secret openvpn_password" in msg and "openvpn_user" not in msg.split("fix:")[0]
    assert 'read -rs P && printf %s "$P" | ssh -- scout@vm podman secret create openvpn_password -' in msg
    assert not vm.ran("run") and not vm.ran("pull")
    no_secret_in(msg, everything_written(vm))


@pytest.mark.parametrize("mode, says", [
    ("auth", "AUTH_FAILED"),
    ("notun", "TUN device"),
    ("region", "no region by the name"),
    ("slow", "did not come up within"),
])
def test_a_failure_gives_its_cause_and_fix_and_never_a_secret_or_an_address(vm, mode, says):
    vm.says(mode)
    with pytest.raises(vpn.VpnError) as e:
        vpn.ensure(vm.host, lambda t: None)
    msg = str(e.value)
    assert says in msg and "fix:" in msg
    if mode == "auth":
        assert "openvpn_user and openvpn_password" in msg
    no_secret_in(msg, everything_written(vm))


def test_a_pull_that_fails_says_why(vm):
    vm.mp.setenv("FAKE_PODMAN_PULL_FAIL", "Error: initializing source docker://qmcgaw/gluetun: pinging container "
                                         "registry registry-1.docker.io: dial tcp 198.51.100.4:443: i/o timeout")
    with pytest.raises(vpn.VpnError, match="could not download the gluetun image") as e:
        vpn.ensure(vm.host, lambda t: None)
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
    vpn.ensure(vm.host, lambda t: None)
    with vpn.proxy_url(vm.host) as url:
        assert url.startswith("http://127.0.0.1:")
    lines = [line.split("\x1f") for line in vm.argv_log.read_text().splitlines()
             if line.startswith("-o")]                     # an ssh call's first line (a script's lines follow it)
    assert lines
    for argv in lines:
        assert argv[:len(hosts.SSH_OPTS)] == hosts.SSH_OPTS and argv[argv.index("--") + 1] == "scout@vm"
    tunnels = [a for a in lines if "-L" in a]
    assert tunnels and all(a[a.index("-L") + 1].endswith(f":127.0.0.1:{vpn.PROXY_PORT}")
                           and a[a.index("-L") + 1].startswith("127.0.0.1:") for a in tunnels)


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
        assert r.status_code == 200 and "papers.example through the vpn" in r.text
        assert c.get("http://no-such-host.invalid/y").status_code == 200    # resolved behind the proxy, not here
    assert vm.proxy.seen == [("GET", "papers.example"), ("GET", "no-such-host.invalid")]
    assert len(spy) == 1 and spy[0].startswith("http://127.0.0.1:")         # one transport, the proxy's: no direct
    assert vm.ran("run")                                                    # the route started the container


def test_an_https_request_is_a_connect_that_carries_the_host_name(vm, spy):
    with net.http_client(["vpn"], **FAST) as c:
        with pytest.raises(httpx.ProxyError):
            c.get("https://secret-site.invalid/")
    assert ("CONNECT", "secret-site.invalid:443") in vm.proxy.seen


def test_a_host_refused_on_the_vpn_moves_to_the_next_listed_route(vm, spy):
    vm.proxy.refuse.add("blocks-vpn.example")
    v = routes.Verdicts()
    with net.http_client(["vpn", "direct"], verdicts=v, **FAST) as c:
        assert c.get("http://blocks-vpn.example/a").json() == {"route": "direct"}
        assert "through the vpn" in c.get("http://fine.example/").text
    assert v.bad("blocks-vpn.example", "vpn") and not v.bad("fine.example", "vpn")
    assert ("GET", "blocks-vpn.example") in vm.proxy.seen


def test_with_the_tunnel_down_requests_fail_and_go_only_to_a_listed_route(vm, spy):
    vpn.ensure(vm.host, lambda t: None)
    vm.proxy.down = True
    with net.http_client(["vpn"], **FAST) as c:
        with pytest.raises(httpx.TransportError):
            c.get("http://down.example/")
    assert spy == [spy[0]] and spy[0] is not None                         # never a direct transport
    v = routes.Verdicts()
    with net.http_client(["vpn", "direct"], verdicts=v, **FAST) as c:
        assert c.get("http://down.example/").json() == {"route": "direct"}
    assert v.bad("down.example", "vpn")


def test_vpn_then_tor_goes_to_tor_and_never_direct(vm, monkeypatch):
    seen = []

    @contextmanager
    def fake_tor():
        yield "socks5://127.0.0.1:1"
    monkeypatch.setattr(net, "tor_proxy_url", fake_tor)

    def inner(proxy):
        route = "tor" if proxy and proxy.startswith("socks5") else "vpn" if proxy else "direct"

        def handler(request):
            seen.append(route)
            if route == "vpn":
                raise httpx.ConnectError("the tunnel is down")
            return httpx.Response(200, json={"route": route})
        return httpx.MockTransport(handler)
    monkeypatch.setattr(net, "_inner", inner)
    with net.http_client(["vpn", "tor"], **FAST) as c:
        assert c.get("http://x.example/").json() == {"route": "tor"}
    assert seen == ["vpn", "tor"]


# -- the start check and the run -------------------------------------------------------------------------------------

def test_the_start_check_ensures_the_container_and_asks_the_proxy_one_connect(vm):
    rec = TaskRecord.create("q", routes=["vpn"])
    notes: list = []
    vm.mp.setattr(vpn, "_say", notes.append)
    vm.mp.setattr(vpn, "_said", vpn._Once())
    assert routes.real_start_check(rec) == {"vpn": None}
    assert rec.state["browser_route"] == "vpn" and rec.tor is False
    assert vm.proxy.seen == [("CONNECT", vpn.PROBE_TARGET)]                 # its own loopback: no third-party site
    assert any("changes at every reconnect" in n for n in notes)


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


def record(listed, **state) -> TaskRecord:
    rec = TaskRecord.create("Find papers on hydrogen.", routes=listed)
    rec.state.update(state)
    return rec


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
    assert got[0].names == ["vpn", "direct"] and got[0].verdicts.unavailable("vpn")
    assert any("vpn route is not used in this run" in n for n in notes)
    no_secret_in(everything_written(vm, rec))


def test_vpn_then_tor_goes_to_tor_when_the_vpn_fails(vm, monkeypatch):
    monkeypatch.setattr(routes, "start_check", routes.real_start_check)
    monkeypatch.setitem(routes.ROUTES, "tor", replace(routes.ROUTES["tor"], check=lambda: None))
    vm.says("region")
    rec = scout.agent.Scout(record(["vpn", "tor"]), llm=FakeLLM([[call("finish", report="done")]]),
                            client_factory=lambda r: mock_client(), verify=False).run()
    assert rec.status == "done" and rec.state["browser_route"] == "tor" and rec.tor is True


def test_a_whole_run_on_the_vpn_fetches_through_its_proxy_and_records_no_secret(vm, monkeypatch, spy):
    monkeypatch.setattr(routes, "start_check", routes.real_start_check)
    llm = FakeLLM([[call("fetch_page", url="http://papers.example/hydrogen")], [call("finish", report="done")]])
    rec = scout.agent.Scout(record(["vpn"]), llm=llm, verify=False).run()
    assert rec.status == "done" and rec.state["browser_route"] == "vpn"
    assert ("GET", "papers.example") in vm.proxy.seen and None not in spy
    step = next(s for s in rec.steps if s.tool == "fetch_page")
    assert step.ok and "through the vpn" in step.summary
    no_secret_in(everything_written(vm, rec))


# -- the browser on the vpn route ------------------------------------------------------------------------------------

def test_the_browser_on_the_vpn_route_starts_only_after_the_container_is_ensured(vm, monkeypatch):
    asked = []
    monkeypatch.setattr(vpn, "ensure_cached", lambda host, notify=None: asked.append(host.target) or "current")
    s = scout.agent.Scout(record(["vpn"], browser_route="vpn"), llm=FakeLLM([]), client_factory=mock_client)
    started = []
    monkeypatch.setattr(scout.agent, "BrowserRunner", lambda profile, setup=None: started.append(
        (profile, list(asked))) or SimpleNamespace(add_guard=lambda g: None))
    s.browser
    assert started == [("research-vpn", ["scout@vm"])]


def test_a_vpn_that_cannot_be_ensured_refuses_the_browser_never_another_route(vm, monkeypatch):
    vm.says("auth")
    s = scout.agent.Scout(record(["vpn", "direct"], browser_route="vpn"), llm=FakeLLM([]),
                          client_factory=mock_client)
    monkeypatch.setattr(scout.agent, "BrowserRunner", lambda *a, **k: pytest.fail("a browser was started"))
    with pytest.raises(ValueError, match="vpn route cannot be used.*AUTH_FAILED"):
        s.browser


def test_web_search_on_the_vpn_route_uses_the_vpn_profile(vm):
    asked = []

    async def search(query, **kw):
        asked.append(kw)
        return SimpleNamespace(results=[], tor=False, needs_human=False, live_view=None)
    s = scout.agent.Scout(record(["vpn"], browser_route="vpn"), llm=FakeLLM([]), client_factory=mock_client,
                          web_search_fn=search)
    out = s._web_search({"query": "q"})
    assert "error" not in out and asked[0]["profile"] == "research-vpn" and asked[0]["tor"] is False


def test_a_vpn_task_never_moves_to_a_site_profile_of_another_route(vm):
    cfg = load_browser_config()
    direct = site_profiles.SiteProfile(name="bank", sites=("bank.example",), base="research", port=9400)
    cfg2 = site_profiles.merge(cfg, {"bank": direct}, source=vm.tmp / "sp.yaml")
    m = site_profiles.move_for(cfg2, "https://bank.example/login", current="research-vpn", tor="vpn")
    assert m is not None and m.to is None and m.gate == "site-profile-tor" and "through the VPN" not in m.why
    assert "goes directly" in m.why and "route is vpn" in m.why
    mine = site_profiles.SiteProfile(name="bank-vpn", sites=("bank.example",), base="research-vpn", port=9401)
    cfg3 = site_profiles.merge(cfg, {"bank": direct, "bank-vpn": mine}, source=vm.tmp / "sp.yaml")
    assert site_profiles.move_for(cfg3, "https://bank.example/", current="research-vpn", tor="vpn").to == "bank-vpn"
    assert site_profiles.move_for(cfg3, "https://bank.example/", current="research", tor=False).to == "bank"
    assert site_profiles.slot_problem(cfg3, "bank", "vpn") and not site_profiles.slot_problem(cfg3, "bank-vpn", "vpn")
    assert not site_profiles.slot_problem(cfg3, "bank", False)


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


def test_the_vpn_probe_passes_on_a_running_container_and_names_each_failure(doctor_vm):
    vpn.ensure(doctor_vm.host, lambda t: None)
    r = vpn_probe(doctor.Context(routes=["vpn"]))
    assert r.status == "OK" and "no secret was read" in r.detail
    doctor_vm.says("auth")
    r = vpn_probe(doctor.Context(routes=["vpn"]))
    assert r.status == "FAIL" and "AUTH_FAILED" in r.detail and "openvpn_password" in r.fix
    no_secret_in(r.detail, r.fix)
    doctor_vm.says("ok")
    doctor_vm.proxy.down = True
    r = vpn_probe(doctor.Context(routes=["vpn"]))
    assert r.status == "FAIL" and "does not answer through the tunnel" in r.detail
    (doctor_vm.state / "secrets" / "openvpn_user").unlink()
    r = vpn_probe(doctor.Context(routes=["vpn"]))
    assert r.status == "FAIL" and "podman secret create openvpn_user -" in r.fix
    no_secret_in(r.detail, r.fix, everything_written(doctor_vm))


def test_doctor_task_reads_the_task_s_routes(monkeypatch):
    import scout.cli
    seen = []
    monkeypatch.setattr(doctor, "run", lambda c: seen.append(c) or [])
    rec = TaskRecord.create("q", routes=["vpn", "direct"])
    assert scout.cli.main(["doctor", "--task", rec.id]) == 0
    assert seen[0].routes == ["vpn", "direct"]
