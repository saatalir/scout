"""V2 N9: environment drift. `scout doctor`'s probes, the causes read from error texts, the alternates the user lists,
and the startup subset of `run` and `resume`. Everything is faked on this machine: a model server on 127.0.0.1, a
closed port, tests/fake_ssh.py scripted to fail as OpenSSH does, the VM helper run locally, a fake tailscale and a
fake SOCKS server. For every case: the cause and the exact fix are named, and nothing unsafe is done automatically
(no host key accepted, no model switched, no Tor choice changed, .env and known_hosts untouched)."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

import scout.cli
from scout import doctor, startup, strata_info, vault
from scout.task import TaskRecord

ROOT = Path(__file__).resolve().parent.parent
HELPER = ROOT / "deploy" / "browser-vm" / "scout-browser"
KEY = "sk-n9-secret-key-777"


# -- fakes ------------------------------------------------------------------------------------------------------

class ModelServer:
    """An OpenAI-compatible server on 127.0.0.1: /v1/models lists `models` (or answers `status`), /props and /health
    give a fingerprint, chat answers "ready" (or `chat_status` with `chat_error`)."""

    def __init__(self, models=("the-model",), status=200, echo_key=False, chat_status=200, chat_error="",
                 props=None):
        self.models, self.status, self.echo_key = list(models), status, echo_key
        self.chat_status, self.chat_error, self.props = chat_status, chat_error, props
        self.hits: list[str] = []
        server = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                server.hits.append(self.path)
                if self.path.endswith("/v1/models"):
                    if server.status != 200:
                        msg = f"Incorrect API key provided: {KEY}" if server.echo_key else "refused"
                        return self.send(server.status, {"error": {"message": msg}})
                    return self.send(200, {"object": "list", "data": [{"id": m, "object": "model"}
                                                                      for m in server.models]})
                if self.path in ("/props", "/health") and server.props is not None:
                    return self.send(200, server.props.get(self.path, {}))
                return self.send(404, {"error": {"message": "Not Found"}})

            def do_POST(self):
                server.hits.append(self.path)
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if server.chat_status != 200:
                    return self.send(server.chat_status, {"error": {"message": server.chat_error}})
                return self.send(200, {"id": "x", "object": "chat.completion", "created": 0, "model": server.models[0],
                                       "choices": [{"index": 0, "finish_reason": "stop",
                                                    "message": {"role": "assistant", "content": "ready"}}],
                                       "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def servers():
    made = []

    def make(**kw):
        made.append(ModelServer(**kw))
        return made[-1]
    yield make
    for s in made:
        s.close()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Every setting the probes read, set (so a developer's .env cannot fill one in), and a fake VM: ssh runs
    locally (tests/fake_ssh.py), the helper is the repository's, no tailscale, no other command places."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "ssh").symlink_to(ROOT / "tests" / "fake_ssh.py")
    helper = bindir / "scout-browser"
    helper.write_text(f"#!/bin/sh\nexec {sys.executable} {HELPER} \"$@\"\n")
    helper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.setattr(doctor, "COMMAND_PLACES", {})
    key = tmp_path / "scout_key"
    key.write_text("not a real key\n")
    (tmp_path / "scout_key.pub").write_text("ssh-ed25519 AAAAC3NzaN9TestPublicKey scout-test\n")
    log = tmp_path / "ssh.log"
    values = {
        "STRATA_BASE_URL": f"http://127.0.0.1:{closed_port()}/v1", "STRATA_API_KEY": KEY, "STRATA_MODEL": "the-model",
        "STRATA_BASE_URL_ALTERNATES": "", "STRATA_VERSION": "", "SCOUT_ROUTER": "direct",
        "LITELLM_BASE_URL": "http://127.0.0.1:1/v1", "LITELLM_API_KEY": "sk-proxy", "SCOUT_REQUEST_TIMEOUT": "30",
        "SCOUT_VISION_COORDS": "grid", "SCOUT_VM_HOST": "vm-a", "SCOUT_VM_HOST_ALTERNATES": "", "SCOUT_WHERE": "vm",
        "SCOUT_TOR": "ask", "SCOUT_PODMAN": str(tmp_path / "no-podman"), "FAKE_SSH_SAY": "",
        "FAKE_SSH_LOG": str(log), "SCOUT_BROWSER_HOME": str(tmp_path / "vm-home")}
    for k, v in values.items():
        monkeypatch.setenv(k, v)
    socks = closed_port()
    cfg = tmp_path / "browsers.yaml"
    cfg.write_text(yaml.safe_dump({
        "hosts": {"browser-vm": {"kind": "ssh", "address": "${SCOUT_VM_HOST:-vm-a}", "user": "scout",
                                 "identity_file": str(key), "helper": str(helper)},
                  "local": {"kind": "local"}},
        "profiles": {"research": {"host": "browser-vm", "port": 9301},
                     "research-tor": {"host": "browser-vm", "port": 9302, "proxy": f"socks5://127.0.0.1:{socks}"},
                     "local-research": {"host": "local", "port": closed_port(), "browser": "chromium"}},
        "search": {"profile": "research", "tor_profile": "research-tor", "local_profile": "local-research",
                   "tor": "${SCOUT_TOR:-ask}", "where": "${SCOUT_WHERE:-vm}"}}))
    monkeypatch.setenv("SCOUT_BROWSERS_FILE", str(cfg))

    class Env:
        pass
    e = Env()
    e.tmp, e.bin, e.helper, e.key, e.log, e.socks, e.mp = tmp_path, bindir, helper, key, log, socks, monkeypatch
    e.ssh_calls = lambda: log.read_text().split() if log.exists() else []
    return e


def ctx(**kw) -> doctor.Context:
    """No real name lookups: every vm-* name resolves to loopback unless a test says otherwise."""
    kw.setdefault("resolve", lambda name: "127.0.0.1")
    kw.setdefault("http_seconds", 5.0)
    return doctor.Context(**kw)


LEFT_OVER = re.compile(r"\{[a-z_]+\}")


def results(c: doctor.Context | None = None) -> dict[str, doctor.Result]:
    out = {p.name: r for p, r in doctor.run(c or ctx())}
    for name, r in out.items():                  # every template field a cause uses is filled in by its probe
        assert not LEFT_OVER.search(r.detail + r.fix), (name, r)
        assert "the probe itself failed" not in r.detail, (name, r)
    return out


def text(r: doctor.Result) -> str:
    return f"{r.detail} {r.fix}"


# -- the tables ---------------------------------------------------------------------------------------------------

def test_the_probe_table_is_well_formed():
    names = [p.name for p in doctor.PROBES]
    assert len(names) == len(set(names))
    for i, p in enumerate(doctor.PROBES):
        assert p.needs and callable(p.check) and p.startup in ("", "stop", "note")
        assert all(a in names[:i] for a in p.after), f"{p.name} comes after a probe that is not before it"
        if p.startup:
            assert all(next(q for q in doctor.PROBES if q.name == a).startup for a in p.after)
    for wanted in ("model-server", "api-key", "model", "strata-pin", "vm-name", "vm-ssh", "vm-helper", "desktop",
                   "tor", "local-browser", "tailscale", "scout-home", "vault"):
        assert wanted in names


@pytest.mark.parametrize("cause", doctor.CAUSES, ids=lambda c: c.name)
def test_every_cause_recognises_its_example_and_is_not_hidden(cause):
    for kind in cause.kinds:
        hint = doctor.explain(cause.example, kind)
        assert hint is not None and hint.name == cause.name, f"{cause.name} is hidden under {kind} by {hint}"
        assert hint.cause and hint.fix


@pytest.mark.parametrize("text, kind, name", [
    ("ssh: connect to host vm port 22: Connection refused", "ssh", "refused"),
    ("httpcore.ConnectError: [Errno 111] Connection refused", "http", "refused"),
    ("[Errno -2] Name or service not known", "dns", "dns"),
    ("ssh: connect to host vm port 22: Network is unreachable", "ssh", "no-route"),
    ("Host key verification failed.", "ssh", "host-key-unknown"),
    ("Error code: 404 - {'error': {'message': 'model qwen-x is not loaded'}}", "http", "model-not-loaded"),
    ("Logged out.", "tailscale", "tailscale-logged-out"),
    ("100.64.0.2 vm someone@ linux offline, last seen 2d ago", "tailscale-peer", "tailscale-peer-offline"),
    ("100.64.0.2 vm someone@ linux active; direct", "tailscale-peer", None),
    ("everything is fine", "ssh", None),
])
def test_causes_are_read_from_error_texts(text, kind, name):
    hint = doctor.explain(text, kind, host="vm", var="SCOUT_VM_HOST", what="sshd", where="vm port 22")
    assert (hint.name if hint else None) == name


def test_a_new_cause_is_one_entry(monkeypatch):
    extra = doctor.Cause("quota", r"quota exceeded", ("http",), "the server's quota for {what} is used up",
                         "wait, or raise it", "Error: quota exceeded")
    monkeypatch.setattr(doctor, "CAUSES", doctor.CAUSES + (extra,))
    assert doctor.explain("Error: quota exceeded", "http", what="Strata").cause == "the server's quota for Strata is used up"


# -- the model server ----------------------------------------------------------------------------------------------

def test_a_closed_port_names_the_cause_and_the_variable(env):
    t0 = time.monotonic()
    r = results()
    assert r["model-server"].status == "FAIL"
    assert "nothing listens" in r["model-server"].detail and "STRATA_BASE_URL" in r["model-server"].fix
    assert r["api-key"].status == r["model"].status == r["answer-budget"].status == "SKIP"
    assert time.monotonic() - t0 < 15                       # short timeouts: seconds, not minutes


def test_another_model_served_is_used_for_the_run_with_the_setting_and_the_measured_note(env, servers, monkeypatch,
                                                                                          tmp_path):
    """V2 N10 (was: never taken): the run uses the model the server serves, says why and the setting that keeps
    it, and says which model the gates were measured on; .env is not written, only this process's environment."""
    s = servers(models=("other-model",))
    monkeypatch.setenv("STRATA_BASE_URL", s.url)
    pin = tmp_path / "pin.json"
    strata_info.save_pin({"model": "the-model"}, "phase 3", pin)
    monkeypatch.setattr(strata_info, "PIN", pin)
    r = results()
    assert r["model-server"].status == "OK" and r["api-key"].status == "OK"
    m = r["model"]
    assert m.status == "WARN" and m.use == {"STRATA_MODEL": "other-model"}
    assert "STRATA_MODEL=the-model is not served" in m.detail and "this run uses other-model" in m.detail
    assert "only model" in m.detail and "STRATA_MODEL=other-model" in m.fix
    assert "measured on the-model (phase 3), running other-model" in m.detail.lower()
    report = doctor.startup(ctx())                          # the run starts, on the model served
    assert report.problem is None and os.environ["STRATA_MODEL"] == "other-model"
    assert any("STRATA_MODEL=other-model" in n and ".env is unchanged" in n for n in report.notes)


