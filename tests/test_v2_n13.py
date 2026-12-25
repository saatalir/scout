"""V2 N13: Scout manages its own VMs. Everything is faked on this machine: the hypervisor's ssh (tests/fake_ssh.py),
`virsh`, QEMU's guest agent, virt-customize, sudo, the seed tools, curl and sha256sum (tests/fake_virsh.py), and the
browser VM's own ssh (strict host-key checking, Scout's key, a home folder of its own). PATH holds only the fakes and
the system tools the scripts need, so no real hypervisor tool can ever run.

For every drift: it is found, repaired, and a second run finds none. And: `report` repairs nothing, `off` checks
nothing; a VM a live task uses is never stopped, resized or rebuilt; a domain that is not declared is never touched;
each BOOTSTRAP way is chosen when it applies and skipped with its reason; a rebuild keeps the data disk and records the
generated host key before the first boot, and the next ssh is strict and passes; a changed host key still stops; the
helper is updated without root; setup.sh runs through the guest agent with the repository's files; no secret value
and no private key appears in any log, record, error or argv; the startup check repairs within its limit and pauses
route-down instead of rebuilding."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import scout.cli
from scout import doctor, vms
from scout.browser.config import ConfigError
from scout.vm_libvirt import Libvirt

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"
HELPER = ROOT / "deploy" / "browser-vm" / "scout-browser"
SCOUT_PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIN13TestScoutKey scout-test"
HOSTKEY_A = "ssh-ed25519 " + base64.b64encode(b"the host key of the VM set up by hand").decode().rstrip("=")
HOSTKEY_B = "ssh-ed25519 " + base64.b64encode(b"another key: someone in between").decode().rstrip("=")
PIA_SECRET = "PIA-SECRET-VALUE-n13-0000"           # a podman secret's value on the VM: never read by Scout
TAILNET_STATE = "TAILNET-NODE-KEY-n13-1111"        # the tailnet's state: never read either
IMAGE = json.dumps({"image": "ubuntu-24.04", "firstboot": True, "packages": ["openssh-server"]}).encode()
SYSTEM_TOOLS = ("sh", "bash", "cat", "mktemp", "rm", "tar", "cut", "wc", "tr", "chmod", "mkdir", "sleep", "dirname",
                "env", "grep", "sed", "head", "tail", "ls", "ps", "ssh-keygen", "true", "printf", "mv")
HYPERVISOR_FAKES = ("virsh", "sudo", "curl", "sha256sum", "stat")       # a test adds virt-customize, a seed tool


class Lab(SimpleNamespace):
    def calls(self) -> list[list[str]]:
        p = self.hv / "calls.log"
        return [json.loads(ln) for ln in p.read_text().splitlines()] if p.exists() else []

    def virsh_verbs(self) -> list[str]:
        return [c[3] for c in self.calls() if c[0] == "virsh" and len(c) > 3]

    def dom(self, name: str = "browser-vm") -> dict:
        return json.loads((self.hv / "domains" / f"{name}.json").read_text())

    def put_dom(self, d: dict, name: str = "browser-vm") -> None:
        (self.hv / "domains").mkdir(parents=True, exist_ok=True)
        (self.hv / "domains" / f"{name}.json").write_text(json.dumps(d))

    def guest(self, name: str = "browser-vm") -> dict:
        d = self.dom(name)
        src = next(x["source"] for x in d["disks"] if x["device"] == "disk" and x.get("serial") != "scout-data")
        return json.loads(self.volume(src).read_text())

    def put_guest(self, g: dict, name: str = "browser-vm") -> None:
        d = self.dom(name)
        src = next(x["source"] for x in d["disks"] if x["device"] == "disk" and x.get("serial") != "scout-data")
        self.volume(src).write_text(json.dumps(g))

    def volume(self, source: str) -> Path:
        if source.startswith("/"):
            return Path(source)
        pool, _, vol = source.partition("/")
        return self.hv / "pools" / pool / vol

    def data(self) -> dict:
        p = self.hv / "pools" / "default" / "browser-vm-data.qcow2"
        return json.loads(p.read_text()) if p.exists() and p.read_text().strip() else {}

    def tool(self, name: str, on: bool = True) -> None:
        link = self.bin / name
        if on and not link.exists():
            link.symlink_to(TESTS / "fake_virsh.py")
        if not on and link.exists():
            link.unlink()

    def everything_written(self) -> str:
        """Every file Scout or the fakes wrote that a person or a log could read, and every argv, as one text."""
        texts = []
        for folder in (self.home, self.hv, self.tmp / "tasks"):
            for p in folder.rglob("*") if folder.exists() else ():
                if p.is_file() and "pools" not in p.parts:         # the VM's own disks hold the secrets, as on a VM
                    texts.append(p.read_text(errors="replace"))
        for p in (self.argv_log,):
            if p.exists():
                texts.append(p.read_text(errors="replace"))
        return "\n".join(texts)


def wrapper(path: Path, target: str) -> None:
    path.write_text(f"#!/bin/sh\nexec {target} \"$@\"\n")
    path.chmod(0o755)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "ssh").symlink_to(TESTS / "fake_ssh.py")
    wrapper(bindir / "python3", sys.executable)
    for name in SYSTEM_TOOLS:
        found = shutil.which(name, path="/usr/bin:/bin:/usr/sbin:/sbin")
        if found:
            (bindir / name).symlink_to(found)
    for name in HYPERVISOR_FAKES:
        (bindir / name).symlink_to(TESTS / "fake_virsh.py")
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.setattr(doctor, "COMMAND_PLACES", {})
    key = tmp_path / "scout_key"
    key.write_text("not a real key\n")
    (tmp_path / "scout_key.pub").write_text(SCOUT_PUB + "\n")
    hv_key = tmp_path / "hv_key"
    hv_key.write_text("not a real key either\n")
    images = tmp_path / "images"
    images.mkdir()
    (images / "test.img").write_bytes(IMAGE)
    cfg = tmp_path / "browsers.yaml"
    cfg.write_text(yaml.safe_dump({
        "hosts": {"browser-vm": {"kind": "ssh", "address": "vm-a", "user": "scout", "identity_file": str(key),
                                 "helper": "/usr/local/bin/scout-browser"},
                  "local": {"kind": "local"}},
        "profiles": {"research": {"host": "browser-vm", "port": 9301}},
        "search": {"profile": "research", "tor": "off"}}))
    decl = tmp_path / "vms.yaml"
    decl.write_text(yaml.safe_dump({
        "hypervisor": {"host": "${SCOUT_HYPERVISOR_HOST:-}", "user": "${SCOUT_HYPERVISOR_USER:-}",
                       "identity_file": "${SCOUT_HYPERVISOR_KEY:-}"},
        "images": {"ubuntu-24.04": {"url": "https://images.example/test.img",
                                    "sha256": hashlib.sha256(IMAGE).hexdigest()}},
        "vms": {"browser-vm": {"role": "browser", "backend": "libvirt", "uri": "qemu:///system",
                               "domain": "browser-vm", "browser_host": "browser-vm", "memory_mb": 8192, "vcpus": 2,
                               "os_disk_gb": 20, "image": "ubuntu-24.04", "pool": "default", "network": "default",
                               "data_disk": {"volume": "browser-vm-data.qcow2", "size_gb": 40}, "user": "scout"}}}))
    argv_log = tmp_path / "ssh-argv.log"
    env = {"SCOUT_HYPERVISOR_HOST": "hv", "SCOUT_HYPERVISOR_USER": "virt", "SCOUT_HYPERVISOR_KEY": str(hv_key),
           "SCOUT_VMS_FILE": str(decl), "SCOUT_BROWSERS_FILE": str(cfg), "SCOUT_VM_MANAGE": "auto",
           "SCOUT_WHERE": "vm", "SCOUT_TOR": "off", "SCOUT_VM_HOST_ALTERNATES": "", "FAKE_SSH_SAY": "",
           "FAKE_VIRSH_DIR": str(tmp_path / "hv"), "FAKE_VIRSH_ADDRESSES": "browser-vm=vm-a",
           "FAKE_SSH_HOME": str(tmp_path / "homes"), "FAKE_SSH_USER_KNOWN": str(tmp_path / "user_known_hosts"),
           "FAKE_CURL_DIR": str(images), "FAKE_SSH_ARGV": str(argv_log), "SCOUT_PODMAN": str(tmp_path / "no-podman")}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    for k in ("FAKE_SUDO", "FAKE_VIRT_CUSTOMIZE", "FAKE_SETUP_FAIL", "FAKE_MOVE_FAIL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(vms, "BOOT_SECONDS", 3.0)
    monkeypatch.setattr(vms, "DATA_DEVICE_SECONDS", 3.0)
    monkeypatch.setattr(vms, "SETUP_POLL_SECONDS", 0.01)
    monkeypatch.setattr("scout.vm_libvirt.POLL_SECONDS", 0.01)
    monkeypatch.setattr("scout.vm_libvirt.time.sleep", lambda s: None)
    lab = Lab(tmp=tmp_path, bin=bindir, hv=tmp_path / "hv", home=Path(os.environ["SCOUT_HOME"]), key=key,
              argv_log=argv_log, user_known=tmp_path / "user_known_hosts", vm_home=tmp_path / "homes" / "vm-a")
    return lab


def healthy(lab: Lab, **guest) -> None:
    """The browser VM as the person set it up by hand and Scout keeps it: everything in place."""
    pool = lab.hv / "pools" / "default"
    pool.mkdir(parents=True, exist_ok=True)
    (pool / "browser-vm.qcow2").write_text("{}")
    (pool / "browser-vm-data.qcow2").write_text(json.dumps({
        "complete": True, "formatted": True, "user": ["scout", 1001, 1001], "tailscale": TAILNET_STATE,
        "home": {"profiles/research/Cookies": "signed in", ".local/share/containers/secrets.json": PIA_SECRET}}))
    lab.put_dom({"state": "running", "memory_kib": 8192 * 1024, "current_kib": 8192 * 1024, "vcpus": 2,
                 "channel": True, "autostart": True,
                 "disks": [{"target": "vda", "device": "disk", "source": str(pool / "browser-vm.qcow2"), "serial": ""},
                           {"target": "vdb", "device": "disk", "source": str(pool / "browser-vm-data.qcow2"),
                            "serial": "scout-data"}]})
    g = {"agent": True, "agent_enabled": True, "packages": vms.SETUP_PACKAGES + ("qemu-guest-agent",),
         "services": {s: "active" for s in vms.SETUP_SERVICES}, "hostkey": HOSTKEY_A,
         "users": {"scout": {"uid": 1001, "gid": 1001, "keys": [SCOUT_PUB]}},
         "setup": f"done 0 {vms.setup_hash(vms.scout_public_key(SimpleNamespace(identity_file=str(lab.key))))}",
         "home_on_data": True, "tailscale": TAILNET_STATE}
    g["packages"] = list(g["packages"])
    g.update(guest)
    lab.put_guest(g)
    lab.user_known.write_text(f"vm-a {HOSTKEY_A}\n")
    helper = lab.vm_home / ".local" / "bin" / "scout-browser"
    helper.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(HELPER, helper)
    helper.chmod(0o755)


def statuses(reports) -> dict[str, str]:
    return {n: f.status for n, f in reports[0].findings.items()}


def all_ok(reports) -> bool:
    return all(f.status == vms.OK for f in reports[0].findings.values()), {
        n: (f.status, f.evidence) for n, f in reports[0].findings.items() if f.status != vms.OK}


def repaired(reports) -> list[tuple[str, str]]:
    return [(a.repair, a.outcome) for a in reports[0].actions]


# -- the tables --------------------------------------------------------------------------------------------------

def test_the_tables_are_well_formed():
    names = [c.name for c in vms.DRIFT]
    assert len(names) == len(set(names))
    assert names[:2] == ["hypervisor", "domain"]
    brief = {"domain", "resources", "guest-agent", "ssh", "authorized-key", "host-key", "helper", "setup", "data-disk"}
    assert brief <= set(names)
    for i, c in enumerate(vms.DRIFT):
        assert c.meaning and callable(c.probe)
        assert all(n in names[:i] for n in c.needs), c.name          # it needs only checks before it
    repairs = [r.name for r in vms.REPAIRS]
    assert len(repairs) == len(set(repairs)) and repairs[-1] == "rebuild"
    src = Path(vms.__file__).read_text()
    called = {r for r in repairs if f', "{r}")' in src}
    assert called == set(repairs), set(repairs) - called              # a finding calls for every repair
    assert [r.name for r in vms.REPAIRS if r.disruptive] == ["set-resources", "move-home", "run-setup", "rebuild"]
    assert [r.name for r in vms.REPAIRS if not r.at_startup] == ["rebuild"]
    assert [w.name for w in vms.BOOTSTRAP] == ["agent", "channel", "virt-customize", "rebuild"]
    assert all(w.meaning and callable(w.why_not) and callable(w.run) for w in vms.BOOTSTRAP)
    assert set(vms.BACKENDS) == {"libvirt"}
    for method in ("state", "info", "start", "shutdown", "set_resources", "define", "attach_disk", "guest_exec",
                   "agent_ping", "vol_create", "vol_clone", "tools"):
        assert callable(getattr(Libvirt, method))
    for s in vms.SETTINGS:
        assert s.var.startswith("SCOUT_") and s.meaning


@pytest.mark.parametrize("name, script", [*vms.GUEST_SCRIPTS.items(), ("data-mount", vms.DATA_MOUNT),
                                          ("image", vms.IMAGE_SCRIPT), ("seed", vms.SEED_SCRIPT),
                                          ("helper", vms.INSTALL_HELPER)])
def test_every_script_scout_sends_is_valid_shell(name, script):
    r = subprocess.run(["/bin/sh", "-n", "-c", script], capture_output=True, text=True)
    assert r.returncode == 0, (name, r.stderr)


def test_every_drift_check_and_repair_is_reachable(lab):
    """Each check reports DRIFT in some state of the VM, and each repair runs in one (the cases below)."""
    seen_drift, seen_repair = set(), set()
    for case in DRIFT_CASES:
        healthy(lab)
        case.breaks(lab)
        before = vms.status()[0].before
        seen_drift |= {n for n, f in before.items() if f.status == vms.DRIFTED}
        shutil.rmtree(lab.hv)
        shutil.rmtree(lab.vm_home, ignore_errors=True)
        seen_repair.add(case.repair)
    assert seen_drift >= {c.name for c in vms.DRIFT} - {"hypervisor", "isolation"}, seen_drift
    assert seen_repair >= {r.name for r in vms.REPAIRS} - {"rebuild"}


# -- the declaration ---------------------------------------------------------------------------------------------

def test_the_shipped_declaration_loads_and_holds_placeholders_only():
    text = (ROOT / "config" / "vms.yaml").read_text()
    d = vms.load_vms(ROOT / "config" / "vms.yaml")
    assert not d.configured                                   # no hypervisor unless .env names one
    vm = d.vms["browser-vm"]
    assert vm.role == "browser" and vm.backend == "libvirt" and vm.browser_host == "browser-vm"
    assert vm.memory_mb == 8192 and vm.vcpus == 2 and vm.image.sha256 == (
        "ce8aacfc51dca2628edf87901336f21d0443bb9961d8523e727f33d76c2c77e2")
    assert "${SCOUT_HYPERVISOR_HOST:-}" in text and "${SCOUT_VM_DOMAIN:-browser-vm}" in text
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b|ts\.net|@", text.replace("${", ""))


@pytest.mark.parametrize("change, message", [
    (lambda r: r["vms"]["browser-vm"].update(memory_mb="lots"), "vms.browser-vm.memory_mb"),
    (lambda r: r["vms"]["browser-vm"].update(backend="xen"), "vms.browser-vm.backend"),
    (lambda r: r["vms"]["browser-vm"].update(role="mail"), "vms.browser-vm.role"),
    (lambda r: r["vms"]["browser-vm"].update(domain="-bad"), "vms.browser-vm.domain"),
    (lambda r: r["vms"]["browser-vm"].update(packages=["curl"]), "qemu-guest-agent"),
    (lambda r: r["images"]["ubuntu-24.04"].update(sha256="latest"), "images.ubuntu-24.04.sha256"),
    (lambda r: r["images"]["ubuntu-24.04"].update(url="http://x/y.img"), "images.ubuntu-24.04.url"),
    (lambda r: r["hypervisor"].update(host="-oProxyCommand=x"), "hypervisor.host"),
])
def test_a_bad_declaration_names_the_file_and_the_key(change, message, tmp_path):
    from scout.browser.config import expand_env
    raw = expand_env(yaml.safe_load((ROOT / "config" / "vms.yaml").read_text()))
    change(raw)
    with pytest.raises(ConfigError, match=re.escape(message)) as e:
        vms.parse_vms(raw, tmp_path / "vms.yaml")
    assert str(tmp_path / "vms.yaml") in str(e.value)


# -- each drift: found, repaired, and none the second time ------------------------------------------------------------

class Case(SimpleNamespace):
    pass


def _shut_off(lab):
    d = lab.dom()
    d["state"] = "shut off"
    lab.put_dom(d)


def _small(lab):
    d = lab.dom()
    d["memory_kib"] = d["current_kib"] = 4096 * 1024
    lab.put_dom(d)


def _no_key(lab):
    g = lab.guest()
    g["users"]["scout"]["keys"] = []
    lab.put_guest(g)


def _no_helper(lab):
    shutil.rmtree(lab.vm_home / ".local")


def _old_helper(lab):
    (lab.vm_home / ".local" / "bin" / "scout-browser").write_text(HELPER.read_text().replace(
        "def cmd_version", "# an older copy\n\n\ndef cmd_version"))


def _no_setup(lab):
    g = lab.guest()
    g["setup"] = "none"
    g["packages"].remove("brave-browser")
    g["services"]["scout-novnc"] = "inactive"
    lab.put_guest(g)


def _no_data_disk(lab):
    d = lab.dom()
    d["disks"] = [x for x in d["disks"] if x.get("serial") != "scout-data"]
    lab.put_dom(d)
    (lab.hv / "pools" / "default" / "browser-vm-data.qcow2").unlink()
    g = lab.guest()
    g["home_on_data"] = False
    g["home"] = {"profiles/research/Cookies": "signed in", ".local/share/containers/secrets.json": PIA_SECRET}
    lab.put_guest(g)


def _unknown_host_key(lab):
    lab.user_known.write_text("")


def _no_agent(lab):
    g = lab.guest()
    g["agent"] = g["agent_enabled"] = False
    g["packages"].remove("qemu-guest-agent")
    lab.put_guest(g)
    lab.tool("virt-customize")


DRIFT_CASES = [
    Case(name="domain", breaks=_shut_off, repair="start-domain"),
    Case(name="resources", breaks=_small, repair="set-resources"),
    Case(name="ssh", breaks=_no_key, repair="install-key"),
    Case(name="helper-missing", breaks=_no_helper, repair="update-helper"),
    Case(name="helper-old", breaks=_old_helper, repair="update-helper"),
    Case(name="setup", breaks=_no_setup, repair="run-setup"),
    Case(name="data-disk", breaks=_no_data_disk, repair="move-home"),
    Case(name="host-key", breaks=_unknown_host_key, repair="record-host-key"),
    Case(name="guest-agent", breaks=_no_agent, repair="bootstrap-agent"),
]


def test_a_healthy_vm_has_no_drift_and_repair_does_nothing(lab):
    healthy(lab)
    ok, bad = all_ok(vms.status())
    assert ok, bad
    reports = vms.repair()
    assert reports[0].actions == [] and all_ok(reports)[0]
    assert not {"start", "shutdown", "destroy", "define", "setmem", "vol-create-as"} & set(lab.virsh_verbs())


@pytest.mark.parametrize("case", DRIFT_CASES, ids=[c.name for c in DRIFT_CASES])
def test_each_drift_is_found_repaired_and_gone_the_second_time(lab, case):
    healthy(lab)
    case.breaks(lab)
    before = vms.status()[0].findings
    assert any(f.status == vms.DRIFTED and f.repair == case.repair for f in before.values()), before
    first = vms.repair()
    assert (case.repair, "ok") in repaired(first), first[0].lines()
    ok, bad = all_ok(first)
    assert ok, (bad, first[0].lines())
    second = vms.repair()
    assert second[0].actions == [], second[0].lines()
    assert all_ok(second)[0]
    log = vms.read_log()
    assert any(e["action"] == case.repair and e["outcome"] == "ok" and e["seconds"] >= 0 and e["why"] for e in log)


def test_resources_are_set_with_the_domain_shut_down_and_started_again(lab):
    healthy(lab)
    _small(lab)
    vms.repair()
    verbs = lab.virsh_verbs()
    assert verbs.index("shutdown") < verbs.index("setmaxmem") < verbs.index("start")
    d = lab.dom()
    assert d["memory_kib"] == d["current_kib"] == 8192 * 1024 and d["state"] == "running"


def test_a_shutdown_that_hangs_ends_in_destroy_within_its_limit(lab, monkeypatch):
    healthy(lab)
    _small(lab)
    d = lab.dom()
    d["shutdown_hangs"] = True
    lab.put_dom(d)
    clock = iter(range(0, 10_000, 30))
    monkeypatch.setattr(Libvirt, "__init__", _fast_clock(Libvirt.__init__, lambda: next(clock)))
    vms.repair()
    verbs = lab.virsh_verbs()
    assert verbs.index("shutdown") < verbs.index("destroy") < verbs.index("setmaxmem")


def _fast_clock(init, clock):
    def wrapped(self, hv, uri, **kw):
        init(self, hv, uri, sleep=lambda s: None, clock=clock)
    return wrapped


def test_the_helper_is_updated_without_root_over_scouts_own_ssh(lab):
    healthy(lab)
    _no_helper(lab)
    vms.repair()
    installed = lab.vm_home / ".local" / "bin" / "scout-browser"
    assert hashlib.sha256(installed.read_bytes()).hexdigest() == vms.helper_sha()
    guest_ops = [json.loads(ln)["op"] for ln in (lab.hv / "guest.log").read_text().splitlines()]
    assert set(guest_ops) <= {"facts"}                    # nothing as root for the helper
    argvs = [ln.split("\x1f") for ln in lab.argv_log.read_text().splitlines()]
    install = [a for a in argvs if any("scout-helper" in x for x in a)]
    assert install and all(a[a.index("--") + 1] == "scout@vm-a" for a in install)    # the everyday user
    for a in install:
        assert "BatchMode=yes" in a and "StrictHostKeyChecking=yes" in a and "IdentitiesOnly=yes" in a


def test_setup_runs_as_root_through_the_agent_with_the_repositorys_files(lab):
    healthy(lab)
    _no_setup(lab)
    vms.repair()
    run = lab.guest()["setup_runs"][-1]
    pub = vms.scout_public_key(SimpleNamespace(identity_file=str(lab.key)))
    assert run["hash"] == vms.setup_hash(pub)
    assert run["names"] == sorted([n for n, _ in vms.SETUP_FILES] + ["browser-vm/authorized_keys"])
    assert run["authorized_keys"].strip() == pub
    tar_files = {n: (ROOT / rel).read_bytes() for n, rel in vms.SETUP_FILES}
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(vms.setup_tar(pub))) as t:
        for n, data in tar_files.items():
            assert t.extractfile(n).read() == data          # the same bytes as SETUP.md §5.4 copies
    assert vms.setup_tar(pub) == vms.setup_tar(pub)          # deterministic: its sha256 names the setup


def test_a_setup_that_fails_reports_only_its_exit_and_log_location(lab, monkeypatch):
    healthy(lab)
    _no_setup(lab)
    monkeypatch.setenv("FAKE_SETUP_FAIL", "1")
    r = vms.repair()
    assert ("run-setup", "failed") in repaired(r)
    assert "exit 1" in r[0].actions[0].detail and "setup.log" in r[0].actions[0].detail
    assert "short123" not in str(r) + str(vms.read_log())
    assert r[0].findings["setup"].status == vms.DRIFTED


def test_moving_home_keeps_its_files_and_a_failed_copy_switches_nothing(lab, monkeypatch):
    healthy(lab)
    _no_data_disk(lab)
    monkeypatch.setenv("FAKE_MOVE_FAIL", "1")
    r = vms.repair()
    assert ("move-home", "failed") in repaired(r) and "both copies retained" in r[0].actions[0].detail
    assert lab.guest()["home"]["profiles/research/Cookies"] == "signed in"
    monkeypatch.delenv("FAKE_MOVE_FAIL")
    r = vms.repair()
    assert ("move-home", "ok") in repaired(r)
    assert lab.data()["home"]["profiles/research/Cookies"] == "signed in" and "home" not in lab.guest()
    attach = [c for c in lab.calls() if c[0] == "virsh" and c[3] == "attach-disk"][0]
    assert attach[attach.index("--serial") + 1] == "scout-data" and "--config" in attach and "--live" in attach


def test_a_host_key_read_through_the_agent_is_recorded_only_when_none_is_known(lab):
    healthy(lab)
    _unknown_host_key(lab)
    vms.repair()
    assert vms.known_key("vm-a") == HOSTKEY_A
    assert lab.user_known.read_text() == ""                  # the user's known_hosts is never touched
    host = doctor.browser_config(doctor.Context()).hosts["browser-vm"]
    assert any(o.startswith("UserKnownHostsFile=") and str(vms.known_hosts_path()) in o for o in host.ssh_opts)
    assert doctor._ssh_version(doctor.Context(), host).connected


def test_a_changed_host_key_on_a_vm_scout_did_not_rebuild_still_stops(lab):
    healthy(lab, hostkey=HOSTKEY_B)                          # the network presents another key than the known one
    r = vms.repair()
    hk = r[0].findings["host-key"]
    assert hk.status == vms.DRIFTED and hk.repair is None and "never accepts a changed key" in hk.evidence
    assert "record-host-key" not in [a.repair for a in r[0].actions]
    assert vms.known_key("vm-a") is None and lab.user_known.read_text() == f"vm-a {HOSTKEY_A}\n"
    host = doctor.browser_config(doctor.Context()).hosts["browser-vm"]
    assert not doctor._ssh_version(doctor.Context(), host).connected
    assert "host-key" in vms.doctor_result(doctor.Context())[1]


def test_a_changed_key_against_scouts_own_record_is_never_replaced_through_the_agent(lab):
    healthy(lab)
    lab.user_known.write_text("")
    vms.record_host_key("vm-a", HOSTKEY_B, "browser-vm", "a test: the key Scout knows")
    r = vms.repair()
    assert r[0].findings["host-key"].status == vms.DRIFTED and r[0].findings["host-key"].repair is None
    assert vms.known_key("vm-a") == HOSTKEY_B


# -- the modes, live tasks, undeclared domains -----------------------------------------------------------------------

def _startup_report(lab, failing=("vm-helper",)) -> SimpleNamespace:
    ctx = doctor.Context()
    for name in ("vm-ssh", "vm-helper"):
        ctx.results[name] = doctor.Result("FAIL" if name in failing else "OK", "x")
    return SimpleNamespace(ctx=ctx, notes=[f"{n}: was bad." for n in failing])


def test_report_mode_finds_and_reports_and_repairs_nothing(lab, monkeypatch):
    healthy(lab)
    _shut_off(lab)
    monkeypatch.setenv("SCOUT_VM_MANAGE", "report")
    out = vms.at_startup(_startup_report(lab, ("vm-ssh",)))
    assert out.pause is None and any("SCOUT_VM_MANAGE=report: nothing was repaired" in n for n in out.notes)
    assert "start" not in lab.virsh_verbs() and lab.dom()["state"] == "shut off"
    status, detail, fix = vms.doctor_result(doctor.Context())
    assert status == "WARN" and "domain" in detail and "python -m scout vm repair" in fix and "report" in fix
    assert "start" not in lab.virsh_verbs()


def test_off_checks_nothing(lab, monkeypatch, capsys):
    healthy(lab)
    _shut_off(lab)
    monkeypatch.setenv("SCOUT_VM_MANAGE", "off")
    out = vms.at_startup(_startup_report(lab, ("vm-ssh",)))
    assert out.notes == [] and out.pause is None
    assert vms.doctor_result(doctor.Context())[0] == "SKIP"
    assert scout.cli.main(["vm", "status"]) == 2 and "SCOUT_VM_MANAGE=off" in capsys.readouterr().err
    assert lab.calls() == []                                  # not one call reached the hypervisor


def test_a_bad_mode_is_refused_with_the_fix(lab, monkeypatch):
    monkeypatch.setenv("SCOUT_VM_MANAGE", "sometimes")
    with pytest.raises(vms.VmError, match="auto .*report or off"):
        vms.manage_mode()


def _live_task(lab) -> str:
    from scout import liveness
    folder = lab.tmp / "tasks" / "t-live"
    folder.mkdir(parents=True, exist_ok=True)
    liveness.write(folder)
    return "t-live"


def test_a_vm_a_live_task_uses_is_never_stopped_resized_or_rebuilt(lab, monkeypatch):
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(lab.tmp / "tasks"))
    healthy(lab)
    _small(lab)
    _live_task(lab)
    r = vms.repair()
    assert ("set-resources", "waits") in repaired(r) and "t-live" in r[0].actions[0].detail
    r = vms.repair(force_rebuild=True)
    assert ("rebuild", "waits") in repaired(r)
    assert not {"shutdown", "destroy", "undefine", "define", "setmem", "vol-clone"} & set(lab.virsh_verbs())
    assert lab.dom()["memory_kib"] == 4096 * 1024
    assert any(e["outcome"] == "waits" for e in vms.read_log())


def test_a_live_task_lets_the_harmless_repairs_run_and_setup_waits(lab, monkeypatch):
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(lab.tmp / "tasks"))
    healthy(lab)
    _no_helper(lab)
    _no_setup(lab)
    _live_task(lab)
    r = repaired(vms.repair())
    assert ("update-helper", "ok") in r and ("run-setup", "waits") in r
    assert "setup-start" not in (lab.hv / "guest.log").read_text()


def test_a_domain_that_is_not_declared_is_never_touched(lab):
    healthy(lab)
    other = lab.dom()
    other["state"] = "shut off"
    lab.put_dom(other, "someone-elses-vm")
    with pytest.raises(vms.VmError, match="not a VM declared"):
        vms.repair("someone-elses-vm")
    vms.repair()
    vms.repair(force_rebuild=True)
    for c in lab.calls():
        assert "someone-elses-vm" not in c, c
    assert lab.dom("someone-elses-vm")["state"] == "shut off"


# -- bootstrap -----------------------------------------------------------------------------------------------------

def test_bootstrap_by_virt_customize_shuts_down_installs_and_starts(lab):
    healthy(lab)
    _no_agent(lab)
    r = vms.repair()
    act = r[0].actions[0]
    assert act.repair == "bootstrap-agent" and act.outcome == "ok" and act.detail.startswith("virt-customize:")
    assert "agent: the agent does not answer" in act.detail                # the way before said why not
    calls = [c[0] for c in lab.calls()]
    verbs = lab.virsh_verbs()
    assert verbs.index("shutdown") < len(verbs) and "virt-customize" in calls and lab.dom()["state"] == "running"


def test_bootstrap_adds_a_missing_channel_and_uses_sudo_when_plain_fails(lab, monkeypatch):
    healthy(lab)
    _no_agent(lab)
    d = lab.dom()
    d["channel"] = False
    lab.put_dom(d)
    monkeypatch.setenv("FAKE_VIRT_CUSTOMIZE", "denied")
    monkeypatch.setenv("FAKE_SUDO", "yes")
    r = vms.repair()
    assert ("bootstrap-agent", "ok") in repaired(r)
    assert lab.dom()["channel"] and "attach-device" in lab.virsh_verbs()
    assert ["sudo", "-n", "virt-customize"] == [c for c in lab.calls() if c[0] == "sudo" and c[2] != "true"][0][:3]


def test_bootstrap_skips_each_way_with_its_reason_and_a_startup_never_rebuilds(lab):
    healthy(lab)
    _no_agent(lab)
    lab.tool("virt-customize", on=False)
    r = vms.repair(allow_rebuild=False)
    act = next(a for a in r[0].actions if a.repair == "bootstrap-agent")
    assert act.outcome == "needs-rebuild" and r[0].rebuild_needed
    assert "virt-customize: virt-customize is not installed on the hypervisor" in act.detail
    assert "rebuild: a task's startup never rebuilds" in act.detail
    assert "vol-clone" not in lab.virsh_verbs()


def test_bootstrap_without_agent_cannot_verify_attached_data(lab):
    healthy(lab)
    _no_agent(lab)
    lab.tool("virt-customize", on=False)
    lab.tool("cloud-localds")
    r = vms.repair()
    act = next(a for a in r[0].actions if a.repair == "bootstrap-agent")
    assert act.outcome == "failed" and "unverified" in act.detail
    assert "define" not in lab.virsh_verbs()


def test_a_way_that_does_not_apply_says_why(lab):
    healthy(lab)
    decl, ctxs = vms._contexts(None)
    c = ctxs[0]
    assert vms.BOOTSTRAP[0].why_not(c) is None                          # the agent answers: the first way applies
    assert "already has the agent's channel" in vms.BOOTSTRAP[1].why_not(c)
    c.flags["no-boot"] = True
    assert "did not boot" in vms.BOOTSTRAP[1].why_not(c)
    assert "did not boot" in vms.BOOTSTRAP[2].why_not(c)
    c.allow_rebuild = False
    assert "startup never rebuilds" in vms.BOOTSTRAP[3].why_not(c)


def test_an_agent_installed_without_its_channel_gets_the_channel_and_one_restart(lab):
    """Live, 2026-12-24: a VM made by hand had qemu-guest-agent installed and no virtio channel; Scout found no way
    to root. The channel way adds it, starts the domain again, and nothing else runs."""
    healthy(lab)
    d = lab.dom()
    d["channel"] = False
    lab.put_dom(d)
    lab.tool("virt-customize", on=False)
    r = vms.repair()
    act = next(a for a in r[0].actions if a.repair == "bootstrap-agent")
    assert act.outcome == "ok" and act.detail.startswith("channel:"), act.detail
    assert "agent: the agent does not answer" in act.detail
    verbs = lab.virsh_verbs()
    assert verbs.count("shutdown") == 1 and "attach-device" in verbs and "vol-clone" not in verbs
    assert lab.dom()["channel"] and lab.dom()["state"] == "running"
    assert all_ok(r)[0], all_ok(r)[1]


def test_a_working_vm_with_no_data_disk_is_never_rebuilt_by_a_repair(lab):
    """Live, 2026-12-24: with no way to root, `vm repair` went on to a rebuild of a working VM with no data disk
    (it would have lost the profiles, the PIA secrets and the tailnet identity); only the virsh version stopped it.
    A repair now says why and leaves it; `vm rebuild` is the person's or the job's explicit step."""
    healthy(lab)
    _no_agent(lab)
    lab.tool("virt-customize", on=False)
    lab.tool("cloud-localds")
    d = lab.dom()
    d["disks"] = [x for x in d["disks"] if x["serial"] != "scout-data"]
    lab.put_dom(d)
    r = vms.repair()
    act = next(a for a in r[0].actions if a.repair == "bootstrap-agent")
    assert act.outcome == "failed", act.detail
    assert "rebuild: the VM works over ssh and has no data disk" in act.detail
    assert "vol-clone" not in lab.virsh_verbs() and lab.dom()["state"] == "running"


def test_the_pool_s_volumes_are_read_from_virsh_s_table():
    from scout.vm_libvirt import parse_vol_list
    table = (" Name         Path\n----------------------------------------------\n"
             " disk.qcow2   /home/x/scout-vm/disk.qcow2\n seed.iso     /home/x/scout-vm/seed.iso\n\n")
    assert parse_vol_list(table) == ["disk.qcow2", "seed.iso"]
    assert parse_vol_list(" Name   Path\n--------------\n\n") == []


# -- rebuild -----------------------------------------------------------------------------------------------------

def test_a_rebuild_keeps_the_data_disk_and_knows_the_host_key_before_the_first_boot(lab, monkeypatch):
    healthy(lab)
    lab.tool("cloud-localds")
    seen = {}
    start = Libvirt.start

    def watched(self, domain):
        if "generation" not in seen and any(c[0] == "virsh" and c[3] == "define" for c in lab.calls()):
            seen["generation"] = True
            seen["known"] = vms.known_key("vm-a")
            seen["guest"] = lab.guest()
        return start(self, domain)
    monkeypatch.setattr(Libvirt, "start", watched)
    r = vms.repair("browser-vm", force_rebuild=True)
    assert ("rebuild", "ok") in repaired(r), r[0].lines()
    assert seen["guest"].get("firstboot") is True                      # the start was the new VM's first boot
    assert seen["known"] and seen["known"] != HOSTKEY_A                # Scout knew the new key before it
    g = lab.guest()
    assert g["hostkey"] == seen["known"] and g["home_on_data"]
    assert lab.data()["home"]["profiles/research/Cookies"] == "signed in"          # profiles and sign-ins survive
    assert lab.data()["home"][".local/share/containers/secrets.json"] == PIA_SECRET   # the PIA secrets too
    d = lab.dom()
    assert any(x.get("serial") == "scout-data" and x["source"].endswith("browser-vm-data.qcow2") for x in d["disks"])
    assert any(x["source"].endswith("/default/browser-vm-os-1.qcow2") for x in d["disks"])
    assert all(x["source"].startswith("/") for x in d["disks"] if x["source"])     # by file: QEMU's user gets them
    assert not (lab.hv / "pools" / "default" / "browser-vm-seed.iso").exists()      # it held the private key
    assert (lab.hv / "pools" / "default" / "browser-vm.qcow2").exists()             # the old OS disk is kept
    assert "old OS disk is kept" in r[0].actions[0].detail
    # the next ssh is strict and passes: the user's known_hosts still holds the old key, Scout's the new one
    host = doctor.browser_config(doctor.Context()).hosts["browser-vm"]
    assert doctor._ssh_version(doctor.Context(), host).connected
    argv = lab.argv_log.read_text().splitlines()[-1].split("\x1f")
    assert "StrictHostKeyChecking=yes" in argv and "BatchMode=yes" in argv
    assert all_ok(r)[0], all_ok(r)[1]
    keyfile = lab.home / "vm-keys" / "browser-vm" / "ssh_host_ed25519_key"
    assert keyfile.stat().st_mode & 0o777 == 0o600
    assert vms.built_by_scout("browser-vm")["generation"] == 1


def test_rebuild_retains_all_os_disks_for_recovery(lab):
    healthy(lab)
    lab.tool("cloud-localds")
    for _ in range(3):
        assert ("rebuild", "ok") in repaired(vms.repair(force_rebuild=True))
    vols = sorted(p.name for p in (lab.hv / "pools" / "default").iterdir())
    assert "browser-vm-os-3.qcow2" in vols and "browser-vm-os-2.qcow2" in vols
    assert "browser-vm-os-1.qcow2" in vols and "browser-vm.qcow2" in vols    # the person's disk is never deleted


def test_a_vm_that_is_gone_is_rebuilt_with_its_data_disk(lab):
    healthy(lab)
    lab.tool("cloud-localds")
    (lab.hv / "domains" / "browser-vm.json").unlink()
    r = vms.repair()
    assert [a.repair for a in r[0].actions][0] == "rebuild" and r[0].actions[0].outcome == "ok"
    assert "lost" not in r[0].actions[0].detail
    assert lab.data()["home"]["profiles/research/Cookies"] == "signed in"


def test_a_vm_without_a_data_disk_gets_one_before_its_rebuild(lab):
    healthy(lab)
    lab.tool("cloud-localds")
    _no_data_disk(lab)
    r = vms.repair(force_rebuild=True)
    assert ("rebuild", "ok") in repaired(r)
    assert lab.data()["home"]["profiles/research/Cookies"] == "signed in"
    assert "lost" not in r[0].actions[0].detail


def test_an_unreachable_vm_without_a_data_disk_is_rebuilt_saying_what_was_lost(lab):
    healthy(lab)
    lab.tool("cloud-localds")
    _no_data_disk(lab)
    g = lab.guest()
    g["agent"] = False
    lab.put_guest(g)
    r = vms.repair(force_rebuild=True)
    act = r[0].actions[0]
    assert act.outcome == "ok" and "lost" in act.detail and "PIA secrets" in act.detail and "§7.4" in act.detail


def test_a_rebuild_without_a_seed_tool_names_the_fix(lab):
    healthy(lab)
    r = vms.repair(force_rebuild=True)
    act = r[0].actions[0]
    assert act.outcome == "failed" and "cloud-image-utils or genisoimage" in act.detail
    assert "undefine" not in lab.virsh_verbs()                         # nothing was taken down first


def test_a_rebuild_refuses_an_image_whose_sha256_is_not_the_pinned_one(lab):
    healthy(lab)
    lab.tool("cloud-localds")
    (lab.tmp / "images" / "test.img").write_bytes(b"something else")
    r = vms.repair(force_rebuild=True)
    assert r[0].actions[0].outcome == "failed" and "not the pinned" in r[0].actions[0].detail
    assert "undefine" not in lab.virsh_verbs()


def test_the_user_data_holds_what_the_vm_needs(lab):
    spec = vms.load_vms().vms["browser-vm"]
    text = vms.user_data(spec, SCOUT_PUB, "-----BEGIN OPENSSH PRIVATE KEY-----\nx\n-----END OPENSSH PRIVATE KEY-----\n",
                         HOSTKEY_A)
    assert text.startswith("#cloud-config\n")
    doc = yaml.safe_load(text)
    assert doc["users"][0]["name"] == "scout" and doc["users"][0]["ssh_authorized_keys"] == [SCOUT_PUB]
    assert doc["ssh_pwauth"] is False and doc["disable_root"] is True and doc["ssh_genkeytypes"] == []
    assert doc["ssh_keys"]["ed25519_public"] == HOSTKEY_A
    assert "qemu-guest-agent" in doc["packages"]
    assert doc["bootcmd"][0][2] == vms.DATA_MOUNT
    assert any("qemu-guest-agent" in " ".join(c) for c in doc["runcmd"])


def test_the_domain_definition_keeps_the_data_disk_and_publishes_nothing():
    from scout.vm_libvirt import DomainSpec, domain_xml, parse_domain
    xml = domain_xml(DomainSpec("browser-vm", 8192, 2, "default", "browser-vm-os-1.qcow2", "browser-vm-data.qcow2",
                                "browser-vm-seed.iso", "default"))
    info = parse_domain(xml)
    assert info.memory_mb == info.max_memory_mb == 8192 and info.vcpus == 2 and info.channel
    assert info.data_disk().source == "default/browser-vm-data.qcow2" and info.data_disk().target == "vdb"
    assert info.os_disk().source == "default/browser-vm-os-1.qcow2"
    assert "<graphics" not in xml and "hostfwd" not in xml and "0.0.0.0" not in xml
    files = {v: f"/pool/{v}" for v in ("browser-vm-os-1.qcow2", "browser-vm-data.qcow2", "browser-vm-seed.iso")}
    by_file = parse_domain(domain_xml(DomainSpec("browser-vm", 8192, 2, "default", "browser-vm-os-1.qcow2",
                                                 "browser-vm-data.qcow2", "browser-vm-seed.iso", "default", "x86_64",
                                                 files)))
    assert by_file.os_disk().source == "/pool/browser-vm-os-1.qcow2"
    assert by_file.data_disk().source == "/pool/browser-vm-data.qcow2" and by_file.data_disk().target == "vdb"
    assert any(d.source == "/pool/browser-vm-seed.iso" and d.device == "cdrom" for d in by_file.disks)


# -- secrets -------------------------------------------------------------------------------------------------------

def test_no_secret_value_and_no_private_key_appears_in_any_log_record_error_or_argv(lab, capsys):
    healthy(lab)
    lab.tool("cloud-localds")
    _no_data_disk(lab)
    vms.repair()
    vms.repair(force_rebuild=True)
    scout.cli.main(["vm", "status", "--json"])
    printed = capsys.readouterr()
    private = (lab.home / "vm-keys" / "browser-vm" / "ssh_host_ed25519_key").read_text()
    body = "".join(private.splitlines()[1:-1])
    written = lab.everything_written() + printed.out + printed.err
    for secret in (PIA_SECRET, TAILNET_STATE, body[:40], "PRIVATE KEY", "not a real key"):
        hits = [m.start() for m in re.finditer(re.escape(secret), written)]
        own = written.count(private) * private.count(secret)              # the key file itself, in SCOUT_HOME
        assert len(hits) <= own, (secret, written[hits[0] - 200:hits[0] + 100] if hits else "")
    for line in lab.argv_log.read_text().splitlines():
        assert "PRIVATE KEY" not in line and PIA_SECRET not in line


def test_scrub_takes_out_keys_blobs_and_addresses():
    text = ("x -----BEGIN OPENSSH PRIVATE KEY-----\nabc\n-----END OPENSSH PRIVATE KEY----- y "
            + "A" * 300 + " at 192.168.122.7 and fe80::1:2:3:4 vm-a")
    out = vms.scrub(text)
    assert "PRIVATE" not in out.replace("<private key>", "") and "AAAA" not in out
    assert "192.168" not in out and "fe80" not in out and "vm-a" in out and "\n" not in out


# -- the startup check, the doctor, the command ----------------------------------------------------------------------

def test_the_startup_check_repairs_in_auto_and_runs_the_probes_again(lab):
    healthy(lab)
    _no_helper(lab)
    report = _startup_report(lab, ("vm-helper",))
    out = vms.at_startup(report)
    assert out.pause is None and out.repaired
    assert any("update-helper: ok" in n for n in out.notes)
    assert report.ctx.results["vm-helper"].status == "OK"              # N9's probe, asked again
    assert not any(n.startswith("vm-helper:") for n in report.notes)    # its old note is gone


def test_the_startup_check_stops_repairing_at_its_limit(lab):
    healthy(lab)
    _no_setup(lab)
    _no_helper(lab)
    out = vms.at_startup(_startup_report(lab, ("vm-helper",)), seconds=0.0)
    assert out.pause is None
    assert "setup-start" not in (lab.hv / "guest.log").read_text() if (lab.hv / "guest.log").exists() else True


def test_the_startup_check_never_rebuilds_and_pauses_route_down(lab, monkeypatch):
    healthy(lab)
    lab.tool("cloud-localds")
    (lab.hv / "domains" / "browser-vm.json").unlink()
    out = vms.at_startup(_startup_report(lab, ("vm-ssh",)))
    assert out.pause and "needs a rebuild" in out.pause and "python -m scout vm repair" in out.pause
    assert "vol-clone" not in lab.virsh_verbs() and "define" not in lab.virsh_verbs()
    # unattended (a scheduled session), the rebuild runs
    out = vms.at_startup(_startup_report(lab, ("vm-ssh",)), unattended=True)
    assert out.pause is None and any("rebuild: ok" in n for n in out.notes)


def test_a_run_whose_startup_needs_a_rebuild_pauses_route_down(lab, monkeypatch, capsys):
    from scout.task import TaskRecord

    def startup():
        scout.cli._startup["vm_pause"] = "the browser VM browser-vm needs a rebuild (domain)"
        return None
    monkeypatch.setattr(scout.cli, "startup_check", startup)
    monkeypatch.setattr(scout.cli, "Scout", lambda *a, **k: pytest.fail("the task must not run"), raising=False)
    code = scout.cli.main(["run", "--routes", "direct", "find something"])
    assert code == 1
    rec = TaskRecord.load(TaskRecord.list_ids()[-1])
    assert rec.status == "waiting" and rec.pause_reason == "route-down" and "needs a rebuild" in rec.report


def test_nothing_happens_at_startup_when_the_vm_probes_pass(lab):
    healthy(lab)
    _shut_off(lab)
    out = vms.at_startup(_startup_report(lab, ()))
    assert out.notes == [] and lab.calls() == []


def test_the_doctor_shows_the_drift_and_the_command(lab):
    healthy(lab)
    _no_helper(lab)
    status, detail, fix = vms.doctor_result(doctor.Context())
    assert status == "WARN" and "helper" in detail and "`python -m scout vm repair`" in fix
    assert "repairs it by itself at the next task's start" in fix
    assert "start" not in lab.virsh_verbs()
    probe = next(p for p in doctor.PROBES if p.name == "vm-manage")
    assert not probe.startup


def test_the_doctor_skips_without_a_hypervisor(lab, monkeypatch):
    monkeypatch.setenv("SCOUT_HYPERVISOR_HOST", "")
    status, detail, _ = vms.doctor_result(doctor.Context())
    assert status == "SKIP" and "SCOUT_HYPERVISOR_HOST" in detail


def test_the_vm_commands(lab, capsys):
    healthy(lab)
    _small(lab)
    assert scout.cli.main(["vm", "status"]) == 0
    out = capsys.readouterr().out
    assert "DRIFT   resources" in out and "(repair: set-resources)" in out
    assert scout.cli.main(["vm", "repair", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "PLANNED set-resources" in out
    assert not {"shutdown", "setmem", "start"} & set(lab.virsh_verbs())
    assert scout.cli.main(["vm", "repair", "browser-vm"]) == 0
    assert "OK      resources" in capsys.readouterr().out
    assert scout.cli.main(["vm", "repair", "nope"]) == 2


def test_without_a_hypervisor_the_commands_say_the_one_time_step(lab, monkeypatch, capsys):
    monkeypatch.setenv("SCOUT_HYPERVISOR_HOST", "")
    assert scout.cli.main(["vm", "status"]) == 2
    assert "SCOUT_HYPERVISOR_HOST" in capsys.readouterr().err


def test_an_unreachable_hypervisor_is_reported_with_its_cause(lab, monkeypatch):
    healthy(lab)
    monkeypatch.setenv("FAKE_SSH_SAY", "hv=publickey")
    r = vms.repair()
    assert r[0].actions == [] and "Permission denied (publickey)" in r[0].problem
    assert "authorized_keys on the hypervisor" in r[0].problem


# -- the helper's place, ssh options ---------------------------------------------------------------------------------

def test_the_helper_of_the_scout_user_is_called_first(tmp_path):
    from scout.browser import hosts
    host = SimpleNamespace(helper="/usr/local/bin/scout-browser")
    remote = hosts.helper_remote(host, "version")
    home = tmp_path / "home"
    (home / ".local" / "bin").mkdir(parents=True)
    mine = home / ".local" / "bin" / "scout-browser"
    mine.write_text("#!/bin/sh\necho user-copy \"$@\"\n")
    mine.chmod(0o755)
    r = subprocess.run(["/bin/sh", "-c", remote], capture_output=True, text=True, env={"HOME": str(home),
                                                                                      "PATH": "/usr/bin:/bin"})
    assert r.stdout.strip() == "user-copy version"
    mine.unlink()
    r = subprocess.run(["/bin/sh", "-c", remote], capture_output=True, text=True, env={"HOME": str(home),
                                                                                      "PATH": "/usr/bin:/bin"})
    assert r.returncode in (126, 127) and "/usr/local/bin/scout-browser" in r.stderr   # the configured one
    other = SimpleNamespace(helper="/opt/elsewhere/scout-browser")
    assert hosts.helper_remote(other, "status") == "/opt/elsewhere/scout-browser status"


def test_setup_sh_installs_the_helper_for_the_scout_user_and_links_it():
    text = (ROOT / "deploy" / "browser-vm" / "setup.sh").read_text()
    assert 'install -m 0755 -o "$SCOUT_USER" -g "$SCOUT_USER" "$HERE/scout-browser" "$HELPER_DIR/scout-browser"' in text
    assert 'ln -sfn "$HELPER_DIR/scout-browser" /usr/local/bin/scout-browser' in text
    assert "openssh-server" in text


def test_scouts_known_hosts_are_passed_only_for_a_host_it_recorded(lab):
    cfg = doctor.browser_config(doctor.Context())
    assert not any("UserKnownHostsFile" in o for o in cfg.hosts["browser-vm"].ssh_opts)
    vms.record_host_key("vm-a", HOSTKEY_A, "browser-vm", "test")
    opts = cfg.hosts["browser-vm"].ssh_opts
    value = next(o for o in opts if o.startswith("UserKnownHostsFile="))
    assert value.split("=", 1)[1].split() == [str(vms.known_hosts_path())]
    assert (vms.known_hosts_path().stat().st_mode & 0o777) == 0o600
    with pytest.raises(vms.VmError):
        vms.record_host_key("vm-a", "not a key", "browser-vm", "test")
    with pytest.raises(vms.VmError):
        vms.record_host_key("-oProxyCommand=x", HOSTKEY_A, "browser-vm", "test")


def test_old_records_and_the_old_browser_config_still_load():
    from scout.browser import load_browser_config
    cfg = load_browser_config(ROOT / "config" / "browsers.yaml")
    assert cfg.hosts["browser-vm"].helper == "/usr/local/bin/scout-browser"


def test_reading_scouts_vm_files_makes_nothing(tmp_path, monkeypatch):
    home = tmp_path / "not-yet"
    monkeypatch.setenv("SCOUT_HOME", str(home))
    assert vms.known_key("vm-a") is None and vms.known_hosts_opts("vm-a") == [] and vms.read_log() == []
    assert vms.built_by_scout("browser-vm") is None and not home.exists()
    vms.record_host_key("vm-a", HOSTKEY_A, "browser-vm", "test")
    assert (home.stat().st_mode & 0o777) == 0o700


def test_two_repairs_of_one_vm_never_run_at_once(lab):
    healthy(lab)
    with vms.repair_lock("browser-vm", 0):
        r = vms.repair(seconds=0.0)
    assert "another repair of browser-vm runs" in r[0].problem and r[0].actions == []


def test_without_a_hypervisor_the_startup_says_the_one_time_step(lab, monkeypatch):
    monkeypatch.setenv("SCOUT_HYPERVISOR_HOST", "")
    out = vms.at_startup(_startup_report(lab, ("vm-ssh",)))
    assert out.pause is None and any("SETUP.md §5.7" in n for n in out.notes) and lab.calls() == []


def test_a_rebuild_never_leaves_a_data_disk_it_was_not_told_about(lab):
    healthy(lab)
    lab.tool("cloud-localds")
    d = lab.dom()
    pool = lab.hv / "pools" / "default"
    (pool / "browser-vm-data.qcow2").rename(pool / "my-own-disk.qcow2")
    for x in d["disks"]:
        if x.get("serial") == "scout-data":
            x["source"] = str(pool / "my-own-disk.qcow2")
    lab.put_dom(d)
    r = vms.repair(force_rebuild=True)
    assert r[0].actions[0].outcome == "failed" and "my-own-disk.qcow2" in r[0].actions[0].detail
    assert "undefine" not in lab.virsh_verbs() and "vol-clone" not in lab.virsh_verbs()


def test_review_pin_excludes_user_keys_and_keeps_revocations(lab, monkeypatch):
    healthy(lab)
    monkeypatch.setenv("HOME", str(lab.tmp))
    (lab.tmp / ".ssh").mkdir()
    (lab.tmp / ".ssh/known_hosts").write_text(f"vm-a {HOSTKEY_A}\n@revoked * {HOSTKEY_B}\n")
    vms.record_host_key("vm-a", HOSTKEY_B, "browser-vm", "test")
    assert statuses(vms.status())["host-key"] == vms.DRIFTED
    assert (lab.home / "known_hosts.revoked").read_text() == f"@revoked * {HOSTKEY_B}\n"


def test_review_lease_covers_registration_and_guest_timeout(lab):
    from scout import liveness
    healthy(lab)
    folder = lab.tmp / "task"
    folder.mkdir()
    with vms.use_lease(maintenance=True):
        with pytest.raises(vms.VmError), liveness.running(folder):
            pytest.fail("registered during maintenance")
        assert not liveness.read(folder)
    with liveness.running(folder):
        with pytest.raises(vms.VmError), vms.use_lease(maintenance=True):
            pytest.fail("took a lease from a running task")
    pending = lab.home / "vm-browser-vm.pending"
    pending.write_text("move-home")
    lab.put_guest(dict(lab.guest(), moving=True))
    assert "still running" in vms.repair()[0].problem
    with pytest.raises(vms.VmError), liveness.running(folder):
        pytest.fail("registered during detached guest work")
    lab.put_guest(dict(lab.guest(), moving=False))
    assert not vms.repair()[0].problem and not pending.exists()


@pytest.mark.parametrize("live", [True, False])
def test_review_wrong_pool_or_live_disk_never_migrated(lab, live):
    healthy(lab, home_on_data=False)
    d = lab.dom()
    disks = [dict(x) for x in d["disks"]]
    disks[1]["source"] = "/other/browser-vm-data.qcow2"
    d["live_disks" if live else "disks"] = disks
    lab.put_dom(d)
    old = lab.data()
    assert vms.repair(force_rebuild=True)[0].actions[0].outcome == "failed"
    assert "move-home" not in (lab.hv / "guest.log").read_text()
    assert lab.data() == old and "shutdown" not in lab.virsh_verbs()


@pytest.mark.parametrize("fault", ["attach", "tailscale", "cache", "clone", "start", "cloud", "delete", "eject"])
def test_review_rebuild_faults_keep_recovery_disks(lab, monkeypatch, fault):
    healthy(lab)
    lab.tool("cloud-localds")
    pool = lab.hv / "pools/default"
    for name in ("browser-vm-os-1.qcow2", "browser-vm-seed.iso"):
        (pool / name).write_bytes(b"operator")
    original = lab.dom()["disks"][0]["source"]
    old_data = lab.data()
    if fault == "attach":
        lab.put_guest(dict(lab.guest(), home_on_data=False, home={"Cookies": "original"}))
        (pool / "browser-vm-data.qcow2").write_text("{}")
        old_data = {}
    elif fault == "tailscale":
        lab.put_guest(dict(lab.guest(), bad_mount=True))
    elif fault == "cache":
        (pool / vms.load_vms().vms["browser-vm"].image.volume).write_bytes(b"wrong")
    elif fault == "cloud":
        monkeypatch.setenv("FAKE_CLOUD_INIT", "error")
    else:
        monkeypatch.setenv("FAKE_FAIL_ONCE", {"clone": "vol-clone", "start": "start",
                                               "delete": "vol-delete", "eject": "change-media"}[fault])
    act = vms.repair(force_rebuild=True)[0].actions[0]
    assert act.outcome == "failed", act
    if fault in ("delete", "eject"):
        assert vms._read_state()["pending_seeds"]
        assert not vms.repair()[0].problem
    else:
        assert lab.dom()["disks"][0]["source"] == original and lab.dom()["state"] == "running"
        assert not vms.built_by_scout("browser-vm") and not vms.known_key("vm-a")
    assert not list(pool.glob("*-seed-*.iso"))
    assert lab.data() == old_data
    for name in ("browser-vm-os-1.qcow2", "browser-vm-seed.iso"):
        assert (pool / name).read_bytes() == b"operator"


def test_review_volume_paths_with_spaces_and_firmware(lab):
    from scout.vm_libvirt import parse_vol_list
    assert parse_vol_list(" Name      Path\n-------------------\n a b.img   /my pool/a b.img\n") == ["a b.img"]
    healthy(lab)
    _, (ctx,) = vms._contexts(None)
    ctx.backend.undefine("browser-vm")
    assert "--keep-nvram" in lab.calls()[0] and "--nvram" not in lab.calls()[0]


def test_interrupted_legacy_move_preserves_both_trees(tmp_path):
    """Run the actual guest shell up to the legacy backup check. No real device or mount."""
    home = tmp_path / "home/scout"
    home.mkdir(parents=True)
    backup = home.with_name("scout.before-data-disk")
    staged = tmp_path / "var/lib/scout-data/home"
    for folder in (backup, staged):
        folder.mkdir(parents=True)
        (folder / "Cookies").write_text("signed in")
    script = vms.GUEST_SCRIPTS["move-home"].replace("/home/$u", f"{tmp_path}/home/$u").replace(
        "/var/lib/", f"{tmp_path}/var/lib/").replace("/run/scout-move.lock", str(tmp_path / "lock"))
    script = script.replace('[ -b "$dev" ]', "true")
    stubs = f"""flock() {{ :; }}
