"""V2 N13: the libvirt backend of Scout's VM management (scout/vms.py), reached through the hypervisor.

Everything below the VM's `scout` user goes through the hypervisor, never through the VM's own ssh: Scout logs in
there with its own key for it (SCOUT_HYPERVISOR_HOST, SCOUT_HYPERVISOR_USER, SCOUT_HYPERVISOR_KEY; ssh with
hosts.SSH_OPTS, the key with IdentitiesOnly, the host after "--", AGENTS.md rule 8) and runs `virsh` as a user in
the `libvirt` group. Root inside a VM is QEMU's guest agent (`virsh qemu-agent-command … guest-exec`, then
`guest-exec-status`: base64 output, an exit code, a time limit): no ssh into the VM as root, no password anywhere.
This adds no trust Scout does not already have: whoever controls the hypervisor controls the VM.

    hv = Hypervisor(host, user, key)
    lv = Libvirt(hv, uri)                 # state, info, start, shutdown, set_resources, define, attach_disk,
                                          # volumes, agent_ping, guest_exec

A guest command is a script Scout sends (scout/vms.py's GUEST_SCRIPTS), run by `/bin/sh -c` as root in the guest;
its standard input is `input-data`. A request goes on one command line (virsh takes the JSON as an argument), so a
file is sent in chunks of `CHUNK_BYTES` (scout/vms.py's `copy_in`). Nothing secret ever goes through a guest command:
the PIA secrets are never read, and a generated host key reaches a VM only in its cloud-init seed (sent on ssh's
standard input, never on a command line).
"""

from __future__ import annotations

import base64
import json
import re
import shlex
import subprocess
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Callable

AGENT_CHANNEL = "org.qemu.guest_agent.0"
DATA_SERIAL = "scout-data"           # the data disk's virtio serial: /dev/disk/by-id/virtio-scout-data in the guest
HV_SECONDS = 60.0                    # one ordinary virsh call through the hypervisor
EXEC_SECONDS = 300.0                 # one guest command, unless its caller says otherwise
POLL_SECONDS = 0.5                   # the first wait between guest-exec-status polls (doubles up to POLL_MAX)
POLL_MAX = 5.0
SHUTDOWN_SECONDS = 120.0             # a clean shutdown before `virsh destroy`
CHUNK_BYTES = 48 * 1024              # one guest-exec's input: its base64 stays far below Linux's 128 KiB per argument
MAX_OUTPUT = 4_000_000               # what Scout reads of a guest command's output


class HypervisorError(RuntimeError):
    """The hypervisor could not be reached or virsh failed; the message names the cause and the fix."""


class AgentError(HypervisorError):
    """The guest agent did not answer (not installed, no channel, the domain not running)."""


def parse_vol_list(text: str) -> list[str]:
    """`virsh vol-list --pool P`'s table: a " Name  Path" header, a line of dashes, then one row per volume."""
    lines = text.splitlines()
    rule = next((i for i, ln in enumerate(lines) if ln.strip() and set(ln.strip()) == {"-"}), None)
    names = []
    for ln in lines[rule + 1 if rule is not None else 0:]:
        row = ln.strip()
        if not row:
            continue
        name, sep, path = row.partition(" /")
        names.append(name.strip() if sep else row)
    return names


# -- the hypervisor ----------------------------------------------------------------------------------------------