def test_a_401_names_the_key_variable_and_never_shows_the_key(env, servers, monkeypatch):
    s = servers(status=401, echo_key=True)
    monkeypatch.setenv("STRATA_BASE_URL", s.url)
    r = results()
    assert r["model-server"].status == "OK"
    assert r["api-key"].status == "FAIL" and "STRATA_API_KEY" in r["api-key"].fix
    out = json.dumps(doctor.as_json(list(zip(doctor.PROBES, r.values()))))
    assert KEY not in out and "[key removed]" in out
    assert doctor.startup(ctx()).problem.count("STRATA_API_KEY") >= 1


def test_the_model_server_and_the_pin_pass(env, servers, monkeypatch, tmp_path):
    props = {"/props": {"model_alias": "the-model", "total_slots": 1, "default_generation_settings": {"n_ctx": 4096}},
             "/health": {"service": "strata"}}
    s = servers(props=props)
    monkeypatch.setenv("STRATA_BASE_URL", s.url)
    fp = strata_info.fingerprint(s.url, KEY)
    pin = tmp_path / "pin.json"
    monkeypatch.setattr(strata_info, "PIN", pin)
    strata_info.save_pin(fp, "g", pin)
    r = results()
    assert [r[n].status for n in ("settings", "model-server", "api-key", "model", "answer-budget", "strata-pin")] == \
        ["OK"] * 6
    strata_info.save_pin({**fp, "n_ctx": 1048576, "slots": 4, "template_sha256": "abc"}, "g", pin, model="the-model")
    pin_r = results()["strata-pin"]
    assert pin_r.status == "WARN"                                 # a run works; a note, never a gate
    assert "n_ctx" in pin_r.detail and "slots" in pin_r.detail
    assert "template_sha256" in pin_r.detail and "evals.run" in pin_r.fix and "never a gate" in pin_r.detail


