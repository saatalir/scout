"""V2 N9, the review's findings (F1-F12): the commands the doctor suggests are quoted, a failed VM is never reported
as working, ssh is always strict about host keys, and the smaller ones. Each test fails without its fix. The fakes
are test_v2_n9's: a model server on 127.0.0.1, tests/fake_ssh.py, the VM helper run locally, a fake tailscale."""

from __future__ import annotations

import asyncio
import dataclasses
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from contextlib import redirect_stdout

import pytest
import yaml

import scout.cli
from scout import desktop, doctor, net, startup
from scout.browser import hosts, load_browser_config
from scout.browser.config import Host

from test_v2_n9 import (HELPER, REAL_STARTUP_CHECK, Socks, closed_port, ctx, env, fake_tailscale,  # noqa: F401
                        results, servers)

STRICT = "StrictHostKeyChecking=yes"


def commands(text: str) -> list[str]:
    """The commands a fix shows, each between backticks."""
    return re.findall(r"`([^`]+)`", text)


def config(env) -> dict:
    return yaml.safe_load((env.tmp / "browsers.yaml").read_text())


def write_config(env, raw: dict) -> None:
    (env.tmp / "browsers.yaml").write_text(yaml.safe_dump(raw))


def argv_log(env, monkeypatch) -> callable:
    path = env.tmp / "ssh-argv.log"
    monkeypatch.setenv("FAKE_SSH_ARGV", str(path))
    return lambda: [ln.split("\x1f") for ln in path.read_text().splitlines()] if path.exists() else []


# -- F1: every value in a suggested command is quoted; hosts are never options ---------------------------------------

def test_a_public_key_comment_with_shell_text_is_quoted_and_runs_as_text(env, monkeypatch):
    pub = "ssh-ed25519 AAAAC3NzaN9TestPublicKey alice's $(id) laptop; rm -rf x"
    (env.tmp / "scout_key.pub").write_text(pub + "\n")
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=publickey")
    fix = results()["vm-ssh"].fix
    line = next(c for c in fix.split("`") if c.startswith("printf"))
    printf, _, sudo = line.partition(" | ")
    assert shlex.split(printf) == ["printf", "%s\\n", pub]
    assert shlex.split(sudo)[:5] == ["sudo", "-u", "scout", "sh", "-c"]
    out = subprocess.run(["sh", "-c", printf], capture_output=True, text=True)   # the shell prints it, runs nothing
    assert out.stdout == pub + "\n"


def test_the_host_key_type_read_from_sshs_text_is_one_of_the_known_types():
    host = Host(name="vm", kind="ssh", address="vm-a", user="scout")
    err = ("WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!\nThe fingerprint for the ed25519;id;# key sent by the "
           "remote host is\nSHA256:abc.\nHost key verification failed.")
    t = doctor.HostTry(None, host, None, "", doctor.SshAnswer("ssh-failed", 255, err))
    values = doctor._host_key_values(doctor.Context(which=lambda n: None), t)
    assert values["keytype"] == "ed25519"
    assert values["console_fp"] == "ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub"
    err = err.replace("ed25519;id;#", "ECDSA")
    t = doctor.HostTry(None, host, None, "", doctor.SshAnswer("ssh-failed", 255, err))
    assert doctor._host_key_values(doctor.Context(which=lambda n: None), t)["keytype"] == "ecdsa"


def test_a_key_path_with_a_space_is_one_argument_in_every_command(env, monkeypatch):
    folder = env.tmp / "my keys"
    folder.mkdir()
    key = folder / "scout key"
    key.write_text("not a real key\n")
    raw = config(env)
    raw["hosts"]["browser-vm"]["identity_file"] = str(key)
    write_config(env, raw)
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=hostkey-unknown")
    s = results()["vm-ssh"]
    ssh_line = next(c for c in commands(s.fix) if c.startswith("ssh -i"))
    words = shlex.split(ssh_line)
    assert words[words.index("-i") + 1] == str(key) and words[-3:] == ["--", "scout@vm-a", "true"]
    assert shlex.split(next(c for c in commands(s.fix) if c.startswith("ssh-keyscan")).split(" | ")[0]) == [
        "ssh-keyscan", "-t", "ed25519", "--", "vm-a"]
    # the missing-identity cause and the command that prints the public key
    t = doctor.vm(doctor.Context(resolve=lambda n: "127.0.0.1")).report
    values = doctor._ssh_values(doctor.Context(), t)
    hint = doctor.explain(f"Warning: Identity file {key} not accessible", "ssh", **values)
    keygen = shlex.split(commands(hint.fix)[0])
    assert keygen[keygen.index("-f") + 1] == str(key)
    printed = shlex.split(commands(values["authorize"])[0])
    assert printed == ["ssh-keygen", "-y", "-f", str(key)]