@dataclass
class Hypervisor:
    host: str
    user: str
    key: str
    calls: list[str] = field(default_factory=list, repr=False)    # what was run there (names only, for the log)

    @property
    def target(self) -> str:
        return f"{self.user}@{self.host}" if self.user else self.host

    def argv(self, remote: str) -> list[str]:
        from .browser.hosts import SSH_OPTS
        import os
        key = os.path.expanduser(self.key)
        return ["ssh", *SSH_OPTS, "-i", key, "-o", "IdentitiesOnly=yes", "--", self.target, remote]

    def run(self, argv: list[str], *, data: bytes | None = None, timeout: float = HV_SECONDS,
            check: bool = True) -> subprocess.CompletedProcess:
        """One command on the hypervisor (its argv quoted for the remote shell). `data` goes on ssh's standard input
        (never on a command line). A failed ssh (exit 255) is a HypervisorError naming the cause; with `check`, any
        other non-zero exit is one too."""
        self.calls.append(argv[0] if argv[0] != "sh" else f"sh:{argv[3] if len(argv) > 3 else ''}")
        try:
            r = subprocess.run(self.argv(shlex.join(argv)), input=data,
                               stdin=None if data is not None else subprocess.DEVNULL, capture_output=True,
                               timeout=timeout)
        except subprocess.TimeoutExpired:
            raise HypervisorError(f"the hypervisor {self.host} did not finish `{argv[0]}` within {timeout:.0f}s; "
                                  "fix: run `python -m scout vm status` again") from None
        except OSError as e:
            raise HypervisorError(f"ssh could not be started ({e}); fix: install OpenSSH's client") from None
        if r.returncode == 255:
            raise HypervisorError(self._ssh_failed(r.stderr.decode(errors="replace")))
        if check and r.returncode != 0:
            raise HypervisorError(f"`{argv[0]} {argv[1] if len(argv) > 1 else ''}` failed on the hypervisor (exit "
                                  f"{r.returncode}): {_tail(r.stderr)}")
        return r

    def _ssh_failed(self, err: str) -> str:
        from . import doctor
        values = dict(host=self.host, target=self.target, key=self.key, user=self.user or "the user",
                      var="SCOUT_HYPERVISOR_HOST", what="sshd on the hypervisor", where=f"{self.host} port 22",
                      authorize=(f"add the public half of {self.key} to {self.user or 'your user'}'s authorized_keys "
                                 "on the hypervisor (docs/SETUP.md §5.7)"),
                      ssh_line=doctor.cmd("ssh", "-i", self.key, "--", self.target, "true"),
                      keyscan=doctor.cmd("ssh-keyscan", "-t", "ed25519", "--", self.host),
                      keygen=doctor.cmd("ssh-keygen", "-t", "ed25519", "-f", self.key, "-C", "scout-hypervisor"),
                      forget=doctor.cmd("ssh-keygen", "-R", self.host), presented="(see ssh's message)",
                      expected="(see ~/.ssh/known_hosts)",
                      console_fp="ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub", setup="docs/SETUP.md §5.7")
        hint = doctor.explain(err, "ssh", **values)
        last = (err.strip().splitlines() or ["no message"])[-1][:200]
        if hint is None:
            return (f"ssh to the hypervisor {self.target} failed ({last}); fix: run "
                    f"`{values['ssh_line']}` by hand to see why (docs/SETUP.md §5.7)")
        return f"ssh to the hypervisor {self.target} failed ({last}): {hint.cause}; fix: {hint.fix}"


def _tail(raw: bytes, n: int = 300) -> str:
    text = raw.decode(errors="replace").strip()
    return " | ".join(text.splitlines()[-3:])[-n:] or "no message"


# -- what a domain is --------------------------------------------------------------------------------------------

@dataclass
class Disk:
    target: str                      # vda, vdb, sda
    device: str                      # disk, cdrom
    source: str                      # a file path, or "pool/volume"
    serial: str = ""


@dataclass
class DomainInfo:
    memory_mb: int
    max_memory_mb: int
    vcpus: int
    channel: bool                    # the guest agent's virtio channel
    disks: list[Disk]
    xml: str = field(default="", repr=False)

    def disk(self, target: str) -> Disk | None:
        return next((d for d in self.disks if d.target == target), None)

    def data_disk(self) -> Disk | None:
        return next((d for d in self.disks if d.serial == DATA_SERIAL), None)

    def os_disk(self) -> Disk | None:
        return next((d for d in self.disks if d.device == "disk" and d.serial != DATA_SERIAL), None)