def test_a_model_that_is_not_loaded_fails_the_answer_probe_with_its_cause(env, servers, monkeypatch):
    s = servers(chat_status=404, chat_error="model the-model is not loaded")
    monkeypatch.setenv("STRATA_BASE_URL", s.url)
    r = results()["answer-budget"]
    assert r.status == "FAIL" and "another model is loaded" in r.detail and "STRATA_MODEL" in r.fix


def test_the_alternates_are_tried_in_order_and_the_first_that_passes_is_used(env, servers, monkeypatch):
    wrong, good, later = servers(models=("other",)), servers(), servers()
    dead = f"http://127.0.0.1:{closed_port()}/v1"
    monkeypatch.setenv("STRATA_BASE_URL_ALTERNATES", f"{dead}, -oops, {wrong.url},{good.url},{later.url}")
    c = ctx()
    r = results(c)["model-server"]
    assert r.status == "WARN" and r.use == {"STRATA_BASE_URL": good.url}
    assert good.url in r.detail and "-oops" in r.detail and f"STRATA_BASE_URL={good.url}" in r.fix
    assert [u for u, _ in doctor.model(c).tried][1:] == [dead, wrong.url, good.url]
    assert later.hits == []                                       # the first that passes; none after it
    report = doctor.startup(ctx())
    assert report.problem is None and os.environ["STRATA_BASE_URL"] == good.url
    assert any(f"STRATA_BASE_URL={good.url}" in n and ".env is unchanged" in n for n in report.notes)