readlink() {{ echo fake; }}
getent() {{ echo 'scout:x:1:1::{home}:/bin/sh'; }}
"""
    r = subprocess.run(["/bin/sh", "-c", stubs + script, "move", "scout", "no"], capture_output=True)
    assert r.returncode == 4 and b"legacy backup" in r.stderr
    assert [(folder / "Cookies").read_text() for folder in (backup, staged)] == ["signed in"] * 2


def test_mount_script_requires_both_binds_and_restores_subids(tmp_path):
    """Use a synthetic filesystem and stub all guest system operations."""
    m = tmp_path / "var/lib/scout-data"
    for folder in (m / "home", m / "tailscale", tmp_path / "etc", tmp_path / "run", tmp_path / "usr/local/sbin"):
        folder.mkdir(parents=True)
    (m / "complete").touch()
    (m / "user").write_text("scout 1234 1234\n")
    (tmp_path / "etc/fstab").touch()
    for name in ("subuid", "subgid"):
        (m / name).write_text("scout:420000:65536\nscout:520000:1000\n")
        (tmp_path / "etc" / name).write_text("other:100000:65536\nscout:200000:65536\n")
    script = vms.DATA_MOUNT.replace('[ -b "$dev" ]', '[ "$dev" = fake ]')
    for prefix in ("/var/lib/", "/etc", "/home/$u", "/run/", "/usr/local/"):
        script = script.replace(prefix, str(tmp_path) + prefix)
    stubs = """readlink() { [ "$FAIL" != device ] && echo fake; }