def _kib(el: ET.Element | None) -> int:
    if el is None or not (el.text or "").strip():
        return 0
    unit = (el.get("unit") or "KiB").lower()
    n = int(el.text.strip())
    return {"kib": n, "k": n, "mib": n * 1024, "m": n * 1024, "gib": n * 1024 * 1024, "g": n * 1024 * 1024,
            "b": n // 1024, "bytes": n // 1024}.get(unit, n)


def parse_domain(xml: str) -> DomainInfo:
    root = ET.fromstring(xml)
    disks = []
    for d in root.findall("./devices/disk"):
        src = d.find("source")
        target = d.find("target")
        if src is None:
            source = ""
        elif src.get("file"):
            source = src.get("file")
        elif src.get("volume"):
            source = f"{src.get('pool')}/{src.get('volume')}"
        else:
            source = src.get("dev") or ""
        serial = d.find("serial")
        disks.append(Disk(target.get("dev") if target is not None else "", d.get("device", "disk"), source,
                          (serial.text or "").strip() if serial is not None else ""))
    channel = any((c.find("target") is not None and c.find("target").get("name") == AGENT_CHANNEL)
                  for c in root.findall("./devices/channel"))
    vcpu = root.find("vcpu")
    current = root.find("currentMemory")
    return DomainInfo(memory_mb=_kib(current if current is not None else root.find("memory")) // 1024,
                      max_memory_mb=_kib(root.find("memory")) // 1024,
                      vcpus=int((vcpu.text or "0").strip()) if vcpu is not None else 0,
                      channel=channel, disks=disks, xml=xml)


@dataclass(frozen=True)
class DomainSpec:
    """What a rebuild defines (from config/vms.yaml)."""
    name: str
    memory_mb: int
    vcpus: int
    pool: str
    os_volume: str
    data_volume: str | None             # first build attaches a fresh disk after cloud-init
    seed_volume: str | None
    network: str
    arch: str = "x86_64"
    paths: dict[str, str] = field(default_factory=dict)    # volume -> its file (vol_path): disks named by file


def _disk(s: DomainSpec, volume: str, inner: str, device: str = "disk") -> str:
    """One disk element. By its file when known (live, 2026-12-24: on the hypervisor, libvirt left `type='volume'`
    disks of a new domain owned by root with mode 0600 and QEMU could not open them; named by file, libvirt hands them
    to QEMU's user at the start, as attach_disk's disks always were), else by pool and volume."""
    q = _xml_attr
    path = s.paths.get(volume)
    source = f"<source file={q(path)}/>" if path else f"<source pool={q(s.pool)} volume={q(volume)}/>"
    return f"<disk type={q('file' if path else 'volume')} device={q(device)}>{inner.replace('{source}', source)}</disk>"


def domain_xml(s: DomainSpec) -> str:
    """The libvirt definition of a VM Scout builds: its OS disk, the data disk (virtio serial scout-data), the
    cloud-init seed as a cdrom, one virtio NIC on the declared network, the guest agent's channel, a serial console
    and no graphics. Nothing listens anywhere: the VM's own services bind its loopback (rule 6)."""
    q = _xml_attr
    data = ("    " + _disk(s, s.data_volume, "<driver name='qemu' type='qcow2'/>{source}"
                          f"<target dev='vdb' bus='virtio'/><serial>{DATA_SERIAL}</serial>") + "\n"
            if s.data_volume else "")
    seed = ("    " + _disk(s, s.seed_volume, "<driver name='qemu' type='raw'/>{source}<target dev='sda' bus='sata'/>"
                                         "<readonly/>", "cdrom") + "\n" if s.seed_volume else "")
    kib = s.memory_mb * 1024
    machine = "q35" if s.arch == "x86_64" else "virt"
    return f"""<domain type='kvm'>
  <name>{_xml_text(s.name)}</name>
  <memory unit='KiB'>{kib}</memory>
  <currentMemory unit='KiB'>{kib}</currentMemory>
  <vcpu placement='static'>{s.vcpus}</vcpu>
  <os><type arch={q(s.arch)} machine={q(machine)}>hvm</type><boot dev='hd'/></os>
  <features><acpi/><apic/></features>
  <cpu mode='host-passthrough'/>
  <clock offset='utc'/>
  <on_poweroff>destroy</on_poweroff>
  <on_reboot>restart</on_reboot>
  <on_crash>destroy</on_crash>
  <devices>
    {_disk(s, s.os_volume, "<driver name='qemu' type='qcow2'/>{source}<target dev='vda' bus='virtio'/>")}
{data}{seed}    <interface type='network'><source network={q(s.network)}/><model type='virtio'/></interface>
    <channel type='unix'><target type='virtio' name='{AGENT_CHANNEL}'/></channel>
    <serial type='pty'/>
    <console type='pty'/>
    <rng model='virtio'><backend model='random'>/dev/urandom</backend></rng>
  </devices>
</domain>
"""


def _xml_attr(v: str | None) -> str:
    return "'" + str(v).replace("&", "&amp;").replace("<", "&lt;").replace("'", "&apos;") + "'"


def _xml_text(v: str) -> str:
    return v.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


CHANNEL_XML = f"<channel type='unix'><target type='virtio' name='{AGENT_CHANNEL}'/></channel>"


# -- the backend -------------------------------------------------------------------------------------------------

# A short shell wrapper for a file Scout sends on ssh's standard input (a domain definition, a device): virsh reads a
# file, never a command-line argument, so nothing of it is in the hypervisor's process list.
WITH_STDIN = 'set -e; f=$(mktemp); trap \'rm -f "$f"\' EXIT; cat > "$f"; "$@" "$f"'


class Libvirt:
    """The libvirt backend (BACKENDS["libvirt"] in scout/vms.py). Every method is one or a few `virsh -c <uri>`
    calls on the hypervisor; each takes a time limit; errors are HypervisorError (AgentError for the agent)."""

    name = "libvirt"

    def __init__(self, hv: Hypervisor, uri: str, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic):
        self.hv, self.uri, self.sleep, self.clock = hv, uri, sleep, clock

    def virsh(self, *args: str, data: bytes | None = None, timeout: float = HV_SECONDS,
              check: bool = True) -> subprocess.CompletedProcess:
        return self.hv.run(["virsh", "-c", self.uri, *args], data=data, timeout=timeout, check=check)

    def _virsh_file(self, data: bytes, *args: str, timeout: float = HV_SECONDS) -> subprocess.CompletedProcess:
        return self.hv.run(["sh", "-c", WITH_STDIN, "scout-virsh", "virsh", "-c", self.uri, *args], data=data,
                           timeout=timeout)

    # -- state ---------------------------------------------------------------------------------------------------
    def domains(self) -> list[str]:
        r = self.virsh("list", "--all", "--name")
        return [ln.strip() for ln in r.stdout.decode(errors="replace").splitlines() if ln.strip()]

    def state(self, domain: str) -> str:
        """running, shut off, paused, … or missing."""
        r = self.virsh("domstate", domain, check=False)
        if r.returncode != 0:
            err = r.stderr.decode(errors="replace")
            if re.search(r"failed to get domain|Domain not found|no domain with matching name", err, re.I):
                return "missing"
            raise HypervisorError(f"virsh domstate {domain} failed on the hypervisor: {_tail(r.stderr)}; fix: check "
                                  "that the hypervisor user is in the libvirt group (`virsh -c qemu:///system list` "
                                  "there)")
        return r.stdout.decode(errors="replace").strip().splitlines()[0].strip() if r.stdout.strip() else "unknown"

    def info(self, domain: str, *, live: bool = False) -> DomainInfo:
        opts = [] if live else ["--inactive"]
        return parse_domain(self.virsh("dumpxml", *opts, domain).stdout.decode(errors="replace"))

    # -- power -----------------------------------------------------------------------------------------------------
    def start(self, domain: str) -> None:
        st = self.state(domain)
        if st == "running":
            return
        if st == "paused":
            self.virsh("resume", domain)
            return
        self.virsh("start", domain)

    def shutdown(self, domain: str, seconds: float = SHUTDOWN_SECONDS, *, force: bool = True) -> str:
        """A clean shutdown within `seconds`, else `virsh destroy` (a power-off: the guest's disks are as after a
        power cut). How it ended: "was-off", "clean", "destroyed", or "waiting" when force=False."""
        if self.state(domain) in ("shut off", "missing"):
            return "was-off"
        self.virsh("shutdown", domain, check=False)
        end = self.clock() + seconds
        while self.clock() < end:
            if self.state(domain) == "shut off":
                return "clean"
            self.sleep(2.0)
        if not force:
            return "waiting"
        self.virsh("destroy", domain, check=False)
        return "destroyed"

    # -- definition --------------------------------------------------------------------------------------------------
    def set_resources(self, domain: str, memory_mb: int, vcpus: int) -> None:
        """Memory and vCPUs in the domain's definition (applied at its next start: the caller shuts it down first)."""
        kib = str(memory_mb * 1024)
        self.virsh("setmaxmem", domain, kib, "--config")
        self.virsh("setmem", domain, kib, "--config")
        self.virsh("setvcpus", domain, str(vcpus), "--config", "--maximum")
        self.virsh("setvcpus", domain, str(vcpus), "--config")

    def add_channel(self, domain: str) -> None:
        self._virsh_file(CHANNEL_XML.encode(), "attach-device", domain, "--config", "--file")

    def define(self, xml: str) -> None:
        self._virsh_file(xml.encode(), "define", "--file")

    def undefine(self, domain: str) -> None:
        """The definition only: every volume stays (the data disk above all)."""
        self.virsh("undefine", domain, "--keep-nvram", check=False)
        if self.state(domain) != "missing":
            self.virsh("undefine", domain)

    def autostart(self, domain: str) -> None:
        self.virsh("autostart", domain)

    def attach_disk(self, domain: str, pool: str, volume: str, target: str = "vdb") -> None:
        path = self.vol_path(pool, volume)
        if path is None:
            raise HypervisorError(f"the volume {volume} is not in the pool {pool}")
        args = ["attach-disk", domain, path, target, "--driver", "qemu", "--subdriver", "qcow2", "--targetbus",
                "virtio", "--serial", DATA_SERIAL, "--config"]
        if self.state(domain) == "running":
            args.append("--live")
        self.virsh(*args)

    def eject(self, domain: str, target: str = "sda", *, live: bool = False) -> None:
        self.virsh("change-media", domain, target, "--eject", "--live" if live else "--config", "--force")

    # -- volumes -------------------------------------------------------------------------------------------------------
    def volumes(self, pool: str) -> list[str]:
        """The pool's volume names. virsh's vol-list has no --name (only list and pool-list do): its table is read,
        the name being each row less its path (the last column)."""
        r = self.virsh("vol-list", "--pool", pool)
        return parse_vol_list(r.stdout.decode(errors="replace"))

    def vol_path(self, pool: str, volume: str) -> str | None:
        r = self.virsh("vol-path", "--pool", pool, volume, check=False)
        return r.stdout.decode(errors="replace").strip() or None if r.returncode == 0 else None

    def vol_create(self, pool: str, volume: str, size_gb: int, fmt: str = "qcow2") -> None:
        self.virsh("vol-create-as", pool, volume, f"{size_gb}G", "--format", fmt)

    def vol_clone(self, pool: str, source: str, volume: str, timeout: float = 900.0) -> None:
        self.virsh("vol-clone", "--pool", pool, source, volume, timeout=timeout)

    def vol_resize(self, pool: str, volume: str, size_gb: int) -> None:
        self.virsh("vol-resize", "--pool", pool, volume, f"{size_gb}G")

    def vol_delete(self, pool: str, volume: str) -> None:
        self.virsh("vol-delete", "--pool", pool, volume)

    # -- the guest agent -------------------------------------------------------------------------------------------------
    def agent(self, domain: str, command: dict, *, timeout: float = 20.0) -> Any:
        r = self.virsh("qemu-agent-command", domain, "--timeout", str(max(1, int(timeout))),
                       json.dumps(command, separators=(",", ":")), timeout=timeout + HV_SECONDS, check=False)
        if r.returncode != 0:
            err = _tail(r.stderr)
            raise AgentError(f"the guest agent of {domain} did not answer ({err})")
        try:
            return json.loads(r.stdout.decode(errors="replace") or "{}").get("return")
        except ValueError:
            raise AgentError(f"the guest agent of {domain} answered something that is not JSON") from None

    def agent_ping(self, domain: str, timeout: float = 10.0) -> str | None:
        """None when the agent answers; else why not."""
        try:
            self.agent(domain, {"execute": "guest-ping"}, timeout=timeout)
            return None
        except AgentError as e:
            return str(e)

    def guest_exec(self, domain: str, script: str, args: list[str], *, data: bytes | None = None,
                   timeout: float = EXEC_SECONDS) -> tuple[int, bytes, bytes]:
        """`/bin/sh -c script name args…` as root in the guest, `data` on its standard input; (exit code, out, err).
        A command still running at the time limit is left running there (its caller reads its state later)."""
        arguments: dict[str, Any] = {"path": "/bin/sh", "arg": ["-c", script, "scout-guest", *args],
                                     "capture-output": True}
        if data is not None:
            arguments["input-data"] = base64.b64encode(data).decode()
        started = self.agent(domain, {"execute": "guest-exec", "arguments": arguments})
        pid = (started or {}).get("pid")
        if not isinstance(pid, int):
            raise AgentError(f"the guest agent of {domain} started no command")
        end = self.clock() + timeout
        wait = POLL_SECONDS
        while True:
            st = self.agent(domain, {"execute": "guest-exec-status", "arguments": {"pid": pid}}) or {}
            if st.get("exited"):
                out = base64.b64decode(st.get("out-data") or "")[:MAX_OUTPUT]
                err = base64.b64decode(st.get("err-data") or "")[:MAX_OUTPUT]
                code = st.get("exitcode")
                return (code if isinstance(code, int) else (128 + int(st.get("signal") or 0))), out, err
            if self.clock() >= end:
                raise AgentError(f"a command in {domain} did not finish within {timeout:.0f}s (it goes on there)")
            self.sleep(wait)
            wait = min(POLL_MAX, wait * 2)

    # -- the hypervisor's own tools --------------------------------------------------------------------------------------
    def tools(self) -> dict[str, bool]:
        """Which commands the hypervisor has (scout/vms.py's tables choose by them), and whether `sudo -n` works."""
        names = ("virt-customize", "cloud-localds", "genisoimage", "mkisofs", "xorriso", "curl", "sha256sum")
        script = ('for c in "$@"; do if command -v "$c" >/dev/null 2>&1; then echo "$c=yes"; else echo "$c=no"; fi; '
                  'done; if sudo -n true >/dev/null 2>&1; then echo sudo=yes; else echo sudo=no; fi')
        r = self.hv.run(["sh", "-c", script, "scout-tools", *names], check=False)
        out = {}
        for line in r.stdout.decode(errors="replace").splitlines():
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip() == "yes"
        return out