def test_an_alternate_serving_another_model_is_used_when_none_serves_strata_model(env, servers, monkeypatch):
    """V2 N10 (was: the run does not start): the alternate answers with another model; it is used, with the model
    it serves, both for this run only."""
    wrong = servers(models=("other",))
    monkeypatch.setenv("STRATA_BASE_URL_ALTERNATES", wrong.url)
    primary = os.environ["STRATA_BASE_URL"]
    r = results()
    ms = r["model-server"]
    assert ms.status == "WARN" and wrong.url in ms.detail and ms.use == {"STRATA_BASE_URL": wrong.url}
    assert primary in ms.detail and "serves other" in ms.detail
    assert r["model"].status == "WARN" and r["model"].use == {"STRATA_MODEL": "other"}
    report = doctor.startup(ctx())
    assert report.problem is None
    assert os.environ["STRATA_BASE_URL"] == wrong.url and os.environ["STRATA_MODEL"] == "other"


def test_no_alternate_answering_reports_each_and_the_run_does_not_start(env, servers, monkeypatch):
    empty = servers(models=())
    monkeypatch.setenv("STRATA_BASE_URL_ALTERNATES", empty.url)
    primary = os.environ["STRATA_BASE_URL"]
    r = results()
    ms = r["model-server"]                                        # the one that answered, named, and not used
    assert ms.status == "WARN" and empty.url in ms.detail and "not used" in ms.detail and not ms.use
    assert r["model"].status == "FAIL" and "lists no models" in r["model"].detail
    assert doctor.startup(ctx()).problem
    assert os.environ["STRATA_BASE_URL"] == primary


def test_alternates_do_not_apply_through_litellm(env, monkeypatch):
    monkeypatch.setenv("SCOUT_ROUTER", "litellm")
    monkeypatch.setenv("STRATA_BASE_URL_ALTERNATES", "http://127.0.0.1:2/v1")
    r = results()["model-server"]
    assert r.status == "FAIL" and "LITELLM_BASE_URL" in r.fix and "direct only" in r.detail


def test_a_bad_setting_names_its_variable(env, monkeypatch):
    monkeypatch.setenv("SCOUT_ROUTER", "sideways")
    r = results()
    assert r["settings"].status == "FAIL" and "SCOUT_ROUTER" in r["settings"].fix
    assert r["model-server"].status == "SKIP"


# -- the browser host ----------------------------------------------------------------------------------------------

def test_the_browser_host_passes_with_the_repositorys_helper(env):
    r = results()
    assert r["browser-config"].status == "OK"
    assert r["vm-name"].status == "OK" and r["vm-ssh"].status == "OK"
    assert r["vm-helper"].status == "OK" and "matches" in r["vm-helper"].detail
    assert r["desktop"].status == "WARN" and "podman" in r["desktop"].detail and "setup.sh" in r["desktop"].fix
    assert env.ssh_calls() == ["scout@vm-a"]


def test_the_desktop_image_is_checked_without_starting_anything(env, monkeypatch):
    podman = env.bin / "podman"
    podman.write_text(f"#!/bin/sh\nexec {sys.executable} {ROOT / 'tests' / 'fake_podman.py'} \"$@\"\n")
    podman.chmod(0o755)
    state = env.tmp / "podman"
    state.mkdir()
    monkeypatch.setenv("FAKE_PODMAN_DIR", str(state))
    monkeypatch.setenv("SCOUT_PODMAN", str(podman))
    r = results()["desktop"]
    assert r.status == "WARN" and "image is missing" in r.detail and "built on first use" in r.detail
    assert "without sudo" in r.fix
    (state / "image").touch()                       # V2 C4: an image without deploy/desktop/'s label: built on use
    r = results()["desktop"]
    assert r.status == "WARN" and "built on first use" in r.detail
    from scout import desktop
    (state / "image").write_text(desktop.image_hash())
    r = results()["desktop"]
    assert r.status == "OK" and "match deploy/desktop/" in r.detail and not (state / "containers").exists()
    assert not (state / "builds.log").exists()     # the doctor never builds