@pytest.mark.parametrize("address", ["vm-a;id", "-oProxyCommand=touch {marker}", "vm a", "$(id)"])
def test_a_configured_address_that_is_no_host_name_fails_and_ssh_is_never_called(env, monkeypatch, address):
    marker = env.tmp / "touched"
    monkeypatch.setenv("SCOUT_VM_HOST", address.format(marker=marker))
    r = results(ctx(tor=True))
    for name in ("vm-name", "vm-ssh"):
        assert r[name].status == "FAIL" and "SCOUT_VM_HOST" in r[name].detail and "SCOUT_VM_HOST" in r[name].fix
        assert "not a host name" in r[name].detail
    assert r["vm-helper"].status == r["desktop"].status == r["tor"].status == "SKIP"
    assert env.ssh_calls() == [] and not marker.exists()


def test_an_alternate_that_would_be_an_option_is_refused(env, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=refused")
    monkeypatch.setenv("SCOUT_VM_HOST_ALTERNATES", "-oProxyCommand=x,vm-b;id")
    s = results()["vm-ssh"]
    assert s.status == "FAIL" and "-oProxyCommand=x" in s.detail and "vm-b;id" in s.detail and not s.use
    assert env.ssh_calls() == ["scout@vm-a"]


def test_paths_in_the_chmod_fixes_are_quoted(env, monkeypatch, tmp_path):
    home = tmp_path / "home $(id) x"
    home.mkdir(mode=0o755)
    home.chmod(0o755)
    monkeypatch.setenv("SCOUT_HOME", str(home))
    monkeypatch.setenv("SCOUT_VAULT_FILE", "")
    vault_file = home / "vault"
    vault_file.write_bytes(b"SCOUTVLT\x01")
    vault_file.chmod(0o644)
    r = results()
    assert shlex.split(commands(r["scout-home"].fix)[0]) == ["chmod", "700", str(home)]
    assert shlex.split(commands(r["vault"].fix)[0]) == ["chmod", "600", str(vault_file)]


def test_the_setup_command_quotes_its_values():
    fix = doctor.setup_fix("vm-a")
    scp, ssh = commands(fix)
    assert shlex.split(scp) == ["scp", "-r", "--", "deploy/browser-vm", "<vm-admin>@vm-a:/tmp/"]
    assert shlex.split(ssh) == ["ssh", "-t", "--", "<vm-admin>@vm-a", "sudo bash /tmp/browser-vm/setup.sh"]


# -- F2 and F9: the host reported is the one that failed; Tor only through a host that connected ----------------------

def helper_missing_on(env, host: str) -> None:
    """The helper is missing on one host only (fake_ssh tells the command which host it runs for)."""
    env.helper.write_text(f"#!/bin/sh\nif [ \"$FAKE_SSH_HOST\" = {host} ]; then echo 'sh: scout-browser: not found' "
                          f">&2; exit 127; fi\nexec {sys.executable} {HELPER} \"$@\"\n")


def test_a_failed_vm_is_never_reported_as_working_when_an_alternate_only_connects(env, monkeypatch):
    helper_missing_on(env, "vm-b")
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=refused")
    monkeypatch.setenv("SCOUT_VM_HOST_ALTERNATES", "vm-b")
    argv = argv_log(env, monkeypatch)
    socks = Socks(env.socks)
    try:
        r = results(ctx(tor=True))
    finally:
        socks.s.close()
    s = r["vm-ssh"]
    assert s.status == "FAIL" and "scout@vm-a" in s.detail and "nothing listens" in s.detail and not s.use
    assert "vm-b (helper-missing): connects, but has no helper" in s.detail and "none is used" in s.detail
    assert r["vm-name"].detail.startswith("vm-a ")
    assert r["vm-helper"].status == "SKIP"
    assert r["tor"].status == "SKIP" and "vm-a" in r["tor"].detail
    assert not any("-L" in a for a in argv())                         # no Tor tunnel was opened to anything
    assert env.ssh_calls() == ["scout@vm-a", "scout@vm-b"]


def test_the_tor_route_goes_through_the_alternate_in_use(env, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=refused")
    monkeypatch.setenv("SCOUT_VM_HOST_ALTERNATES", "vm-b")
    argv = argv_log(env, monkeypatch)
    socks = Socks(env.socks)
    try:
        r = results(ctx(tor=True))
    finally:
        socks.s.close()
    assert r["vm-ssh"].use == {"SCOUT_VM_HOST": "vm-b"}
    assert r["tor"].status == "OK" and "vm-b" in r["tor"].detail and "None" not in r["tor"].detail
    tunnel = next(a for a in argv() if "-L" in a)
    assert tunnel[-1] == "scout@vm-b" and tunnel[-2] == "--"


def two_hosts(env) -> None:
    raw = config(env)
    raw["hosts"]["tor-vm"] = {**raw["hosts"]["browser-vm"], "address": "vm-z"}
    raw["profiles"]["research-tor"]["host"] = "tor-vm"
    write_config(env, raw)


@pytest.mark.parametrize("failing", ["vm-z", "vm-a"])
def test_with_two_hosts_the_failing_one_is_reported(env, monkeypatch, failing):
    two_hosts(env)
    monkeypatch.setenv("FAKE_SSH_SAY", f"{failing}=publickey")
    s = results()["vm-ssh"]
    assert s.status == "FAIL" and f"scout@{failing}" in s.detail and "authorized_keys" in s.detail


# -- the ssh options: strict host keys everywhere ----------------------------------------------------------------------

def check_ssh_argv(argv: list[str], target: str) -> None:
    assert os.path.basename(argv[0]) == "ssh"
    opts = [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "-o"]
    assert STRICT in opts and "BatchMode=yes" in opts
    assert argv[argv.index("--") + 1] == target


def test_ssh_opts_are_strict_about_host_keys():
    assert hosts.SSH_OPTS[hosts.SSH_OPTS.index(STRICT) - 1] == "-o"
    assert hosts.SSH_OPTS[hosts.SSH_OPTS.index("BatchMode=yes") - 1] == "-o"


def test_every_ssh_call_is_strict_about_host_keys(env, monkeypatch):
    cfg = load_browser_config()
    research = cfg.profile("research")
    seen: list[list[str]] = []

    async def record_async(*argv, **kw):
        seen.append(list(argv))
        raise RuntimeError("recorded")

    def record(argv, *a, **kw):
        seen.append(list(argv))
        raise RuntimeError("recorded")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", record_async)
    for call in (lambda: hosts.run_helper(research, "status"), lambda: hosts.ssh_run(research, ["cat", "x"])):
        with pytest.raises(RuntimeError, match="recorded"):
            asyncio.run(call())

    async def started(profile, *args, **kw):
        return {}
    monkeypatch.setattr(hosts, "run_helper", started)
    with pytest.raises(RuntimeError, match="recorded"):
        asyncio.run(hosts.start_ssh(research))                       # the browser's tunnel
    monkeypatch.setattr(net.subprocess, "Popen", record)
    with pytest.raises(RuntimeError, match="recorded"):
        with net.tor_proxy_url():                                    # the Tor tunnel
            pass
    d = desktop.Desktop(research, "t1")
    monkeypatch.setattr(d, "helper", lambda *a, **kw: {"container_id": "a" * 64, "view_port": 1, "width": 1, "height": 1})
    monkeypatch.setattr(desktop, "ensure_image", lambda host, notify, **kw: "current")   # its ssh: test_v2_c4
    monkeypatch.setattr(desktop.subprocess, "Popen", record)
    with pytest.raises(RuntimeError, match="recorded"):
        d.start("https://example.invalid/")                          # the desktop's view tunnel
    assert len(seen) == 5
    for argv in seen:
        check_ssh_argv(argv, research.host.target)
    assert sum("-L" in a for a in seen) == 3

    def record_run(argv, *a, **kw):
        seen.append(list(argv))
        raise OSError("recorded")
    monkeypatch.setattr(doctor.subprocess, "run", record_run)
    assert doctor._ssh_version(ctx(), research.host).kind == "ssh-failed"   # the doctor's own call
    check_ssh_argv(seen[-1], research.host.target)


def test_the_doctors_ssh_call_takes_scouts_options_through_the_fake(env, monkeypatch):
    argv = argv_log(env, monkeypatch)
    assert results()["vm-ssh"].status == "OK"
    (call,) = argv()
    opts = [call[i + 1] for i, a in enumerate(call[:-1]) if a == "-o"]
    assert STRICT in opts and opts[0].startswith("ConnectTimeout=")   # ssh takes an option's first value
    assert call[call.index("--") + 1] == "scout@vm-a"


# -- F3: tailscale that fails in an unknown way is never OK --------------------------------------------------------

def test_tailscale_exiting_with_an_unknown_text_is_a_warning(env):
    fake_tailscale(env, "something odd happened\nmore", code=3)
    r = results()["tailscale"]
    assert r.status == "WARN" and "exited 3: something odd happened" in r.detail and "more" not in r.detail


def test_tailscale_timing_out_is_a_warning(env, monkeypatch):
    t = env.bin / "tailscale"
    t.write_text("#!/bin/sh\nexec sleep 5\n")
    t.chmod(0o755)
    monkeypatch.setattr(doctor, "TOOL_SECONDS", 0.5)
    t0 = time.monotonic()
    r = results()["tailscale"]
    assert r.status == "WARN" and "did not answer" in r.detail and time.monotonic() - t0 < 4


# -- F4: the Tor probe names the host it really uses ---------------------------------------------------------------

def local_tor(env) -> None:
    raw = config(env)
    raw["profiles"]["local-research-tor"] = {"host": "local", "port": closed_port(), "browser": "chromium",
                                             "proxy": f"socks5://127.0.0.1:{env.socks}"}
    raw["search"]["local_tor_profile"] = "local-research-tor"
    write_config(env, raw)


def test_local_mode_with_tor_checks_this_machines_tor(env, monkeypatch):
    local_tor(env)
    monkeypatch.setenv("SCOUT_WHERE", "local")
    r = results(ctx(tor=True))["tor"]
    assert r.status == "FAIL" and "this machine" in r.detail and "None" not in r.detail + r.fix
    assert "brew services start tor" in r.fix and "the VM" not in r.fix and "SCOUT_VM_HOST" not in r.fix
    assert f"127.0.0.1:{env.socks}" in r.fix and "local-research-tor" in r.fix
    socks = Socks(env.socks)
    try:
        r = results(ctx(tor=True))["tor"]
    finally:
        socks.s.close()
    assert r.status == "OK" and "this machine" in r.detail
    assert env.ssh_calls() == []


def test_a_vm_tor_route_that_fails_names_the_vm_and_its_fix(env):
    r = results(ctx(tor=True))["tor"]
    assert r.status == "FAIL" and "vm-a" in r.detail and "on the VM (vm-a)" in r.fix and "systemctl" in r.fix
    assert "None" not in r.detail + r.fix


# -- F5: the helper's version command stays below the doctor's ssh limit ------------------------------------------

def load_helper():
    loader = importlib.machinery.SourceFileLoader("scout_browser_helper", str(HELPER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_the_helpers_podman_check_is_limited_below_the_doctors_ssh_limit(monkeypatch):
    mod = load_helper()
    asked = []

    def slow(argv, **kw):
        asked.append(kw.get("timeout"))
        raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/fake/podman")
    monkeypatch.setattr(mod.subprocess, "run", slow)
    buf = io.StringIO()
    with redirect_stdout(buf), pytest.raises(SystemExit):
        mod.cmd_version(None)
    assert asked == [6] and asked[0] < doctor.SSH_SECONDS
    assert json.loads(buf.getvalue())["desktop_image"] is None


# -- F6: the model-not-loaded cause, the answer-budget probe -------------------------------------------------------

@pytest.mark.parametrize("text, name", [
    ("Error code: 404 - {'error': {'message': 'Not Found'}} (GET /v1/models)", "not-found"),
    ("NotFoundError: /v1/models: Not Found", "not-found"),
    ("Error code: 503 - {'error': {'message': 'Loading model', 'type': 'unavailable_error'}}", "server-error"),
    ("Error code: 503 - the model is still loading, not available yet", "server-error"),
    ("Error code: 404 - {'error': {'message': 'model qwen-x not found'}}", "model-not-loaded"),
    ("Error code: 404 - The model `qwen-x` does not exist", "model-not-loaded"),
    ("Error code: 400 - unknown model 'qwen-x'", "model-not-loaded"),
])
def test_model_not_loaded_needs_the_whole_word_and_never_a_loading_server(text, name):
    assert doctor.explain(text, "http").name == name


def test_the_answer_probe_reads_only_the_failure_not_the_models_name(env, servers, monkeypatch):
    s = servers(models=("m-401",), chat_status=500, chat_error="boom")
    monkeypatch.setenv("STRATA_BASE_URL", s.url)
    monkeypatch.setenv("STRATA_MODEL", "m-401")
    r = results()["answer-budget"]
    assert r.status == "WARN" and "refused the key" not in r.detail and "fails" in r.detail


def test_a_key_the_answer_call_refuses_is_a_failure(env, servers, monkeypatch):
    s = servers(chat_status=401, chat_error="Unauthorized")
    monkeypatch.setenv("STRATA_BASE_URL", s.url)
    r = results()["answer-budget"]
    assert r.status == "FAIL" and "refused the key" in r.detail and "STRATA_API_KEY" in r.fix


def test_token_budget_keeps_the_failure_apart_from_the_note(env, servers, monkeypatch):
    s = servers(chat_status=500, chat_error="boom")
    monkeypatch.setenv("STRATA_BASE_URL", s.url)
    b = startup.token_budget(timeout=5)
    assert "500" in b.failure and "the-model" not in b.failure and b.failure in b.note


# -- F7: a base URL the probes cannot use is a bad setting --------------------------------------------------------

@pytest.mark.parametrize("url", ["http://127.0.0.1:99999/v1", "http://127.0.0.1:abc/v1", "http://127.0.0.1:80 /v1",
                                 "http://127.0.0.1:8080/v1\n", "http://127.0.0.1:8080/v1\t", "ftp://h/v1"])
def test_a_base_url_with_a_bad_port_or_whitespace_is_a_bad_setting(env, monkeypatch, url):
    monkeypatch.setenv("STRATA_BASE_URL", url)
    r = results()                                    # results() also checks that no probe crashed
    assert r["settings"].status == "FAIL" and "STRATA_BASE_URL" in r["settings"].detail
    assert "STRATA_BASE_URL" in r["settings"].fix and r["model-server"].status == "SKIP"
    assert "STRATA_BASE_URL" in doctor.startup(ctx()).problem


def test_litellms_url_is_checked_under_its_own_name(env, monkeypatch):
    monkeypatch.setenv("SCOUT_ROUTER", "litellm")
    monkeypatch.setenv("LITELLM_BASE_URL", "http://127.0.0.1:70000/v1")
    r = results()["settings"]
    assert r.status == "FAIL" and "LITELLM_BASE_URL" in r.detail + r.fix


def test_an_alternate_with_a_bad_port_is_refused(env, monkeypatch):
    monkeypatch.setenv("STRATA_BASE_URL_ALTERNATES", "http://127.0.0.1:99999/v1")
    r = results()["model-server"]
    assert r.status == "FAIL" and "ignored 'http://127.0.0.1:99999/v1'" in r.detail


# -- F8: an alternate answering 404/500 never hides the configured server's failure ---------------------------------

@pytest.mark.parametrize("status", [404, 500])
def test_an_alternate_answering_an_error_does_not_hide_the_primarys_failure(env, servers, monkeypatch, status):
    alt = servers(status=status)
    monkeypatch.setenv("STRATA_BASE_URL_ALTERNATES", alt.url)
    primary = os.environ["STRATA_BASE_URL"]
    r = results()["model-server"]
    assert r.status == "FAIL" and primary in r.detail and "nothing listens" in r.detail
    assert f"{alt.url} (error)" in r.detail and "STRATA_BASE_URL" in r.fix


def test_litellm_with_alternates_set_always_says_they_are_ignored(env, servers, monkeypatch):
    proxy = servers(models=("planner",))
    monkeypatch.setenv("SCOUT_ROUTER", "litellm")
    monkeypatch.setenv("LITELLM_BASE_URL", proxy.url)
    other = servers()
    monkeypatch.setenv("STRATA_BASE_URL_ALTERNATES", other.url)
    r = results()
    ms = r["model-server"]
    assert ms.status == "WARN" and "ignored" in ms.detail and "SCOUT_ROUTER=direct only" in ms.detail
    assert r["model"].status == "OK" and other.hits == [] and not ms.use


# -- F10: SCOUT_HOME ------------------------------------------------------------------------------------------------

def test_scout_home_that_is_a_file_fails(env, monkeypatch, tmp_path):
    f = tmp_path / "home-file"
    f.write_text("x")
    monkeypatch.setenv("SCOUT_HOME", str(f))
    monkeypatch.setenv("SCOUT_VAULT_FILE", "")
    r = results()
    assert r["scout-home"].status == "FAIL" and "not a folder" in r["scout-home"].detail
    assert "SCOUT_HOME" in r["scout-home"].fix and r["vault"].status == "SKIP"


@pytest.mark.parametrize("mode, status, said", [(0o700, "OK", "mode 700"), (0o750, "WARN", "others can reach"),
                                                (0o711, "WARN", "others can reach"),
                                                (0o500, "WARN", "Scout itself cannot")])
def test_scout_home_reports_its_real_mode(env, monkeypatch, tmp_path, mode, status, said):
    home = tmp_path / "home"
    home.mkdir()
    home.chmod(mode)
    monkeypatch.setenv("SCOUT_HOME", str(home))
    monkeypatch.setenv("SCOUT_VAULT_FILE", "")
    try:
        r = results()["scout-home"]
    finally:
        home.chmod(0o700)
    assert r.status == status and said in r.detail and f"{mode:03o}" in r.detail


# -- F11: the pin -----------------------------------------------------------------------------------------------------

def test_a_server_without_a_fingerprint_says_so_without_a_list_of_nones(env, servers, monkeypatch):
    s = servers()                                    # /props and /health answer 404
    monkeypatch.setenv("STRATA_BASE_URL", s.url)
    r = results()["strata-pin"]
    assert r.status == "WARN" and "reports no fingerprint" in r.detail and "HTTP 404" in r.detail
    assert "None" not in r.detail


def test_at_startup_the_pin_has_the_short_timeout_and_the_vm_a_cap(env, servers, monkeypatch):
    made = []

    @dataclasses.dataclass
    class Recorded(doctor.Context):
        def __post_init__(self):
            made.append(self)
    monkeypatch.setattr(doctor, "Context", Recorded)
    monkeypatch.setenv("STRATA_BASE_URL", servers().url)
    monkeypatch.setattr(doctor, "_resolve", lambda c, name, *a: ("127.0.0.1", ""))
    doctor.startup()
    (c,) = made
    assert c.http_seconds == startup.CHECK_SECONDS and c.pin_seconds == doctor.HTTP_SECONDS < startup.CHECK_SECONDS
    assert c.vm_seconds == doctor.STARTUP_VM_SECONDS


# -- F12 and the startup cap ------------------------------------------------------------------------------------------

def test_a_changed_key_is_recognised_in_any_case():
    assert doctor.CHANGED_KEY.search("warning: remote host identification has changed!")
    assert doctor.CHANGED_KEY.search("host key for vm-a has changed and you have requested strict checking.")


def test_the_cli_startup_check_end_to_end_with_both_alternates(env, servers, monkeypatch, capsys):
    good = servers()
    monkeypatch.setattr(scout.cli, "startup_check", REAL_STARTUP_CHECK)
    monkeypatch.setattr(doctor, "_resolve", lambda c, name, *a: ("127.0.0.1", ""))
    monkeypatch.setenv("STRATA_BASE_URL_ALTERNATES", good.url)
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=refused")
    monkeypatch.setenv("SCOUT_VM_HOST_ALTERNATES", "vm-b")
    assert scout.cli.startup_check() is None
    err = capsys.readouterr().err
    assert f"this run uses STRATA_BASE_URL={good.url}" in err and "this run uses SCOUT_VM_HOST=vm-b" in err
    assert os.environ["STRATA_BASE_URL"] == good.url and os.environ["SCOUT_VM_HOST"] == "vm-b"
    assert any(h.endswith("/chat/completions") for h in good.hits)       # the answer budget asked the alternate


def test_at_startup_a_vm_that_hangs_holds_up_the_run_only_as_long_as_the_cap(env, servers, monkeypatch):
    assert doctor.STARTUP_VM_SECONDS <= 10
    monkeypatch.setattr(doctor, "STARTUP_VM_SECONDS", 2.0)
    monkeypatch.setenv("STRATA_BASE_URL", servers().url)
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=hang,vm-b=hang,vm-c=hang")
    monkeypatch.setenv("SCOUT_VM_HOST_ALTERNATES", "vm-b,vm-c")
    t0 = time.monotonic()
    report = doctor.startup(ctx())
    took = time.monotonic() - t0
    assert report.problem is None and took < 5, took
    assert any(n.startswith("vm-ssh:") and "not tried" in n for n in report.notes)
    assert env.ssh_calls() == ["scout@vm-a"]
    assert os.environ["SCOUT_VM_HOST"] == "vm-a"


def test_scout_doctor_itself_has_no_cap(env, monkeypatch):
    assert doctor.Context().vm_seconds is None


def test_no_ssh_call_in_scout_is_made_without_scouts_options():
    """Every argv that starts with ssh takes hosts.SSH_OPTS first (the doctor's call adds a shorter ConnectTimeout in
    front of them: ssh takes an option's first value)."""
    root = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scout")
    bad, seen = [], 0
    for folder, _, files in os.walk(root):
        for name in files:
            if not name.endswith(".py"):
                continue
            path = os.path.join(folder, name)
            src = open(path).read()
            found = list(re.finditer(r'(?:\[|exec\()\s*"ssh",\s*(\*(?:hosts\.)?SSH_OPTS)?', src))
            seen += len(found)
            bad += [f"{path}: {src[m.start():m.start() + 60]!r}" for m in found if not m.group(1)]
    assert bad == [] and seen >= 5          # run_helper, the browser tunnel, ssh_run, the Tor and desktop tunnels
    import inspect
    assert "*SSH_OPTS" in inspect.getsource(doctor._ssh_version)


# -- second review -----------------------------------------------------------------------------------------------------

def test_at_startup_a_hanging_vm_leaves_time_for_a_good_alternate(env, servers, monkeypatch):
    monkeypatch.setattr(doctor, "STARTUP_VM_SECONDS", 6.0)
    monkeypatch.setenv("STRATA_BASE_URL", servers().url)
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=hang")
    monkeypatch.setenv("SCOUT_VM_HOST_ALTERNATES", "vm-b")
    doctor.startup(ctx())
    assert env.ssh_calls() == ["scout@vm-a", "scout@vm-b"] and os.environ["SCOUT_VM_HOST"] == "vm-b"


def test_a_changed_key_is_told_with_its_fingerprints_even_when_the_time_ran_out(env, monkeypatch):
    two_hosts(env)
    monkeypatch.setenv("FAKE_SSH_SAY", "vm-a=hostkey-changed")
    left = iter([5.0] + [0.5] * 20)                                    # the second host is not tried
    monkeypatch.setattr(doctor.Context, "vm_left", lambda self: next(left))
    c = ctx()
    c.vm_seconds = 10.0
    s = results(c)["vm-ssh"]
    assert s.status == "FAIL" and "SHA256:" in s.detail and "{" not in s.detail + s.fix
    assert env.ssh_calls() == ["scout@vm-a"]


def test_an_ssh_alias_with_an_underscore_is_a_host(env):
    assert doctor._valid_host("browser_vm") and not doctor._valid_host("_vm") and not doctor._valid_host("vm;id")


def test_scp_takes_the_suggested_order(tmp_path):
    """The real scp: "--" ends the options only before the first path."""
    scp = shutil.which("scp")
    if not scp:
        pytest.skip("no scp here")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "f").write_text("x")
    (tmp_path / "dst").mkdir()
    argv = shlex.split(commands(doctor.setup_fix("vm-a"))[0])
    argv = [str(tmp_path / "src") if a == "deploy/browser-vm" else str(tmp_path / "dst") if a.startswith("<") else a
            for a in argv]
    assert subprocess.run([scp, *argv[1:]], capture_output=True).returncode == 0
    assert (tmp_path / "dst" / "src" / "f").read_text() == "x"