getent() { :; }
id() { echo 1234; }
systemctl() { :; }
mountpoint() { return 1; }
mount() { case "$*" in *tailscale) [ "$FAIL" != bind ];; *) return 0;; esac; }
findmnt() {
  case "$*" in
    *tailscale) if [ "$FAIL" = source ]; then echo other; else echo 'fake[/tailscale]'; fi;;
    */home/scout) echo 'fake[/home]';;
    *) echo fake;;
  esac
}
"""
    for fault in ("device", "bind", "source", ""):
        result = subprocess.run(["/bin/sh", "-c", stubs + script], env={**os.environ, "FAIL": fault},
                                capture_output=True, text=True)
        assert bool(result.returncode) == bool(fault), result.stderr
        assert (tmp_path / "run/scout-mounted").exists() == (not fault)
    for name in ("subuid", "subgid"):
        assert (tmp_path / "etc" / name).read_text() == "other:100000:65536\n" + (m / name).read_text()


def test_smoke_uses_only_a_new_browser_home(tmp_path):
    original = tmp_path / "profiles/smoke/Cookies"
    original.parent.mkdir(parents=True)
    original.write_text("signed in")
    script = (HELPER.parent / "setup.sh").read_text().split('say "Smoke test"')[1].split("if sudo")[0]
    stubs = """set -eu