def known_hosts_with_a_key(env) -> tuple[Path, str]:
    keygen = shutil.which("ssh-keygen")
    if not keygen:
        pytest.skip("no ssh-keygen here")
    k = env.tmp / "hostkey"
    subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(k)], check=True)
    kh = env.tmp / "known_hosts"
    kh.write_text("vm-a " + (env.tmp / "hostkey.pub").read_text().split(" ", 2)[0] + " "
                  + (env.tmp / "hostkey.pub").read_text().split()[1] + "\n")
    fp = subprocess.run([keygen, "-lf", str(k) + ".pub"], capture_output=True, text=True).stdout.split()[1]
    return kh, fp


def test_a_changed_host_key_shows_both_fingerprints_and_is_never_accepted(env, servers, monkeypatch):
    kh, expected = known_hosts_with_a_key(env)
    before = kh.read_bytes()
    presented = "SHA256:PresentedByTheNewHost0000000000000000000000"
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=hostkey-changed")
    monkeypatch.setenv("FAKE_SSH_PRESENTED", presented)
    monkeypatch.setenv("FAKE_SSH_KNOWN_HOSTS", str(kh))
    monkeypatch.setenv("SCOUT_VM_HOST_ALTERNATES", "vm-b")         # would work, and is never tried
    r = results()
    s = r["vm-ssh"]
    assert s.status == "FAIL" and expected in s.detail and presented in s.detail
    assert f"ssh-keygen -R vm-a -f {kh}" in s.fix and "never accepts" in s.fix and "console" in s.fix
    assert "No alternate is tried" in s.detail and not s.use
    assert env.ssh_calls() == ["scout@vm-a"]
    assert kh.read_bytes() == before                              # known_hosts untouched
    assert r["vm-helper"].status == "SKIP" and r["desktop"].status == "SKIP"
    monkeypatch.setenv("STRATA_BASE_URL", servers().url)
    report = doctor.startup(ctx())
    assert report.problem is None and any("vm-ssh" in n and presented in n for n in report.notes)
    assert os.environ["SCOUT_VM_HOST"] == "vm-a"


def test_a_changed_host_key_without_ssh_keygen_says_why_the_expected_one_is_not_shown(env, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=hostkey-changed")
    monkeypatch.setenv("FAKE_SSH_PRESENTED", "SHA256:New")
    which = lambda n: None if n == "ssh-keygen" else doctor.find_command(n)   # noqa: E731
    s = results(ctx(which=which))["vm-ssh"]
    assert s.status == "FAIL" and "no ssh-keygen command" in s.detail and "SHA256:New" in s.detail


def test_a_changed_host_key_on_an_alternate_stops_too(env, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=refused,vm-b=hostkey-changed")
    monkeypatch.setenv("SCOUT_VM_HOST_ALTERNATES", "vm-b,vm-c")
    s = results()["vm-ssh"]
    assert s.status == "FAIL" and "SCOUT_VM_HOST=vm-b" in s.detail and not s.use
    assert env.ssh_calls() == ["scout@vm-a", "scout@vm-b"]


def test_an_unknown_host_key_says_how_to_check_it(env, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=hostkey-unknown")
    s = results()["vm-ssh"]
    assert s.status == "FAIL" and "known_hosts holds no key" in s.detail
    assert "ssh-keyscan -t ed25519 -- vm-a" in s.fix and f"-i {env.key}" in s.fix and "scout@vm-a true" in s.fix


def test_a_key_that_is_not_authorized_shows_the_public_key_and_the_command(env, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=publickey")
    s = results()["vm-ssh"]
    assert s.status == "FAIL" and str(env.key) in s.detail and "authorized_keys" in s.detail
    assert "ssh-ed25519 AAAAC3NzaN9TestPublicKey scout-test" in s.fix
    assert "sudo -u scout sh -c 'umask 077; mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys'" in s.fix


def test_a_public_key_file_that_is_missing_is_named_with_the_command_that_prints_it(env, monkeypatch):
    (env.tmp / "scout_key.pub").unlink()
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=publickey")
    s = results()["vm-ssh"]
    assert f"ssh-keygen -y -f {env.key}" in s.fix


def test_a_helper_of_another_version_names_the_setup_command(env):
    other = env.tmp / "old-helper"
    other.write_text(HELPER.read_text() + "\n# an older or newer copy\n")
    env.helper.write_text(f"#!/bin/sh\nexec {sys.executable} {other} \"$@\"\n")
    h = results()["vm-helper"]
    assert h.status == "WARN" and "differs from deploy/browser-vm/scout-browser" in h.detail
    assert "setup.sh" in h.fix and "vm-a" in h.fix


def test_a_helper_without_the_version_command_is_older(env):
    old = env.tmp / "older"
    old.write_text("import sys\nsys.stderr.write(\"scout-browser: error: argument cmd: invalid choice: 'version'\\n\")"
                   "\nsys.exit(2)\n")
    env.helper.write_text(f"#!/bin/sh\nexec {sys.executable} {old} \"$@\"\n")
    r = results()
    assert r["vm-ssh"].status == "OK"
    assert r["vm-helper"].status == "WARN" and "older" in r["vm-helper"].detail and "setup.sh" in r["vm-helper"].fix
    assert r["desktop"].status == "SKIP"


def test_a_missing_helper_fails_with_the_setup_command(env):
    env.helper.unlink()
    r = results()
    assert r["vm-ssh"].status == "OK"
    assert r["vm-helper"].status == "FAIL" and "no helper at" in r["vm-helper"].detail
    assert "setup.sh" in r["vm-helper"].fix


def test_a_name_that_does_not_resolve_names_the_variable(env, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=unresolved")

    def no(name):
        raise socket.gaierror(8, "nodename nor servname provided, or not known")
    r = results(ctx(resolve=no))
    assert r["vm-name"].status == "FAIL" and "does not resolve" in r["vm-name"].detail
    assert "SCOUT_VM_HOST" in r["vm-name"].fix and "SCOUT_VM_HOST" in r["vm-ssh"].fix


def test_a_name_ssh_reaches_through_its_own_config_is_a_warning(env):
    def no(name):
        raise socket.gaierror(8, "nodename nor servname provided, or not known")
    r = results(ctx(resolve=no))
    assert r["vm-name"].status == "WARN" and r["vm-ssh"].status == "OK"


def test_the_vm_alternates_are_tried_in_order_and_the_first_that_passes_is_used(env, servers, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=refused,vm-b=publickey")
    monkeypatch.setenv("SCOUT_VM_HOST_ALTERNATES", "vm-a, -oProxyCommand=x, vm-b, vm-c, vm-d")
    r = results()
    s = r["vm-ssh"]
    assert s.status == "WARN" and s.use == {"SCOUT_VM_HOST": "vm-c"} and "SCOUT_VM_HOST=vm-c" in s.fix
    assert "-oProxyCommand=x" in s.detail                          # refused: ssh would read it as an option
    assert env.ssh_calls() == ["scout@vm-a", "scout@vm-b", "scout@vm-c"]
    assert r["vm-helper"].status == "OK"
    monkeypatch.setenv("STRATA_BASE_URL", servers().url)
    report = doctor.startup(ctx())
    assert os.environ["SCOUT_VM_HOST"] == "vm-c" and any("SCOUT_VM_HOST=vm-c" in n for n in report.notes)


def test_an_unknown_host_key_is_not_a_mismatch_so_the_alternates_go_on(env, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=hostkey-unknown")
    monkeypatch.setenv("SCOUT_VM_HOST_ALTERNATES", "vm-b")
    assert results()["vm-ssh"].use == {"SCOUT_VM_HOST": "vm-b"}


def test_no_vm_alternate_passing_reports_each(env, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=no-route,vm-b=timeout")
    monkeypatch.setenv("SCOUT_VM_HOST_ALTERNATES", "vm-b")
    s = results()["vm-ssh"]
    assert s.status == "FAIL" and "cannot be reached" in s.detail and "vm-b (ssh-failed)" in s.detail


def test_local_mode_skips_the_vm_and_checks_the_local_browser(env, monkeypatch):
    monkeypatch.setenv("SCOUT_WHERE", "local")
    r = results()
    assert r["vm-ssh"].status == r["vm-helper"].status == r["desktop"].status == "SKIP"
    assert "SCOUT_WHERE is local" in r["vm-ssh"].detail
    assert r["local-browser"].status == "FAIL" and "chromium" in r["local-browser"].fix
    fake = env.bin / "chromium"
    fake.write_text("#!/bin/sh\nexit 0\n")
    fake.chmod(0o755)
    assert results()["local-browser"].status == "OK"
    assert env.ssh_calls() == []


# -- tailscale, Tor, the vault ----------------------------------------------------------------------------------------

def test_without_tailscale_the_probe_is_skipped_and_says_why(env, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=no-route")
    r = results()
    assert r["tailscale"].status == "SKIP" and "no tailscale command" in r["tailscale"].detail
    assert r["vm-ssh"].status == "FAIL" and "Tailscale:" not in r["vm-ssh"].detail    # every other probe still ran


def fake_tailscale(env, output: str, code: int = 0) -> None:
    t = env.bin / "tailscale"
    t.write_text(f"#!/bin/sh\ncat <<'EOF'\n{output}\nEOF\nexit {code}\n")
    t.chmod(0o755)


def test_a_logged_out_tailscale_is_the_cause_named(env, monkeypatch):
    fake_tailscale(env, "Logged out.\nLog in at: https://login.example/a/x", code=1)
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=timeout")
    r = results()
    assert r["tailscale"].status == "FAIL" and "logged out" in r["tailscale"].detail
    assert "tailscale up" in r["tailscale"].fix
    assert "Tailscale: Tailscale on this machine is logged out" in r["vm-ssh"].detail


def test_a_vm_offline_in_the_tailnet_is_named(env, monkeypatch):
    fake_tailscale(env, "100.64.0.1  workstation  me@  macOS  -\n100.64.0.2  vm-a  me@  linux  offline, last seen 3h ago")
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=timeout")
    r = results()
    assert "vm-a is offline in the tailnet" in r["vm-ssh"].detail and "sudo tailscale up" in r["vm-ssh"].fix
    assert r["tailscale"].status == "FAIL"


def test_a_model_server_offline_in_the_tailnet_is_named(env, monkeypatch):
    # the tailnet's line for the server's address (loopback here, so nothing leaves this machine)
    fake_tailscale(env, "127.0.0.1  strata-x  me@  linux  offline, last seen 1d ago\n"
                        "100.64.0.2  vm-a  me@  linux  active; direct")
    r = results()
    ms = r["model-server"]
    assert ms.status == "FAIL" and "127.0.0.1 is offline in the tailnet" in ms.detail and "tailscale up" in ms.fix
    assert r["tailscale"].status == "FAIL" and "127.0.0.1 is offline" in r["tailscale"].detail


def test_a_running_tailscale_with_the_vm_online_is_ok(env):
    fake_tailscale(env, "100.64.0.2  vm-a  me@  linux  active; direct 10.0.0.2:41641")
    r = results()
    assert r["tailscale"].status == "OK" and "vm-a online" in r["tailscale"].detail


class Socks:
    def __init__(self, port: int):
        self.s = socket.socket()
        self.s.bind(("127.0.0.1", port))
        self.s.listen()
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            with c:
                if c.recv(3) == b"\x05\x01\x00":
                    c.sendall(b"\x05\x00")


def test_tor_is_skipped_unless_the_choice_is_on_and_never_changed(env, monkeypatch):
    r = results()
    assert r["tor"].status == "SKIP" and "SCOUT_TOR=ask" in r["tor"].detail and "--tor" in r["tor"].detail
    assert results(ctx(tor=False))["tor"].status == "SKIP"
    monkeypatch.setenv("SCOUT_TOR", "off")
    assert "Tor is off" in results()["tor"].detail
    assert os.environ["SCOUT_TOR"] == "off"


def test_the_tor_route_answers_through_the_tunnel(env):
    socks = Socks(env.socks)
    try:
        r = results(ctx(tor=True))["tor"]
    finally:
        socks.s.close()
    assert r.status == "OK" and "nothing was sent" in r.detail


def test_a_tor_route_that_does_not_answer_fails_and_never_falls_back(env, monkeypatch):
    monkeypatch.setenv("SCOUT_TOR", "on")
    r = results()["tor"]
    assert r.status == "FAIL" and "tor" in r.fix and "never falls back to direct" in r.detail + r.fix


def test_the_tor_route_is_checked_when_ssh_works_but_the_helper_is_missing(env):
    env.helper.unlink()
    socks = Socks(env.socks)
    try:
        r = results(ctx(tor=True))
    finally:
        socks.s.close()
    assert r["vm-helper"].status == "FAIL" and r["tor"].status == "OK"


def test_tor_is_skipped_when_the_browser_host_does_not_answer(env, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=refused")
    assert "browser host does not answer" in results(ctx(tor=True))["tor"].detail


def test_the_vault_and_scout_home_are_checked_without_reading_a_secret(env, monkeypatch):
    r = results()
    assert r["scout-home"].status == "OK" and r["vault"].status == "OK" and "never read" in r["vault"].detail

    def never():
        raise AssertionError("a key was read")
    monkeypatch.setattr(vault, "KEY_SOURCES", tuple(vault.KeySource(s.name, never, s.put, lambda: (True, "available"))
                                                    for s in vault.KEY_SOURCES))     # a keyring on any machine
    path = vault.vault_path()
    path.parent.mkdir(parents=True, mode=0o700)
    path.write_bytes(b"SCOUTVLT\x01 not decrypted here")
    path.chmod(0o600)
    r = results()
    assert r["vault"].status == "OK" and "the OS keyring: available" in r["vault"].detail
    monkeypatch.setattr(vault, "KEY_SOURCES", tuple(vault.KeySource(s.name, never, s.put, lambda: (False, "gone"))
                                                    for s in vault.KEY_SOURCES))
    r = results()
    assert r["vault"].status == "FAIL" and "SCOUT_VAULT_KEY" in r["vault"].fix
    path.parent.chmod(0o755)
    assert results()["scout-home"].status == "WARN"
    path.parent.chmod(0o700)


# -- the CLI and the startup check ---------------------------------------------------------------------------------

def test_scout_doctor_prints_one_line_per_probe_and_exits_by_failures(env, capsys, monkeypatch):
    monkeypatch.setattr(doctor, "_resolve", lambda c, name, *a: ("127.0.0.1", ""))
    assert scout.cli.main(["doctor"]) == 1                    # the model server is a closed port
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if ln.startswith("  ")]
    assert [ln.split()[1] for ln in lines] == [p.name for p in doctor.PROBES]
    assert any(ln.split()[0] == "FAIL" and "Fix:" in ln for ln in lines)
    assert scout.cli.main(["doctor", "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is False and [p["name"] for p in data["probes"]] == [p.name for p in doctor.PROBES]
    assert {"name", "needs", "status", "detail", "fix", "use"} <= set(data["probes"][0])


def test_scout_doctor_exits_0_when_nothing_fails(env, servers, capsys, monkeypatch):
    monkeypatch.setattr(doctor, "_resolve", lambda c, name, *a: ("127.0.0.1", ""))
    monkeypatch.setenv("STRATA_BASE_URL", servers().url)
    assert scout.cli.main(["doctor", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_scout_doctor_takes_a_tasks_tor_choice(env, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setattr(doctor, "_resolve", lambda c, name, *a: ("127.0.0.1", ""))
    rec = TaskRecord.create("q", tor=True)
    assert scout.cli.main(["doctor", "--json", "--task", rec.id]) == 1
    tor = next(p for p in json.loads(capsys.readouterr().out)["probes"] if p["name"] == "tor")
    assert tor["status"] == "FAIL"                              # checked: the task's choice is on
    assert scout.cli.main(["doctor", "--task", rec.id, "--no-tor"]) == 2
    assert TaskRecord.load(rec.id).tor is True


def test_startup_runs_only_its_subset_and_stops_only_on_the_model(env, servers, monkeypatch):
    monkeypatch.setenv("STRATA_BASE_URL", servers().url)
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=publickey")
    c = ctx()
    report = doctor.startup(c)
    assert report.problem is None and report.listing
    assert any(n.startswith("vm-ssh:") and "authorized_keys" in n for n in report.notes)
    assert set(c.results) == {p.name for p in doctor.PROBES if p.startup}
    assert "tor" not in c.results and "vault" not in c.results and "answer-budget" not in c.results


def test_the_cli_startup_check_prints_the_notes_and_returns_the_problem(monkeypatch, capsys):
    monkeypatch.setattr(scout.cli, "startup_check", REAL_STARTUP_CHECK)
    monkeypatch.setattr(doctor, "startup", lambda: doctor.StartupReport(problem="the cause. Fix: the fix.",
                                                                       notes=["vm-ssh: moved."]))
    assert scout.cli.startup_check() == "the cause. Fix: the fix."
    assert "note: vm-ssh: moved." in capsys.readouterr().err
    seen = {}
    monkeypatch.setattr(doctor, "startup", lambda: doctor.StartupReport(listing=["m"]))
    monkeypatch.setattr(startup, "token_budget",
                        lambda **kw: seen.update(kw) or startup.TokenBudget(None, 65536, "default", "the note"))
    assert scout.cli.startup_check() is None and seen == {"listing": ["m"]}


REAL_STARTUP_CHECK = scout.cli.startup_check       # taken at import, before conftest replaces it for each test


def test_the_key_sources_say_whether_they_can_be_used_without_reading_a_key(monkeypatch):
    from keyring.backends import fail
    monkeypatch.setenv("SCOUT_VAULT_KEY", "not even base64")             # never decoded: only "set"
    env_src, ring = vault.KEY_SOURCES
    assert env_src.present() == (True, "set")
    monkeypatch.delenv("SCOUT_VAULT_KEY")
    assert env_src.present() == (False, "not set")
    monkeypatch.setattr(vault, "_keyring", lambda: fail.Keyring())
    usable, seen = ring.present()
    assert usable is False and "no usable keyring" in seen