SCOUT_USER=scout
sudo() {
    shift 2
    case "$1" in
      SCOUT_BROWSER_HOME=*) echo "$1" >> calls;;
      mktemp) mktemp -d "$PWD/tmp.XXXXXX";;
      rm) test "$4" != "$PWD"; rm -rf -- "$4";;
      *) exit 5;;
    esac
}
"""
    subprocess.run(["/bin/bash", "-c", stubs + script], cwd=tmp_path, check=True)
    calls = (tmp_path / "calls").read_text().splitlines()
    assert len(calls) == 2 and calls[0] == calls[1] and "tmp." in calls[0]
    assert original.read_text() == "signed in" and not list(tmp_path.glob("tmp.*"))


def test_seed_reconciliation_keeps_referenced_or_replaced_volume(lab):
    healthy(lab)
    _, (ctx,) = vms._contexts(None)
    seed = lab.hv / "pools/default/pending.iso"
    seed.write_text("first")
    vms._remember(ctx, seed.name, "seed")
    other = lab.dom()
    other["disks"].append(dict(device="cdrom", target="sda", source=f"default/{seed.name}"))
    lab.put_dom(other, "another")
    with pytest.raises(vms.VmError, match="still referenced"):
        vms._clean_seed(ctx)
    assert seed.read_text() == "first"
    seed.rename(seed.with_suffix(".original"))
    seed.write_text("operator")
    with pytest.raises(vms.VmError, match="identity changed"):
        vms._clean_seed(ctx)
    assert seed.read_text() == "operator" and "vol-delete" not in lab.virsh_verbs()


def test_unreadable_pin_never_falls_back_to_other_keys(tmp_path, monkeypatch):
    file = tmp_path / "not-a-directory"
    file.write_text("invalid home")
    monkeypatch.setenv("SCOUT_HOME", str(file))
    opts = vms.known_hosts_opts("vm-a")
    assert {"UserKnownHostsFile=none", "GlobalKnownHostsFile=none", "KnownHostsCommand=none"} <= set(opts)


@pytest.mark.parametrize("pinned", [False, True])
def test_interrupted_switch_recovers_before_seed_cleanup(lab, monkeypatch, pinned):
    healthy(lab)
    lab.tool("cloud-localds")
    vms.record_host_key("vm-a", HOSTKEY_A, "browser-vm", "original")
    original, data = lab.dom(), lab.data()

    def interrupted(*args):
        raise KeyboardInterrupt

    # Leave only durable state after define, before the first boot or any unwind.
    with monkeypatch.context() as m:
        if pinned:
            m.setattr(Libvirt, "start", interrupted)
        else:
            m.setattr(vms, "record_host_key", interrupted)
        m.setattr(vms, "_rollback", interrupted)
        with pytest.raises(KeyboardInterrupt):
            vms.repair(force_rebuild=True)
    state = vms._read_state()
    journal = state["rebuilds"]["browser-vm"]
    seed = Path(journal["seed"]["path"])
    assert seed.exists() and lab.dom()["state"] == "shut off"
    assert original["disks"][0]["source"] in journal["xml"]
    assert journal["generated"] != HOSTKEY_A
    assert vms.known_key("vm-a") == (journal["generated"] if pinned else HOSTKEY_A)
    replacement = lab.dom()
    changed = lab.dom()
    changed["disks"][0]["source"] = original["disks"][0]["source"]
    lab.put_dom(changed)
    assert "unexpected domain" in vms.repair()[0].problem
    assert lab.dom() == changed and seed.exists()
    lab.put_dom(replacement)
    with monkeypatch.context() as m:
        def fail_restore(*args):
            raise vms.VmError("cannot restore definition")
        m.setattr(Libvirt, "define", fail_restore)
        assert "cannot restore definition" in vms.repair()[0].problem
    assert seed.exists() and vms._read_state()["rebuilds"]["browser-vm"] == journal
    with pytest.raises(vms.VmError, match="maintenance"):
        with vms.use_lease():
            pass
    assert not vms.repair()[0].problem
    assert lab.dom()["disks"] == original["disks"] and lab.dom()["state"] == "running"
    assert lab.data() == data and vms.known_key("vm-a") == HOSTKEY_A
    assert not seed.exists() and not vms._read_state()["rebuilds"]
    with vms.use_lease():
        pass


def test_first_build_after_failed_image_fetch_creates_data_only_after_boot(lab):
    healthy(lab)
    lab.tool("cloud-localds")
    _no_data_disk(lab)
    (lab.hv / "domains/browser-vm.json").unlink()
    image = lab.tmp / "images/test.img"
    image.write_bytes(b"bad image")
    data = lab.hv / "pools/default/browser-vm-data.qcow2"
    assert "not the pinned" in vms.repair()[0].actions[0].detail
    assert not data.exists()
    image.write_bytes(IMAGE)
    result = vms.repair()[0]
    assert result.actions[0].outcome == "ok", result.lines()
    assert lab.data()["complete"] and lab.guest()["home_on_data"]


def test_first_build_never_formats_an_uncertain_disk(lab):
    healthy(lab)
    lab.tool("cloud-localds")
    (lab.hv / "domains/browser-vm.json").unlink()
    data = lab.hv / "pools/default/browser-vm-data.qcow2"
    data.write_bytes(b'{"unknown": "keep"}')
    _, (ctx,) = vms._contexts(None)
    vms._remember(ctx, data.name, "data")
    result = vms.repair()[0]
    assert "mount" in result.actions[0].detail
    assert data.read_bytes() == b'{"unknown": "keep"}'
    assert not (lab.hv / "domains/browser-vm.json").exists()


def test_unreachable_replacement_waits_for_clean_console_shutdown(lab, monkeypatch):
    healthy(lab)
    lab.tool("cloud-localds")
    old, data = lab.dom(), lab.data()

    def lost(*args):
        _no_agent(lab)
        raise KeyboardInterrupt

    monkeypatch.setattr(vms, "_wait_agent", lost)
    failed = vms.repair(force_rebuild=True)[0].actions[0]
    assert failed.outcome == "failed" and "hypervisor console" in failed.detail
    pending = lab.home / "vm-browser-vm.pending"
    assert pending.read_text() == "rebuild"
    replacement = lab.dom()
    journal = vms._read_state()["rebuilds"]["browser-vm"]
    seed = Path(journal["seed"]["path"])
    for guest in ({}, {"agent": True, "agent_enabled": True, "moving": True}):
        lab.put_guest(dict(lab.guest(), **guest))
        start = len(lab.virsh_verbs())
        problem = vms.repair()[0].problem
        assert "shut down cleanly" in problem and "vm repair" in problem
        assert not {"shutdown", "destroy", "undefine"} & set(lab.virsh_verbs()[start:])
        assert lab.dom() == replacement and seed.exists() and lab.data() == data
    lab.put_dom(dict(replacement, state="shut off"))
    assert not vms.repair()[0].problem
    assert lab.dom()["disks"] == old["disks"] and lab.data() == data and not seed.exists()
    assert not pending.exists()


@pytest.mark.parametrize("change", ["none", "after_attach", "replaced", "written", "before_identity"])
def test_first_build_interrupted_before_format(lab, monkeypatch, change):
    healthy(lab)
    lab.tool("cloud-localds")
    _no_data_disk(lab)
    (lab.hv / "domains/browser-vm.json").unlink()
    data = lab.hv / "pools/default/browser-vm-data.qcow2"

    def interrupt(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        if change == "before_identity":
            remember = vms._remember
            m.setattr(vms, "_remember", lambda c, v, k: interrupt() if k == "data" else remember(c, v, k))
        elif change == "after_attach":
            guest = vms.Context.guest

            def before_format(self, name, *args, **kwargs):
                if name == "move-home":
                    interrupt()
                return guest(self, name, *args, **kwargs)

            m.setattr(vms.Context, "guest", before_format)
        else:
            m.setattr(Libvirt, "attach_disk", interrupt)
        with pytest.raises(KeyboardInterrupt):
            vms.repair()
    assert data.exists() and not data.read_bytes()
    if change == "replaced":
        data.rename(data.with_suffix(".old"))
    if change not in ("none", "after_attach"):
        data.write_bytes(b'{"unknown": "keep"}')
    result = vms.repair()[0]
    if change in ("none", "after_attach"):
        assert result.actions[0].outcome == "ok", result.lines()
        assert lab.data()["complete"] and not vms._read_state()["initializing"]
    else:
        assert result.actions[0].outcome == "failed", result.lines()
        assert data.read_bytes() == b'{"unknown": "keep"}'


def test_rollback_shutdown_timeout_does_not_cut_power(lab):
    healthy(lab)
    lab.put_dom(dict(lab.dom(), shutdown_hangs=True))
    _, (ctx,) = vms._contexts(None)
    assert ctx.backend.shutdown(ctx.spec.domain, seconds=0, force=False) == "waiting"
    assert lab.dom()["state"] == "running" and "destroy" not in lab.virsh_verbs()


def test_retry_format_checks_all_bytes_before_authorizing_mkfs(tmp_path):
    """Run the guest's resume decision against an ordinary file. Stop before any filesystem commands."""
    disk = tmp_path / "device"
    script = vms.GUEST_SCRIPTS["move-home"]
    guard = script[script.index('if [ "$fresh" = resume ]'):script.index('if [ "$fresh" = yes ]')]
    stubs = """set -eu
dev=$1
fresh=resume
blkid() { echo "$label"; }
blockdev() { echo 8192; }
"""
    for contents, label, expected in ((bytes(8192), "", b"yes"), (bytes(8191) + b"x", "", b""),
                                      (bytes(8191), "", b""), (bytes(8192), "scout-data", b"no")):
        disk.write_bytes(contents)
        result = subprocess.run(["/bin/sh", "-c", stubs + guard + 'printf %s "$fresh"', "move", str(disk)],
                                env={**os.environ, "label": label}, capture_output=True)
        assert result.returncode == (0 if expected else 4) and result.stdout == expected
        assert disk.read_bytes() == contents
