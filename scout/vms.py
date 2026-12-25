"""V2 N13: Scout manages its own VMs. The person sets up the hypervisor once (a user in its `libvirt` group and a key
for Scout: docs/SETUP.md §5.7); after that Scout finds what drifted on the VMs it declares and repairs it itself.

    python -m scout vm status [name]             # every check: OK, DRIFT or UNKNOWN, the evidence, the repair
    python -m scout vm repair [name] [--dry-run] # the repairs, in order, each idempotent (dry run: what it would do)
    python -m scout vm rebuild <name>            # a fresh OS disk from the pinned image; the same data disk

Two paths, two keys. Scout's everyday key on the VM (SCOUT_SSH_KEY, the `scout` user) stays unprivileged. Everything
below the `scout` user goes through the hypervisor (scout/vm_libvirt.py: its own key, rule 8's options) and, inside
the VM, through QEMU's guest agent as root: no ssh as root, no password anywhere.

The VMs are declared in config/vms.yaml (placeholders only; SCOUT_VMS_FILE names another file). Four tables carry
what varies (AGENTS.md §5):

- BACKENDS: one class per way VMs are run (libvirt now).
- DRIFT: one ordered table of checks, each (name, meaning, probe(Context) -> Finding: OK / DRIFT / UNKNOWN with the
  evidence and the repair it calls for, needs). The checks of the browser VM's ssh, host key and helper read N9's
  own answer (scout/doctor.py `_ssh_version`): never a second way to check the same thing.
- REPAIRS: what each drift does, in order, each idempotent (`disruptive`: it stops, resizes or rebuilds the VM, so it
  waits for the live tasks that use it; `at_startup`: a task's startup may run it).
- BOOTSTRAP: the ways to reach root on a VM with no guest agent yet, tried in order (each says why it does not apply).

The autonomy doctrine (SCOUT_VM_MANAGE): `auto` (default) repairs drift and says what it did; `report` finds and
reports; `off` checks nothing. Nothing asks the person. The limits: never stop, reboot, resize or rebuild a VM a live
task uses; never touch a domain that is not declared; never read a secret's value (the PIA podman secrets, the
tailnet's state, a key's private half are never read, copied out, logged or put on a command line); never weaken the
VM's isolation (rule 6); never accept a host key except one Scout generated for a VM it builds, or one read through
the guest agent (the hypervisor's authenticated channel) when none is known. A changed host key still stops. Every
action is one line in $SCOUT_HOME/vms.log.
"""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

import yaml

from .config import ROOT
from .vm_libvirt import (AgentError, DomainInfo, DomainSpec, Hypervisor, HypervisorError, Libvirt, CHUNK_BYTES,
                         domain_xml)

DEFAULT_FILE = ROOT / "config" / "vms.yaml"
REPO_HELPER = ROOT / "deploy" / "browser-vm" / "scout-browser"
OK, DRIFTED, UNKNOWN = "OK", "DRIFT", "UNKNOWN"    # a Finding's status
MODES = ("auto", "report", "off")
MANAGE_VAR = "SCOUT_VM_MANAGE"

LOG_FILE = "vms.log"                 # in SCOUT_HOME: one line per action
STATE_FILE = "vms.json"              # in SCOUT_HOME: what Scout built (generation, when, the host key's fingerprint)
KNOWN_HOSTS = "known_hosts"          # in SCOUT_HOME: host keys Scout knows (passed with -o UserKnownHostsFile=)
KEYS_DIR = "vm-keys"                 # in SCOUT_HOME: the host key pairs Scout generated (0600)

STARTUP_REPAIR_SECONDS = 900.0       # a task's startup repairs within this, then the probes run again
BOOT_SECONDS = 600.0                 # after a start: the guest agent (or ssh) answering
CLOUD_INIT_SECONDS = 1800.0          # a rebuilt VM's first boot: cloud-init done (packages from the network)
SETUP_SECONDS = 3600.0               # setup.sh as root through the agent (Brave, podman, the desktop image)
SETUP_POLL_SECONDS = 10.0
IMAGE_SECONDS = 1800.0               # the base image downloaded and checked on the hypervisor
CUSTOMIZE_SECONDS = 900.0            # virt-customize installing the guest agent
MOVE_HOME_SECONDS = 1800.0           # /home/scout copied to the data disk and checked
HELPER_SECONDS = 60.0
FACTS_SECONDS = 60.0
DATA_DEVICE_SECONDS = 30.0           # a data disk just attached showing up in the guest
MAX_ROUNDS = 12                      # repair rounds of one VM (each repair runs at most once a run)


class VmError(RuntimeError):
    """A declaration, a setting or a repair could not be used; the message names the cause and the fix."""


# -- settings --------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Setting:
    var: str
    default: str
    meaning: str


SETTINGS: tuple[Setting, ...] = (
    Setting(MANAGE_VAR, "auto", "auto: Scout repairs drift by itself and says what it did; report: finds and reports, "
                                "repairs nothing; off: checks nothing"),
    Setting("SCOUT_HYPERVISOR_HOST", "", "the machine the VMs run on (libvirt); empty: Scout cannot manage its VMs"),
    Setting("SCOUT_HYPERVISOR_USER", "", "Scout's user there, in its libvirt group"),
    Setting("SCOUT_HYPERVISOR_KEY", "~/.ssh/scout_hypervisor_ed25519", "Scout's own key for that user"),
    Setting("SCOUT_VMS_FILE", "", "another file than config/vms.yaml"),
)


def _env(var: str) -> str:
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env", override=False)
    default = next((s.default for s in SETTINGS if s.var == var), "")
    return (os.environ.get(var) or default).strip()


def manage_mode() -> str:
    mode = _env(MANAGE_VAR).lower() or "auto"
    if mode not in MODES:
        raise VmError(f"{MANAGE_VAR}={mode[:20]!r} is not one of {', '.join(MODES)}; fix: set {MANAGE_VAR} in .env "
                      "to auto (the default), report or off")
    return mode


# -- the declaration (config/vms.yaml) ---------------------------------------------------------------------------

ROLES = {"browser": "the browser VM: Scout's browsers, its disposable desktop and its VPN containers; its ssh host is "
                    "config/browsers.yaml's `browser_host`"}
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
VOLUME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")
URI_RE = re.compile(r"^[a-z][a-z0-9+]*://[A-Za-z0-9._@:/?=&-]*$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9.+-]{0,63}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
ARCHES = ("x86_64", "aarch64")


@dataclass(frozen=True)
class Image:
    name: str
    url: str
    sha256: str

    @property
    def volume(self) -> str:
        return f"scout-base-{self.sha256[:12]}.img"


@dataclass(frozen=True)
class HypervisorSpec:
    host: str
    user: str
    key: str


@dataclass(frozen=True)
class VmSpec:
    name: str
    role: str
    backend: str
    uri: str
    domain: str
    browser_host: str
    memory_mb: int
    vcpus: int
    os_disk_gb: int
    image: Image
    pool: str
    network: str
    arch: str
    data_volume: str
    data_gb: int
    user: str
    hostname: str
    packages: tuple[str, ...]

    def os_volume(self, generation: int) -> str:
        return f"{self.domain}-os-{generation}.qcow2"

    @property
    def seed_volume(self) -> str:
        return f"{self.domain}-seed.iso"


@dataclass(frozen=True)
class Declaration:
    hypervisor: HypervisorSpec
    vms: dict[str, VmSpec]
    source: Path

    @property
    def configured(self) -> bool:
        return bool(self.hypervisor.host)


def vms_path() -> Path:
    return Path(_env("SCOUT_VMS_FILE") or DEFAULT_FILE)


def load_vms(path: str | os.PathLike | None = None) -> Declaration:
    from .browser.config import expand_env
    _env(MANAGE_VAR)                       # reads .env first (never under pytest)
    p = Path(path or vms_path())
    try:
        raw = yaml.safe_load(p.read_text()) or {}
    except OSError as e:
        raise VmError(f"{p}: cannot be read ({e}); fix: restore config/vms.yaml or set SCOUT_VMS_FILE") from None
    except yaml.YAMLError as e:
        raise VmError(f"{p}: not YAML ({str(e)[:200]})") from None
    return parse_vms(expand_env(raw), p)


def parse_vms(raw: dict, source: Path = DEFAULT_FILE) -> Declaration:
    from .browser.config import ConfigError

    def err(msg: str) -> ConfigError:
        return ConfigError(f"{source}: {msg}")
    if not isinstance(raw, dict):
        raise err("the file must hold a mapping (hypervisor, images, vms)")
    hv = raw.get("hypervisor") or {}
    host = str(hv.get("host") or "").strip()
    from .doctor import _valid_host
    if host and not _valid_host(host):
        raise err("hypervisor.host is not a host name or address (check SCOUT_HYPERVISOR_HOST in .env)")
    user = str(hv.get("user") or "").strip()
    if user and not USER_RE.match(user):
        raise err("hypervisor.user is not a user name (check SCOUT_HYPERVISOR_USER in .env)")
    hypervisor = HypervisorSpec(host, user, str(hv.get("identity_file") or "~/.ssh/scout_hypervisor_ed25519"))
    images = {}
    for name, im in (raw.get("images") or {}).items():
        url, sha = str((im or {}).get("url") or ""), str((im or {}).get("sha256") or "").lower()
        if not url.startswith("https://") or any(c.isspace() for c in url):
            raise err(f"images.{name}.url must be an https:// URL")
        if not SHA_RE.match(sha):
            raise err(f"images.{name}.sha256 must be the image's sha256 (64 hex digits): the image is pinned")
        images[name] = Image(name, url, sha)
    vms: dict[str, VmSpec] = {}
    for name, v in (raw.get("vms") or {}).items():
        v = v or {}
        where = f"vms.{name}"

        def need(key: str, pattern: re.Pattern | None = None, what: str = "") -> str:
            value = str(v.get(key) or "").strip()
            if not value:
                raise err(f"{where}.{key} is missing")
            if pattern is not None and not pattern.match(value):
                raise err(f"{where}.{key} {value[:40]!r} is not {what}")
            return value

        def number(key: str, low: int, high: int, default: int | None = None) -> int:
            value = v.get(key, default)
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise err(f"{where}.{key} must be a whole number from {low} to {high}")
            return value
        if not NAME_RE.match(str(name)):
            raise err(f"{where}: a VM's name is letters, digits, '.', '_' and '-'")
        role = need("role")
        if role not in ROLES:
            raise err(f"{where}.role {role!r} is not one of {', '.join(ROLES)}")
        backend = need("backend")
        if backend not in BACKENDS:
            raise err(f"{where}.backend {backend!r} is not one of {', '.join(BACKENDS)}")
        image = need("image")
        if image not in images:
            raise err(f"{where}.image {image!r} is not in images")
        data = v.get("data_disk") or {}
        if not isinstance(data, dict):
            raise err(f"{where}.data_disk must be a mapping (volume, size_gb)")
        domain = need("domain", NAME_RE, "a libvirt domain name (check SCOUT_VM_DOMAIN in .env)")
        data_volume = str(data.get("volume") or f"{domain}-data.qcow2")
        if not VOLUME_RE.match(data_volume):
            raise err(f"{where}.data_disk.volume is not a volume name")
        data_gb = data.get("size_gb", 40)
        if isinstance(data_gb, bool) or not isinstance(data_gb, int) or not 1 <= data_gb <= 4096:
            raise err(f"{where}.data_disk.size_gb must be a whole number from 1 to 4096")
        arch = str(v.get("arch") or "x86_64")
        if arch not in ARCHES:
            raise err(f"{where}.arch must be one of {', '.join(ARCHES)}")
        packages = tuple(str(p) for p in (v.get("packages") or ("qemu-guest-agent", "openssh-server", "curl")))
        if any(not PACKAGE_RE.match(p) for p in packages):
            raise err(f"{where}.packages holds a name that is not a Debian package name")
        if "qemu-guest-agent" not in packages:
            raise err(f"{where}.packages must hold qemu-guest-agent (root in the VM is the guest agent)")
        vms[name] = VmSpec(
            name=name, role=role, backend=backend, uri=need("uri", URI_RE, "a libvirt URI (check SCOUT_LIBVIRT_URI)"),
            domain=domain, browser_host=need("browser_host", NAME_RE, "a host of config/browsers.yaml"),
            memory_mb=number("memory_mb", 512, 1_048_576), vcpus=number("vcpus", 1, 64),
            os_disk_gb=number("os_disk_gb", 8, 2048, 20), image=images[image],
            pool=str(v.get("pool") or "default"), network=str(v.get("network") or "default"), arch=arch,
            data_volume=data_volume, data_gb=data_gb, user=need("user", USER_RE, "a user name"),
            hostname=str(v.get("hostname") or domain), packages=packages)
        for key in ("pool", "network", "hostname"):
            if not NAME_RE.match(getattr(vms[name], key)):
                raise err(f"{where}.{key} is not a name (letters, digits, '.', '_', '-')")
    return Declaration(hypervisor, vms, source)


# -- what Scout keeps in SCOUT_HOME ------------------------------------------------------------------------------

def home_path(name: str) -> Path:
    """A file of Scout's in SCOUT_HOME. Reading makes nothing: the folder is made by the first write (_locked)."""
    from .config import outside_repository, scout_home
    return outside_repository(scout_home(create=False) / name, "Scout's VM files")


@contextmanager
def _locked(p: Path) -> Iterator[None]:
    from .config import scout_home
    scout_home()                                          # made with mode 0700 when it is not there yet
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(p.with_name(p.name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _write_atomic(p: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=p.name + ".", suffix=".tmp")      # 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _read_state() -> dict:
    try:
        raw = json.loads(home_path(STATE_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise VmError("cannot read vms.json; preserve and inspect the VM inventory before repair") from e
    if not isinstance(raw, dict):
        raise VmError("invalid vms.json; preserve and inspect the VM inventory before repair")
    return raw


def _update_state(change: Callable[[dict], None]) -> None:
    p = home_path(STATE_FILE)
    with _locked(p):
        data = _read_state()
        change(data)
        _write_atomic(p, json.dumps(data, indent=1))


def built_by_scout(vm: str) -> dict | None:
    return (_read_state().get("vms") or {}).get(vm)


# -- the log -------------------------------------------------------------------------------------------------------

_ADDRESS = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b|\b[0-9a-f]{1,4}(?::[0-9a-f]{0,4}){2,7}\b", re.I)
_PRIVATE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)
_BLOB = re.compile(r"[A-Za-z0-9+/=]{200,}")


def scrub(text: Any, limit: int = 600) -> str:
    """For anything Scout logs or shows from the VMs: no private key, no long base64 blob, no IP address (the names
    the doctor shows are kept), one line, capped."""
    s = _PRIVATE.sub("<private key>", str(text))
    s = _BLOB.sub("<data>", s)
    s = _ADDRESS.sub("<address>", s)
    return " ".join(s.split())[:limit]


def log_action(vm: str, action: str, why: str, seconds: float, outcome: str, detail: str = "") -> dict:
    entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "vm": vm, "action": action, "why": scrub(why, 300),
             "seconds": round(seconds, 1), "outcome": outcome, "detail": scrub(detail, 900)}
    try:
        p = home_path(LOG_FILE)
        with _locked(p):
            fd = os.open(p, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass
    return entry


def read_log(limit: int = 50) -> list[dict]:
    try:
        lines = home_path(LOG_FILE).read_text(encoding="utf-8").splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


# -- host keys (rule 8, as amended for VMs Scout manages) -----------------------------------------------------------

def known_hosts_path() -> Path:
    return home_path(KNOWN_HOSTS)


def _known_lines() -> list[str]:
    try:
        return known_hosts_path().read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []


def known_key(address: str) -> str | None:
    """The host key ("type base64") Scout recorded for this address, or None."""
    for line in _known_lines():
        parts = line.split()
        if len(parts) >= 3 and address in parts[0].split(","):
            return f"{parts[1]} {parts[2]}"
    return None


PUBKEY_RE = re.compile(r"^(ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa) [A-Za-z0-9+/]+={0,3}$")


def record_host_key(address: str, pub: str, vm: str, why: str) -> None:
    """Scout's own known_hosts: the line for this address replaced (the user's ~/.ssh/known_hosts is never touched).
    Only two callers: a host key Scout generated before a VM it builds first boots, and one read through the guest
    agent when no key is known for the VM at all."""
    pub = " ".join(pub.split()[:2])
    if not PUBKEY_RE.match(pub):
        raise VmError(f"the host key for {address} is not an ssh public key; nothing was recorded")
    from .doctor import _valid_host
    if not _valid_host(address):
        raise VmError(f"{address!r} is not a host name; nothing was recorded")
    p = known_hosts_path()
    with _locked(p):
        keep = [ln for ln in _known_lines() if not (ln.split() and address in ln.split()[0].split(","))]
        keep.append(f"{address} {pub} scout-vm:{vm}")
        _write_atomic(p, "\n".join(keep) + "\n")
    log_action(vm, "record-host-key", why, 0.0, "ok", f"{address}: {fingerprint(pub)}")


def fingerprint(pub: str) -> str:
    import base64
    try:
        blob = base64.b64decode(pub.split()[1])
    except (IndexError, ValueError):
        return "SHA256:?"
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def known_hosts_opts(address: str | None) -> list[str]:
    """Only Scout's pin may grant access. Keep revocations from the default OpenSSH files."""
    from .config import HomeError
    if not address:
        return []
    try:
        if known_key(address) is None:
            return []
        trusted, revoked = _pin_files()
    except (OSError, UnicodeError, HomeError):
        # Doctor diagnoses SCOUT_HOME separately. An unreadable pin must never enable another trust source.
        trusted = revoked = "none"
    return ["-o", "HostKeyAlias=" + address, "-o", "UserKnownHostsFile=" + trusted,
            "-o", "GlobalKnownHostsFile=" + revoked, "-o", "KnownHostsCommand=none",
            "-o", "VerifyHostKeyDNS=no", "-o", "UpdateHostKeys=no", "-o", "ControlPath=none"]


def _pin_files() -> tuple[str, str]:
    revoked = []
    for base in (Path.home() / ".ssh/known_hosts", Path("/etc/ssh/ssh_known_hosts")):
        for path in (base, Path(str(base) + "2")):
            try:
                lines = path.read_bytes().splitlines()
            except FileNotFoundError:
                continue
            revoked.extend(line.decode() for line in lines if line.split()[:1] == [b"@revoked"])
    deny = home_path("known_hosts.revoked")
    with _locked(deny):
        _write_atomic(deny, "".join(line + "\n" for line in revoked))

    def quoted(path: Path) -> str:
        return f'"{path}"' if " " in str(path) else str(path)

    return quoted(known_hosts_path()), quoted(deny)


def generate_host_key(vm: str) -> tuple[str, str]:
    """A new ed25519 host key pair for a VM Scout builds, kept in $SCOUT_HOME/vm-keys/<vm>/ (0600); (private, public).
    The private half is read only to put it into the VM's cloud-init seed (sent on ssh's standard input)."""
    from .config import scout_home
    scout_home()
    folder = home_path(KEYS_DIR) / vm
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(folder.parent, 0o700)
    os.chmod(folder, 0o700)
    key = folder / "ssh_host_ed25519_key"
    if key.exists() or key.with_suffix(".pub").exists():
        # Keep recovery keys together with the retained OS disks.
        key = Path(tempfile.mkdtemp(dir=folder, prefix="generation-")) / key.name
    r = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"scout-vm-{vm}", "-f", str(key)],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    if r.returncode != 0:
        raise VmError(f"ssh-keygen could not make a host key for {vm} ({scrub(r.stderr.decode(errors='replace'))}); "
                      "fix: install OpenSSH's ssh-keygen")
    os.chmod(key, 0o600)
    return key.read_text(), " ".join(key.with_suffix(".pub").read_text().split()[:2])


# -- live tasks --------------------------------------------------------------------------------------------------

@contextmanager
def use_lease(*, maintenance: bool = False) -> Iterator[None]:
    """Every live task can use the browser VM. Share its lease until run.json is removed."""
    from .config import scout_home
    home = scout_home()
    fd = os.open(home / "browser-vm.use.lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if maintenance else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise VmError("VM maintenance or a task holds the browser VM lease; retry after it ends") from None
        if not maintenance and any(home.glob("vm-*.pending")):
            raise VmError("VM maintenance has not finished; run python -m scout vm repair")
        yield
    finally:
        os.close(fd)


def _pending(c: Context) -> Path:
    return home_path(f"vm-{c.spec.name}.pending")


def _reconcile(c: Context) -> None:
    """A client's timeout does not stop guest-exec or a detached systemd unit."""
    p = _pending(c)
    inventory = _read_state()
    recovery = inventory.get("rebuilds", {}).get(c.spec.name)
    if not p.exists() and not recovery and not inventory.get("pending_seeds", {}).get(c.spec.name):
        return
    with use_lease(maintenance=True):
        if live_tasks():
            raise VmError("live tasks use the VM; waiting to reconcile maintenance")
        if not recovery and p.exists() and p.read_text() in ("move-home", "run-setup", "rebuild", "bootstrap-agent"):
            if c.state() == "running":
                f = c.facts()
                if not f or f.moving or f.setup.startswith("running") or f.cloud_init == "running":
                    raise VmError("guest work still running or unverified; run vm repair again when it ends")
        if recovery:
            _rollback(c, recovery)
        _clean_seed(c)
        p.unlink(missing_ok=True)


def live_tasks() -> list[str]:
    """The tasks whose run is live (run.json alive, liveness), or may be (a run.json written on another host): a VM
    any of them may use is never stopped, resized or rebuilt."""
    from . import liveness
    from .task import tasks_dir
    root = tasks_dir()
    out = []
    if not root.is_dir():
        return out
    for folder in sorted(root.iterdir()):
        info = liveness.read(folder)
        if info is not None and liveness.alive(info) is not False:
            out.append(folder.name)
    return out


# -- what goes into the VM (setup.sh's files, the same as docs/SETUP.md §5.4) -----------------------------------------

SETUP_FILES: tuple[tuple[str, str], ...] = (
    ("browser-vm/setup.sh", "deploy/browser-vm/setup.sh"),
    ("browser-vm/scout-browser", "deploy/browser-vm/scout-browser"),
    ("desktop/Containerfile", "deploy/desktop/Containerfile"),
    ("desktop/desktop-entry", "deploy/desktop/desktop-entry"),
    ("desktop/desk-helper", "deploy/desktop/desk-helper"),
)
EXECUTABLE = ("browser-vm/setup.sh", "browser-vm/scout-browser", "desktop/desktop-entry", "desktop/desk-helper")
SETUP_PACKAGES = ("xvfb", "fluxbox", "x11vnc", "novnc", "websockify", "tor", "podman", "brave-browser",
                  "openssh-server")
SETUP_SERVICES = ("scout-xvfb", "scout-wm", "scout-vnc", "scout-novnc", "tor")
# Ports the VM's own services and Scout's browsers listen on: each on 127.0.0.1 only (rule 6)
SCOUT_PORTS = (range(5900, 5901), range(6080, 6081), range(6100, 6200), range(9050, 9051), range(9110, 9300),
               range(9300, 9400))


def scout_public_key(host: Any) -> str:
    """Scout's everyday public key (SCOUT_SSH_KEY + .pub, else derived by ssh-keygen -y): only the public half."""
    key = os.path.expanduser(host.identity_file or "~/.ssh/scout_ed25519")
    try:
        pub = Path(key + ".pub").read_text().split()
    except OSError:
        r = subprocess.run(["ssh-keygen", "-y", "-f", key], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        pub = r.stdout.decode(errors="replace").split() if r.returncode == 0 else []
    if len(pub) < 2 or not PUBKEY_RE.match(" ".join(pub[:2])):
        raise VmError(f"Scout's public key ({key}.pub) cannot be read; fix: `ssh-keygen -y -f {key} > {key}.pub`")
    return " ".join(pub[:2]) + " scout"


def setup_tar(pubkey: str) -> bytes:
    """setup.sh's folder and the desktop's, as §5.4 copies them, with Scout's public key as authorized_keys: a tar
    with fixed times and owners, so its sha256 names this repository's setup."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        entries = [(name, (ROOT / rel).read_bytes()) for name, rel in SETUP_FILES]
        entries.append(("browser-vm/authorized_keys", (pubkey.strip() + "\n").encode()))
        for name, data in sorted(entries):
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = len(data), 0, 0o755 if name in EXECUTABLE else 0o644
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def setup_hash(pubkey: str) -> str:
    return hashlib.sha256(setup_tar(pubkey)).hexdigest()


def helper_sha() -> str:
    return hashlib.sha256(REPO_HELPER.read_bytes()).hexdigest()


# -- the guest scripts (root in the VM, through the agent) ----------------------------------------------------------

# Every script's first line names it: `# scout-guest: <name>` (the test fake reads that line). Each is idempotent.
DATA_MOUNT = r"""#!/bin/sh
# scout-data-disk: run at boot and during the final switch. Never accept a label alone.
set -eu
m=/var/lib/scout-data
dev=$(readlink -e /dev/disk/by-id/virtio-scout-data)
[ -b "$dev" ]
mkdir -p "$m"
mountpoint -q "$m" || mount "$dev" "$m"
[ "$(findmnt -rn -o SOURCE -M "$m")" = "$dev" ]
[ -f "$m/complete" ] || [ "${1:-}" = switching ]
read -r u uid gid < "$m/user"
getent group "$u" >/dev/null || groupadd --gid "$gid" "$u"
id "$u" >/dev/null 2>&1 || useradd --uid "$uid" --gid "$gid" --no-create-home --home-dir "/home/$u" --shell /bin/bash "$u"
[ "$(id -u "$u")" = "$uid" ] && [ "$(id -g "$u")" = "$gid" ] || exit 4
# Restore only this user's ranges. A conflict with another account needs manual resolution.
python3 - "$m" "$u" <<'PYMAP'
import os, sys, tempfile
from pathlib import Path
m, user = sys.argv[1:]
for name in ("subuid", "subgid"):
    path = Path("/etc") / name
    saved = (Path(m) / name).read_text().splitlines()
    current = path.read_text().splitlines() if path.exists() else []
    others = [line for line in current if not line.startswith(user + ":")]
    def span(line):
        owner, start, count = line.split(":")
        return int(start), int(start) + int(count)
    for line in saved:
        a, b = span(line)
        if not line.startswith(user + ":") or a < 1 or b <= a:
            sys.exit(4)
        for other in others:
            if other and not other.startswith("#"):
                c, d = span(other)
                if a < d and c < b:
                    sys.exit(4)
    if saved != [line for line in current if line.startswith(user + ":")]:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
            f.writelines(line + "\n" for line in others + saved)
            os.fchmod(f.fileno(), 0o644)
        os.replace(f.name, path)
PYMAP
grep -q " $m " /etc/fstab || echo "/dev/disk/by-id/virtio-scout-data $m ext4 defaults 0 2" >> /etc/fstab
bind() {
  [ -d "$m/$1" ]
  mkdir -p "$2"
  grep -q " $2 none bind" /etc/fstab || echo "$m/$1 $2 none bind,x-systemd.requires-mounts-for=$m 0 0" >> /etc/fstab
  mountpoint -q "$2" || mount --bind "$m/$1" "$2"
  [ "$(findmnt -rn -o SOURCE -M "$2")" = "$dev[/$1]" ]
}
bind home "/home/$u"
bind tailscale /var/lib/tailscale
cat > /usr/local/sbin/scout-check-mounts <<'CHECK'
#!/bin/sh
set -eu
m=/var/lib/scout-data
dev=$(readlink -e /dev/disk/by-id/virtio-scout-data)
[ "$(findmnt -rn -o SOURCE -M "$m")" = "$dev" ]
[ -f "$m/complete" ]
read -r u uid gid < "$m/user"
[ "$(findmnt -rn -o SOURCE -M "/home/$u")" = "$dev[/home]" ]
[ "$(findmnt -rn -o SOURCE -M /var/lib/tailscale)" = "$dev[/tailscale]" ]
[ "$(id -u "$u")" = "$uid" ]
[ "$(id -g "$u")" = "$gid" ]
for name in subuid subgid; do
  [ -f "$m/$name" ]
  [ "$(grep "^$u:" "/etc/$name")" = "$(cat "$m/$name")" ]
done
CHECK
chmod 0755 /usr/local/sbin/scout-check-mounts
for service in tailscaled scout-xvfb scout-wm scout-vnc scout-novnc "user@$uid"; do
  dir="/etc/systemd/system/$service.service.d"
  mkdir -p "$dir"
  printf '[Unit]\nRequiresMountsFor=%s /home/%s /var/lib/tailscale\n' "$m" "$u" > "$dir/scout-data.conf"
  printf '[Service]\nExecStartPre=+/usr/local/sbin/scout-check-mounts\n' >> "$dir/scout-data.conf"
done
systemctl daemon-reload
touch /run/scout-mounted
"""

GUEST_SCRIPTS: dict[str, str] = {
    "facts": r"""# scout-guest: facts
u=$1; key=$2; pkgs=$3; svcs=$4
if id "$u" >/dev/null 2>&1; then echo user=yes; h=$(getent passwd "$u" | cut -d: -f6); else echo user=no; h=/home/$u; fi
if [ -f "$h/.ssh/authorized_keys" ] && grep -qF -- "$key" "$h/.ssh/authorized_keys"; then echo authorized=yes; else echo authorized=no; fi
for f in "$h/.local/bin/scout-browser" /usr/local/bin/scout-browser; do
  if [ -e "$f" ]; then echo "helper=$f=$(sha256sum "$f" | cut -d' ' -f1)"; else echo "helper=$f=none"; fi
done
for p in $pkgs; do
  if dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'install ok installed'; then echo "package=$p=yes"; else echo "package=$p=no"; fi
done
for s in $svcs; do echo "service=$s=$(systemctl is-active "$s" 2>/dev/null)"; done
echo "home_source=$(findmnt -n -o SOURCE --target "$h" 2>/dev/null)"
echo "data_label=$(blkid -L scout-data 2>/dev/null)"
dev=$(readlink -e /dev/disk/by-id/virtio-scout-data 2>/dev/null)
echo "data_disk=$dev"
m=/var/lib/scout-data
if [ -n "$dev" ] && [ "$(findmnt -rn -o SOURCE -M "$m")" = "$dev" ] &&
   [ "$(findmnt -rn -o SOURCE -M "$h")" = "$dev[/home]" ] &&
   [ "$(findmnt -rn -o SOURCE -M /var/lib/tailscale)" = "$dev[/tailscale]" ] &&
   [ -f "$m/complete" ] && [ "$(cat "$m/user")" = "$u $(id -u "$u") $(id -g "$u")" ] &&
   [ -f "$m/subuid" ] && [ -f "$m/subgid" ] &&
   [ "$(grep "^$u:" /etc/subuid)" = "$(cat "$m/subuid")" ] &&
   [ "$(grep "^$u:" /etc/subgid)" = "$(cat "$m/subgid")" ]; then echo verified=yes; fi
[ ! -e /run/scout-move.lock ] || flock -n /run/scout-move.lock true || echo moving=yes
if [ -f /etc/ssh/ssh_host_ed25519_key.pub ]; then echo "hostkey=$(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)"; else echo hostkey=; fi
s=$(cat /var/lib/scout-setup/state 2>/dev/null || echo none)
case "$s" in running*) systemctl is-active --quiet scout-setup || s="interrupted ${s#running }";; esac
echo "setup=$s"
echo "cloud_init=$(cloud-init status 2>/dev/null | sed -n 's/^status: //p')"
ss -Hltn 2>/dev/null | awk '{print "listen=" $4}'
exit 0
""",
    "put": r"""# scout-guest: put
set -eu
dest=$1; part=$2; sha=$3; mode=$4
tmp="$dest.scout-part"
mkdir -p "$(dirname "$dest")"
if [ "$part" = first ]; then cat > "$tmp"; else cat >> "$tmp"; fi
if [ "$sha" != - ]; then
  got=$(sha256sum "$tmp" | cut -d' ' -f1)
  if [ "$got" != "$sha" ]; then rm -f "$tmp"; echo "the copy's sha256 differs ($got)" >&2; exit 3; fi
  chmod "$mode" "$tmp"; chown root:root "$tmp"; mv -f "$tmp" "$dest"
fi
""",
    "install-key": r"""# scout-guest: install-key
set -eu
u=$1; key=$2
id "$u" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash "$u"
h=$(getent passwd "$u" | cut -d: -f6); g=$(id -gn "$u")
install -d -m 0700 -o "$u" -g "$g" "$h/.ssh"
touch "$h/.ssh/authorized_keys"
grep -qF -- "$key" "$h/.ssh/authorized_keys" || printf '%s\n' "$key" >> "$h/.ssh/authorized_keys"
chown "$u:$g" "$h/.ssh/authorized_keys"; chmod 0600 "$h/.ssh/authorized_keys"
echo installed
""",
    "setup-start": r"""# scout-guest: setup-start
set -eu
hash=$1
base=/var/lib/scout-setup
case "$(cat "$base/state" 2>/dev/null || true)" in running*) if systemctl is-active --quiet scout-setup; then echo already; exit 0; fi;; esac
got=$(sha256sum "$base/incoming.tar" | cut -d' ' -f1)
[ "$got" = "$hash" ] || { echo "the setup files' sha256 differs ($got)" >&2; exit 3; }
d=$(mktemp -d "$base/$hash.XXXXXX")
chmod 0700 "$base" "$d"
tar -x -C "$d" -f "$base/incoming.tar"
cat > "$d/run.sh" <<'EOF'
#!/bin/sh
cd "$(dirname "$0")/browser-vm" || exit 1
bash ./setup.sh > /var/lib/scout-setup/setup.log 2>&1
echo "done $? $1" > /var/lib/scout-setup/state
EOF
chmod 0700 "$d/run.sh"
echo "running $hash" > "$base/state"
systemctl reset-failed scout-setup >/dev/null 2>&1 || true
systemd-run --unit scout-setup --collect --quiet "$d/run.sh" "$hash"
echo started
""",
    "setup-status": r"""# scout-guest: setup-status
s=$(cat /var/lib/scout-setup/state 2>/dev/null || echo none)
case "$s" in running*) systemctl is-active --quiet scout-setup || s="interrupted ${s#running }";; esac
echo "setup=$s"
exit 0
""",
    "move-home": r"""# scout-guest: move-home
set -eu
exec 9>/run/scout-move.lock
flock -n 9
u=$1; fresh=$2
m=/var/lib/scout-data
dev=$(readlink -e /dev/disk/by-id/virtio-scout-data)
[ -b "$dev" ]
h=$(getent passwd "$u" | cut -d: -f6)
[ "$h" = "/home/$u" ]
[ ! -e "$h.before-data-disk" ] || { echo "legacy backup present; inspect both copies" >&2; exit 4; }
cat > /usr/local/sbin/scout-data-disk; chmod 0755 /usr/local/sbin/scout-data-disk
if [ "$fresh" = resume ]; then
  # The same file can acquire data without changing identity. Require every logical byte to be zero.
  if [ "$(blkid -s LABEL -o value "$dev" || true)" = scout-data ]; then
    fresh=no
  else
    size=$(blockdev --getsize64 "$dev")
    [ "$size" -gt 0 ] && cmp -s -n "$size" "$dev" /dev/zero || exit 4
    fresh=yes
  fi
fi
if [ "$fresh" = yes ]; then
  [ -z "$(wipefs -n -o TYPE --noheadings "$dev" || echo unknown)" ]
  mkfs.ext4 -q -L scout-data "$dev"
fi
[ "$(blkid -s LABEL -o value "$dev")" = scout-data ]
mkdir -p "$m"; mountpoint -q "$m" || mount "$dev" "$m"
[ "$(findmnt -rn -o SOURCE -M "$m")" = "$dev" ]
ts=/var/lib/tailscale
# Compare metadata inside the guest, including symlinks and special files. No secret contents leave the copy.
compare() {
  python3 - "$1" "$2" <<'PYCOMPARE'
import os, stat, sys
def tree(root):
    def visit(path):
        st = os.lstat(path)
        yield (os.path.relpath(path, root), st.st_mode, st.st_uid, st.st_gid,
               st.st_size if stat.S_ISREG(st.st_mode) else None,
               os.readlink(path) if stat.S_ISLNK(st.st_mode) else None)
        if stat.S_ISDIR(st.st_mode):
            for name in sorted(os.listdir(path)):
                yield from visit(os.path.join(path, name))
    return visit(root)
from itertools import zip_longest
if any(a != b for a, b in zip_longest(tree(sys.argv[1]), tree(sys.argv[2]))):
    sys.exit(4)
PYCOMPARE
}
both_mounted() {
  [ "$(findmnt -rn -o SOURCE -M "$h")" = "$dev[/home]" ] &&
  [ "$(findmnt -rn -o SOURCE -M "$ts")" = "$dev[/tailscale]" ]
}
if [ -f "$m/complete" ]; then
  /usr/local/sbin/scout-data-disk
  both_mounted
  exit 0
fi
# Existing pre-marker installations may only be adopted with both binds already proven.
if both_mounted; then
  [ "$(cat "$m/user")" = "$u $(id -u "$u") $(id -g "$u")" ]
elif [ ! -f "$m/staged" ]; then
  [ "$fresh" = yes ] || { echo "unverified disk; preserve both copies" >&2; exit 4; }
  [ -d "$h" ] && [ ! -e "$m/home" ] && [ ! -e "$m/tailscale" ] || exit 4
  systemctl stop scout-novnc scout-vnc scout-wm scout-xvfb >/dev/null 2>&1 || true
  loginctl terminate-user "$u" >/dev/null 2>&1 || true
  pkill -KILL -u "$u" >/dev/null 2>&1 || true
  if systemctl is-active --quiet tailscaled; then systemctl stop tailscaled; touch "$m/restart-ts"; fi
  if [ ! -d "$ts" ]; then mkdir -m 0700 "$ts"; fi
  cp -a "$h" "$m/home"
  cp -a "$ts" "$m/tailscale"
  compare "$h" "$m/home" >/dev/null
  compare "$ts" "$m/tailscale" >/dev/null
  echo "$u $(id -u "$u") $(id -g "$u")" > "$m/user"
  sync
  touch "$m/staged"
fi
# A retry never overwrites a staged tree or hides new writes on the OS disk.
verify() {
  if ! mountpoint -q "$1"; then compare "$1" "$m/$2" >/dev/null; fi
}
verify "$h" home
verify "$ts" tailscale
for name in subuid subgid; do
  awk -F: -v u="$u" '$1 == u' "/etc/$name" > "$m/$name.new"
  if [ -f "$m/$name" ]; then cmp "$m/$name.new" "$m/$name"; else mv "$m/$name.new" "$m/$name"; fi
done
/usr/local/sbin/scout-data-disk switching
both_mounted
sync
touch "$m/complete"
sync
[ ! -f "$m/restart-ts" ] || systemctl start tailscaled
loginctl enable-linger "$u" >/dev/null 2>&1 || true
systemctl start scout-xvfb scout-wm scout-vnc scout-novnc >/dev/null 2>&1 || true
echo moved
""",
    "cloud-init-wait": r"""# scout-guest: cloud-init-wait
cloud-init status --wait >/dev/null 2>&1 || true
cloud-init status 2>/dev/null | sed -n 's/^status: /cloud_init=/p'
exit 0
""",
}
for _name, _script in GUEST_SCRIPTS.items():
    assert _script.startswith(f"# scout-guest: {_name}\n"), _name


@dataclass
class Facts:
    """What the facts script says of a VM (nothing secret is read: authorized_keys is only searched for Scout's own
    public key; the host key is the public half)."""
    user: bool = False
    authorized: bool = False
    helpers: dict[str, str] = field(default_factory=dict)
    packages: dict[str, bool] = field(default_factory=dict)
    services: dict[str, str] = field(default_factory=dict)
    verified: bool = False
    moving: bool = False
    home_source: str = ""
    data_label: str = ""
    data_disk: str = ""
    hostkey: str = ""
    setup: str = "none"
    cloud_init: str = ""
    listen: list[str] = field(default_factory=list)

    @property
    def home_on_data(self) -> bool:
        return self.verified and bool(self.data_disk) and self.home_source == self.data_disk + "[/home]"


def parse_facts(text: str) -> Facts:
    f = Facts()
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key == "user":
            f.user = value == "yes"
        elif key in ("verified", "moving"):
            setattr(f, key, value == "yes")
        elif key == "authorized":
            f.authorized = value == "yes"
        elif key == "helper":
            path, _, sha = value.rpartition("=")
            f.helpers[path] = sha
        elif key == "package":
            name, _, yes = value.rpartition("=")
            f.packages[name] = yes == "yes"
        elif key == "service":
            name, _, st = value.partition("=")
            f.services[name] = st.strip() or "inactive"
        elif key in ("home_source", "data_label", "data_disk", "hostkey", "setup", "cloud_init"):
            setattr(f, key, value.strip())
        elif key == "listen":
            f.listen.append(value.strip())
    return f


# -- the context: one VM being checked or repaired -------------------------------------------------------------------

def _say(text: str) -> None:
    print(f"scout: {text}", file=sys.stderr, flush=True)


@dataclass
class Context:
    spec: VmSpec
    decl: Declaration
    backend: Any
    mode: str = "auto"
    dry_run: bool = False
    allow_rebuild: bool = True
    deadline: float | None = None             # time.monotonic() by which repairs stop
    notify: Callable[[str], Any] = _say
    doctor_ctx: Any = None                    # N9's context: its answers are reused, never asked a second way
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    cache: dict[str, Any] = field(default_factory=dict)
    flags: dict[str, Any] = field(default_factory=dict)      # what this run learnt (no-boot, rebuilt, lost)

    def memo(self, key: str, make: Callable[[], Any]) -> Any:
        if key not in self.cache:
            self.cache[key] = make()
        return self.cache[key]

    def reset(self) -> None:
        self.cache.clear()
        if self.doctor_ctx is not None:                      # the browser host is asked again after a repair
            for k in [k for k in self.doctor_ctx.cache if k.startswith("vm") or k.startswith("browser-config")]:
                del self.doctor_ctx.cache[k]

    def left(self) -> float | None:
        return None if self.deadline is None else self.deadline - self.clock()

    def limit(self, seconds: float) -> float:
        left = self.left()
        if left is None:
            return seconds
        if left <= 0:
            raise VmError("the time for repairs is used up; the next check goes on from here")
        return min(seconds, left)

    # -- answers, each asked once per round ----------------------------------------------------------------------
    def state(self) -> str:
        return self.memo("state", lambda: self.backend.state(self.spec.domain))

    def info(self) -> DomainInfo:
        return self.memo("info", lambda: self.backend.info(self.spec.domain))

    def ping(self) -> str | None:
        return self.memo("ping", lambda: self.backend.agent_ping(self.spec.domain))

    def host(self) -> Any:
        from . import doctor
        def make():
            cfg = doctor.browser_config(self.dctx())
            if self.spec.browser_host not in cfg.hosts:
                raise VmError(f"{self.decl.source}: vms.{self.spec.name}.browser_host {self.spec.browser_host!r} is "
                              f"not a host of {cfg.source}")
            return cfg.hosts[self.spec.browser_host]
        return self.memo("host", make)

    def dctx(self) -> Any:
        from . import doctor
        if self.doctor_ctx is None:
            self.doctor_ctx = doctor.Context()
        return self.doctor_ctx

    def ssh(self) -> Any:
        """N9's own answer for the browser host (doctor.vm: batch mode, strict host keys, the helper's version)."""
        from . import doctor

        def make():
            v = doctor.vm(self.dctx())
            t = v.try_for(self.spec.browser_host) if v.applies and not v.bad else None
            if t is not None:
                return t.ssh
            return doctor._ssh_version(self.dctx(), self.host())
        return self.memo("ssh", make)

    def pubkey(self) -> str:
        return self.memo("pubkey", lambda: scout_public_key(self.host()))

    def facts(self) -> Facts | None:
        """The guest's facts through the agent; None when the agent does not answer."""
        def make():
            if self.ping() is not None:
                return None
            code, out, err = self.guest("facts", [self.spec.user, " ".join(self.pubkey().split()[:2]),
                                                  " ".join(SETUP_PACKAGES), " ".join(SETUP_SERVICES)],
                                        timeout=FACTS_SECONDS)
            if code:
                raise VmError(f"guest facts failed (exit {code})")
            return parse_facts(out.decode(errors="replace"))
        return self.memo("facts", make)

    def guest(self, name: str, args: list[str], *, data: bytes | None = None,
              timeout: float = 300.0) -> tuple[int, bytes, bytes]:
        return self.backend.guest_exec(self.spec.domain, GUEST_SCRIPTS[name], args, data=data,
                                       timeout=self.limit(timeout))

    def tools(self) -> dict[str, bool]:
        return self.memo("tools", self.backend.tools)


# -- findings, checks, repairs, ways -------------------------------------------------------------------------------

@dataclass(frozen=True)
class Finding:
    status: str                       # OK, DRIFT, UNKNOWN
    evidence: str
    repair: str | None = None         # the REPAIRS entry it calls for (None: nothing Scout may do; it is reported)


@dataclass(frozen=True)
class Check:
    name: str
    meaning: str
    probe: Callable[[Context], Finding]
    needs: tuple[str, ...] = ()       # checks that must be OK first; else this one is UNKNOWN


def _p_hypervisor(c: Context) -> Finding:
    try:
        names = c.memo("domains", c.backend.domains)
    except HypervisorError as e:
        return Finding(UNKNOWN, str(e))
    return Finding(OK, f"virsh answers through {c.decl.hypervisor.host} ({len(names)} domain(s) there)")


def _p_domain(c: Context) -> Finding:
    st = c.state()
    if st == "missing":
        return Finding(DRIFTED, f"the domain {c.spec.domain} is not defined on the hypervisor", "rebuild")
    if st == "running":
        return Finding(OK, f"the domain {c.spec.domain} runs")
    return Finding(DRIFTED, f"the domain {c.spec.domain} is {st}", "start-domain")


def _p_resources(c: Context) -> Finding:
    i = c.info()
    want = f"{c.spec.memory_mb} MB and {c.spec.vcpus} vCPU(s) declared"
    have = f"{i.max_memory_mb} MB (current {i.memory_mb}) and {i.vcpus} vCPU(s) defined"
    if i.max_memory_mb == c.spec.memory_mb and i.memory_mb == c.spec.memory_mb and i.vcpus == c.spec.vcpus:
        return Finding(OK, want.replace(" declared", ""))
    return Finding(DRIFTED, f"{want}, {have}", "set-resources")


def _p_guest_agent(c: Context) -> Finding:
    why = c.ping()
    if why is None:
        return Finding(OK, "the guest agent answers")
    channel = "the domain has its virtio channel" if c.info().channel else "the domain has no virtio channel for it"
    return Finding(DRIFTED, f"{why}; {channel}", "bootstrap-agent")


def _ssh_kind(ans: Any) -> str:
    from . import doctor
    if ans.connected:
        return "connected"
    if doctor.CHANGED_KEY.search(ans.err or ""):
        return "changed"
    hint = doctor.explain(ans.err or "", "ssh")
    return hint.name if hint is not None else (ans.kind or "failed")


def _p_host_key(c: Context) -> Finding:
    ans, address = c.ssh(), c.host().address
    kind = _ssh_kind(ans)
    if kind == "connected":
        scouts = known_key(address)
        return Finding(OK, f"{address}'s host key is known" + (" (recorded by Scout)" if scouts else ""))
    if kind == "changed":
        return Finding(DRIFTED, f"{address} presented another host key than the one known for it: Scout never "
                              "accepts a changed key (a VM Scout did not rebuild, or someone in between); compare "
                              "the fingerprints as `python -m scout doctor` prints them", None)
    if kind == "host-key-unknown":
        return Finding(DRIFTED, f"no host key is known for {address}", "record-host-key")
    return Finding(UNKNOWN, f"ssh to {address} did not get as far as its host key ({kind})")


def _p_ssh(c: Context) -> Finding:
    ans, host = c.ssh(), c.host()
    kind = _ssh_kind(ans)
    if kind == "connected":
        return Finding(OK, f"ssh {host.target} works in batch mode with Scout's key")
    if kind == "publickey":
        return Finding(DRIFTED, f"{host.target} refused Scout's key", "install-key")
    if kind == "refused" and c.ping() is None:
        return Finding(DRIFTED, f"nothing listens for ssh on {host.address} (no ssh server)", "run-setup")
    if kind in ("changed", "host-key-unknown"):
        return Finding(UNKNOWN, "the host key decides first (host-key)")
    last = (ans.err or ans.kind or "").strip().splitlines()
    return Finding(UNKNOWN, f"ssh {host.target} failed ({kind}: {scrub(last[-1] if last else '', 200)})")


def _p_authorized_key(c: Context) -> Finding:
    f = c.facts()
    if f is None:
        return Finding(UNKNOWN, "the guest agent does not answer")
    if f.authorized:
        return Finding(OK, f"Scout's public key is in {c.spec.user}'s authorized_keys")
    why = "is not there" if f.user else "does not exist yet"
    return Finding(DRIFTED, f"Scout's public key is not in {c.spec.user}'s authorized_keys (the user {why})",
                   "install-key")


def _p_helper(c: Context) -> Finding:
    ans = c.ssh()
    if not ans.connected:
        return Finding(UNKNOWN, "ssh as the Scout user does not work yet")
    if ans.kind in ("helper-missing", "helper-old", "helper-error"):
        return Finding(DRIFTED, f"the helper on the VM is {ans.kind.split('-', 1)[1]}", "update-helper")
    theirs, ours = str(ans.info.get("sha256") or ""), helper_sha()
    if theirs != ours:
        return Finding(DRIFTED, f"the helper's sha256 is {theirs[:12] or '?'} there, {ours[:12]} in the repository",
                       "update-helper")
    return Finding(OK, f"the helper matches the repository's (sha256 {ours[:12]})")


def _p_setup(c: Context) -> Finding:
    f = c.facts()
    if f is None:
        return Finding(UNKNOWN, "the guest agent does not answer")
    if f.setup.startswith("running"):
        return Finding(UNKNOWN, "setup.sh runs in the VM now", "run-setup")
    missing = [p for p in SETUP_PACKAGES if not f.packages.get(p)]
    stopped = [s for s in SETUP_SERVICES if f.services.get(s) != "active"]
    want = setup_hash(c.pubkey())
    parts = f.setup.split()
    if parts[:1] == ["done"] and (len(parts) != 3 or not parts[1].isdigit() or not SHA_RE.fullmatch(parts[2])):
        return Finding(DRIFTED, "invalid setup.sh completion status", "run-setup")
    ran = parts[2] if len(parts) >= 3 and parts[0] == "done" else ""
    problems = []
    if missing:
        problems.append(f"packages missing: {', '.join(missing)}")
    if stopped:
        problems.append(f"services not active: {', '.join(stopped)}")
    if ran != want:
        if parts and parts[0] == "done" and parts[1] != "0":
            problems.append(f"the last setup.sh through the agent ended with exit {parts[1]}")
        elif parts and parts[0] == "interrupted":
            problems.append("the last setup.sh through the agent was interrupted")
        else:
            problems.append("setup.sh of this repository was not run through the agent" if f.setup == "none" or not ran
                            else f"setup.sh last ran with other files ({ran[:12]}, here {want[:12]})")
    elif parts[1] != "0":
        problems.append(f"setup.sh ended with exit {parts[1]}")
    if problems:
        return Finding(DRIFTED, "; ".join(problems), "run-setup")
    return Finding(OK, f"setup.sh's packages and services are there (files {want[:12]})")


def _attached(c: Context) -> bool:
    """Require one unambiguous binding in every definition before using the guest's serial."""
    s, lv = c.spec, c.backend
    path = lv.vol_path(s.pool, s.data_volume)
    bindings = []
    for info in _definitions(lv, s.domain):
        disks = [d for d in info.disks if d.serial == "scout-data" or
                 d.source in (path, f"{s.pool}/{s.data_volume}")]
        if not disks:
            bindings.append(None)
            continue
        d = disks[0]
        if (len(disks) != 1 or d.serial != "scout-data" or d.device != "disk" or not path or
                d.source not in (path, f"{s.pool}/{s.data_volume}")):
            raise VmError(f"unverified data disk {d.source.rpartition('/')[2]} in {s.domain}; expected "
                          f"{s.pool}/{s.data_volume}. Preserve both copies and check the disk definitions")
        bindings.append(d.target)
    if len(set(bindings)) != 1:
        raise VmError("live and persistent data disk definitions differ; preserve both copies")
    return bindings[0] is not None


def _definitions(lv: Any, domain: str) -> list[DomainInfo]:
    infos = [lv.info(domain)]
    if lv.state(domain) != "shut off":
        infos.append(lv.info(domain, live=True))
    return infos


def _p_data_disk(c: Context) -> Finding:
    f = c.facts()
    if f is None:
        return Finding(UNKNOWN, "the guest agent does not answer")
    attached = _attached(c)
    if not attached and (f.data_disk or f.data_label):
        return Finding(UNKNOWN, "guest sees a data disk missing from the domain definition; preserve both copies")
    if attached and f.home_on_data:
        return Finding(OK, f"/home/{c.spec.user} is on the data disk")
    disk = c.info().data_disk()
    where = "data migration or mount verification incomplete" if disk else "the domain has no data disk"
    return Finding(DRIFTED, f"/home/{c.spec.user} and Tailscale need checking ({where})", "move-home")


def _scout_port(port: int) -> bool:
    return any(port in r for r in SCOUT_PORTS)


def _p_isolation(c: Context) -> Finding:
    f = c.facts()
    if f is None:
        return Finding(UNKNOWN, "the guest agent does not answer")
    open_ = []
    for addr in f.listen:
        host, _, port = addr.rpartition(":")
        if port.isdigit() and _scout_port(int(port)) and host not in ("127.0.0.1", "[::1]", "::1"):
            open_.append(port)
    if open_:
        return Finding(DRIFTED, f"Scout's ports {', '.join(sorted(set(open_)))} listen beyond the VM's loopback (rule "
                              "6): nothing is repaired by itself here; find what opened them", None)
    return Finding(OK, "Scout's ports listen on the VM's loopback only")


DRIFT: tuple[Check, ...] = (
    Check("hypervisor", "the hypervisor answers ssh with Scout's key for it and virsh works", _p_hypervisor),
    Check("domain", "the domain is defined and runs", _p_domain, ("hypervisor",)),
    Check("resources", "memory and vCPUs as declared", _p_resources, ("domain",)),
    Check("guest-agent", "QEMU's guest agent answers (root in the VM)", _p_guest_agent, ("domain",)),
    Check("host-key", "the VM's host key is one Scout knows (strict checking; a changed key stops)", _p_host_key,
          ("domain",)),
    Check("ssh", "ssh as the Scout user with Scout's key (rule 8)", _p_ssh, ("domain",)),
    Check("authorized-key", "Scout's public key in the Scout user's authorized_keys", _p_authorized_key,
          ("guest-agent",)),
    Check("helper", "the helper's sha256 is the repository's", _p_helper, ("ssh",)),
    Check("setup", "setup.sh's packages and services, from this repository's files", _p_setup, ("guest-agent",)),
    Check("data-disk", "the data disk mounted on /home/<user> (profiles, sign-ins, podman storage)", _p_data_disk,
          ("guest-agent",)),
    Check("isolation", "Scout's ports listen on the VM's loopback only (rule 6)", _p_isolation, ("guest-agent",)),
)


def check(c: Context) -> dict[str, Finding]:
    out: dict[str, Finding] = {}
    for ch in DRIFT:
        blocked = next((n for n in ch.needs if out.get(n) is None or out[n].status != OK), None)
        if blocked is not None:
            out[ch.name] = Finding(UNKNOWN, f"needs {blocked}")
            continue
        try:
            out[ch.name] = ch.probe(c)
        except (HypervisorError, VmError) as e:
            out[ch.name] = Finding(UNKNOWN, str(e))
    return out


# -- repairs -----------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Repair:
    name: str
    meaning: str
    run: Callable[[Context, str], str]          # (context, why) -> what was done
    disruptive: bool = False                    # stops, resizes, reboots or rebuilds the VM: never under a live task
    at_startup: bool = True                     # a task's startup may run it (a rebuild: never)


def _wait_agent(c: Context, seconds: float) -> bool:
    end = c.clock() + c.limit(seconds)
    while c.clock() < end:
        if c.backend.agent_ping(c.spec.domain, timeout=5.0) is None:
            return True
        c.sleep(3.0)
    return False


def _r_start(c: Context, why: str) -> str:
    c.backend.start(c.spec.domain)
    if _wait_agent(c, BOOT_SECONDS):
        return "started; the guest agent answers"
    from . import doctor
    if doctor._ssh_version(doctor.Context(), c.host(), 15.0).connected:
        return "started; ssh answers (the guest agent does not)"
    c.flags["no-boot"] = True
    return f"started, but neither the guest agent nor ssh answered within {BOOT_SECONDS:.0f}s"


def _restart_with(c: Context, change: Callable[[], None]) -> str:
    how = c.backend.shutdown(c.spec.domain)
    try:
        change()
    finally:
        c.backend.start(c.spec.domain)
    return how


def _r_resources(c: Context, why: str) -> str:
    how = _restart_with(c, lambda: c.backend.set_resources(c.spec.domain, c.spec.memory_mb, c.spec.vcpus))
    _wait_agent(c, BOOT_SECONDS)
    return f"shut down ({how}), set to {c.spec.memory_mb} MB and {c.spec.vcpus} vCPU(s), started"


def _r_bootstrap(c: Context, why: str) -> str:
    said = []
    for way in BOOTSTRAP:
        not_here = way.why_not(c)
        if not_here:
            said.append(f"{way.name}: {not_here}")
            continue
        if way.disruptive and live_tasks():
            said.append(f"{way.name}: waits, live tasks use the VM ({', '.join(live_tasks())})")
            continue
        try:
            done = way.run(c)
        except (HypervisorError, VmError) as e:
            said.append(f"{way.name}: failed ({scrub(e, 200)})")
            continue
        return f"{way.name}: {done}" + (f" (before: {'; '.join(said)})" if said else "")
    raise VmError("no way to reach root in the VM: " + "; ".join(said))


def _r_record_host_key(c: Context, why: str) -> str:
    f = c.facts()
    if f is None or not f.hostkey:
        raise VmError("the guest agent cannot read the VM's host key")
    address = c.host().address
    if known_key(address) is not None:            # Scout's own record differs from what ssh saw: never replaced here
        raise VmError(f"Scout already knows a host key for {address}; a changed key is never replaced here")
    record_host_key(address, f.hostkey, c.spec.name, "no key was known; read through the guest agent (the "
                                                     "hypervisor's authenticated channel)")
    return f"recorded {fingerprint(f.hostkey)} for {address}, read through the guest agent"


def _r_install_key(c: Context, why: str) -> str:
    code, out, err = c.guest("install-key", [c.spec.user, c.pubkey()])
    if code != 0:
        raise VmError(f"installing Scout's key failed (exit {code})")
    return f"Scout's public key is in {c.spec.user}'s authorized_keys"


INSTALL_HELPER = ('set -e; d="$HOME/.local/bin"; mkdir -p "$d"; t=$(mktemp "$d/.scout-browser.XXXXXX"); '
                  'trap \'rm -f "$t"\' EXIT; cat > "$t"; '
                  'python3 -c "import hashlib,sys; sys.exit(hashlib.sha256(open(sys.argv[1],\'rb\').read()).hexdigest()'
                  ' != sys.argv[2])" "$t" "$1"; chmod 0755 "$t"; mv -f "$t" "$d/scout-browser"; trap - EXIT; '
                  'echo installed')


def _r_update_helper(c: Context, why: str) -> str:
    """The helper runs as the Scout user anyway: it goes into that user's ~/.local/bin over Scout's everyday ssh (no
    privilege), checked by its sha256 there; hosts.helper_remote calls it before /usr/local/bin's."""
    from .browser.hosts import SSH_OPTS
    host = c.host()
    data = REPO_HELPER.read_bytes()
    argv = ["ssh", *SSH_OPTS, *host.ssh_opts, "--", host.target,
            shlex.join(["sh", "-c", INSTALL_HELPER, "scout-helper", hashlib.sha256(data).hexdigest()])]
    try:
        r = subprocess.run(argv, input=data, capture_output=True, timeout=c.limit(HELPER_SECONDS))
    except subprocess.TimeoutExpired:
        raise VmError(f"installing the helper over ssh took longer than {HELPER_SECONDS:.0f}s") from None
    if r.returncode != 0:
        raise VmError(f"installing the helper failed (exit {r.returncode}: "
                      f"{scrub(r.stderr.decode(errors='replace'), 200)})")
    return f"the helper is in {c.spec.user}'s ~/.local/bin (sha256 {helper_sha()[:12]}), without root"


def copy_in(c: Context, data: bytes, dest: str, mode: str = "0600") -> None:
    """A file into the guest (root's), in chunks a command line can carry, checked by its sha256 there."""
    sha = hashlib.sha256(data).hexdigest()
    chunks = [data[i:i + CHUNK_BYTES] for i in range(0, len(data), CHUNK_BYTES)] or [b""]
    for n, chunk in enumerate(chunks):
        last = n == len(chunks) - 1
        code, _, err = c.guest("put", [dest, "first" if n == 0 else "more", sha if last else "-", mode],
                               data=chunk)
        if code != 0:
            raise VmError(f"copying {dest} into the VM failed (exit {code})")


def _r_run_setup(c: Context, why: str) -> str:
    """setup.sh as root through the agent: the files of §5.4 copied in first (their tar's sha256 checked there), run
    detached in the guest (systemd-run), followed until it ends or the time is up."""
    f = c.facts()
    if (_attached(c) or (f and (f.data_disk or f.data_label))) and (not f or not f.home_on_data):
        raise VmError("setup blocked until both data mounts and subordinate ID mappings are verified")
    want = setup_hash(c.pubkey())
    if f is None or not f.setup.startswith("running"):
        copy_in(c, setup_tar(c.pubkey()), "/var/lib/scout-setup/incoming.tar")
        c.flags["guest_pending"] = True
        code, out, err = c.guest("setup-start", [want])
        if code != 0:
            raise VmError(f"setup.sh could not start (exit {code})")
        c.notify(f"vm {c.spec.name}: setup.sh runs as root in the VM (packages, Brave, podman, the desktop image); "
                 "a first run takes 10 to 20 minutes")
    c.flags["guest_pending"] = True
    end = c.clock() + c.limit(SETUP_SECONDS)
    while True:
        code, out, _ = c.guest("setup-status", [])
        text = out.decode(errors="replace")
        state = next((ln[6:] for ln in text.splitlines() if ln.startswith("setup=")), "none")
        if state.startswith("done"):
            c.flags["guest_pending"] = False
            parts = state.split()
            if parts[1:2] != ["0"]:
                status = parts[1] if len(parts) > 1 and parts[1].isdigit() else "unknown"
                raise VmError(f"setup.sh ended with exit {status}; see /var/lib/scout-setup/setup.log in the VM")
            return f"setup.sh ran as root through the guest agent (files {want[:12]})"
        if not state.startswith("running"):
            raise VmError("setup.sh interrupted in the VM; see /var/lib/scout-setup/setup.log")
        if c.clock() >= end:
            raise VmError("setup.sh still runs in the VM; the next check follows it from there")
        c.sleep(SETUP_POLL_SECONDS)


def _unfinished_data(c: Context) -> dict | None:
    """Only a successful create and recorded file identity can authorize another blank check."""
    s = c.spec
    inventory = _read_state()
    item = inventory.get("initializing", {}).get(s.name)
    if item is None:
        return None
    if item.get("volume") != s.data_volume or any(item.get(k) != v for k, v in _scope(c).items()):
        raise VmError("data declaration changed during initialization; restore it and inspect vms.json")
    if s.data_volume not in c.backend.volumes(s.pool):
        if "stat" not in item:
            return None
    elif "stat" not in item:
        raise VmError("unverified volume after interrupted creation; inspect vms.json, preserve both copies "
                      "and move the uncertain disk aside once detached before retrying vm repair")
    elif dict(item, kind="data") in inventory.get("volumes", []) and item == _identity(c, s.data_volume):
        return item
    raise VmError("data volume changed during initialization; preserve both copies, inspect vms.json "
                  "and restore the recorded volume before retrying vm repair")


def _r_move_home(c: Context, why: str) -> str:
    """Bind over the originals. Never format a volume found by name, even if it looks empty."""
    s = c.spec
    attached = _attached(c)
    fresh = not attached and s.data_volume not in c.backend.volumes(s.pool)
    blank = _unfinished_data(c)
    if blank:
        sources = (blank["path"], f"{s.pool}/{s.data_volume}")
        for domain in c.backend.domains():
            if domain != s.domain and any(d.source in sources for info in _definitions(c.backend, domain)
                                          for d in info.disks):
                raise VmError("unfinished data volume used by another domain; preserve both copies and inspect it")
    if fresh:
        intent = dict(**_scope(c), volume=s.data_volume)
        _update_state(lambda d: d.setdefault("initializing", {}).update({s.name: intent}))
        c.backend.vol_create(s.pool, s.data_volume, s.data_gb)
        blank = _remember(c, s.data_volume, "data")
    if not attached:
        if not blank:
            raise VmError("detached data volume already exists; preserve both copies and check its contents")
        c.backend.attach_disk(s.domain, s.pool, s.data_volume)
        c.cache.pop("info", None)
    end = c.clock() + c.limit(DATA_DEVICE_SECONDS)
    while True:
        c.cache.pop("facts", None)
        f = c.facts()
        if f is not None and f.data_disk:
            break
        if c.clock() >= end:
            raise VmError("the data disk was attached but does not show up in the VM")
        c.sleep(2.0)
    if not _attached(c) or (blank and _identity(c, s.data_volume) != blank):
        raise VmError("data disk changed before migration; preserving both copies")
    c.flags["guest_pending"] = True
    mode = "yes" if fresh else "resume" if blank else "no"
    code, out, err = c.guest("move-home", [s.user, mode],
                             data=DATA_MOUNT.encode(), timeout=MOVE_HOME_SECONDS)
    c.flags["guest_pending"] = False
    if code != 0:
        raise VmError(f"moving /home/{s.user} failed (exit {code}: {scrub(err.decode(errors='replace'), 300)}); "
                      "both copies retained; inspect migration state before retrying")
    c.cache.pop("facts", None)
    after = c.facts()
    if not after or not after.home_on_data:
        raise VmError("data migration verification failed; preserve both copies and inspect both mounts")
    if blank:
        _update_state(lambda d: d["initializing"].pop(s.name))
    return f"/home/{s.user} and the tailnet's state are on the data disk {s.data_volume} (checked before and after)"


def _r_rebuild(c: Context, why: str) -> str:
    return rebuild(c, why)


REPAIRS: tuple[Repair, ...] = (
    Repair("start-domain", "start the domain (resume a paused one), then wait for its agent or ssh", _r_start),
    Repair("set-resources", "shut down (a time limit, then destroy), set memory and vCPUs as declared, start",
           _r_resources, disruptive=True),
    Repair("bootstrap-agent", "reach root in the VM: the first BOOTSTRAP way that applies", _r_bootstrap),
    Repair("record-host-key", "record the VM's host key read through the guest agent, when none is known",
           _r_record_host_key),
    Repair("install-key", "put Scout's public key into the Scout user's authorized_keys (as root, through the agent)",
           _r_install_key),
    Repair("update-helper", "install the helper into the Scout user's ~/.local/bin over Scout's own ssh (no root)",
           _r_update_helper),
    Repair("move-home", "move /home/<user> to a data disk once (copy, compare, fstab, compare, retain both copies)",
           _r_move_home, disruptive=True),
    # disruptive: apt may upgrade tor or podman (their services restart) and the desktop image is rebuilt
    Repair("run-setup", "run setup.sh as root through the agent, with the files of SETUP.md §5.4", _r_run_setup,
           disruptive=True),
    Repair("rebuild", "a fresh OS disk from the pinned image, the same data disk, cloud-init with a host key Scout "
                      "generated and recorded first", _r_rebuild, disruptive=True, at_startup=False),
)
REPAIR_BY_NAME = {r.name: r for r in REPAIRS}


# -- bootstrap: reaching root on a VM with no guest agent yet -------------------------------------------------------

@dataclass(frozen=True)
class Way:
    name: str
    meaning: str
    why_not: Callable[[Context], str | None]     # None: it applies here
    run: Callable[[Context], str]
    disruptive: bool = False


def _w_agent_why_not(c: Context) -> str | None:
    why = c.backend.agent_ping(c.spec.domain)
    return None if why is None else f"the agent does not answer ({scrub(why, 120)})"


def _w_channel_why_not(c: Context) -> str | None:
    if c.flags.get("no-boot"):
        return "the VM did not boot after its start"
    if c.info().channel:
        return "the domain already has the agent's channel"
    return None


def _w_channel(c: Context) -> str:
    """A VM made by hand often has qemu-guest-agent installed (Ubuntu's cloud images do) and no virtio channel for
    it, so the agent never starts: the channel goes into the definition and the domain starts again (the package's
    udev rule starts the agent once the port is there). When the agent still does not answer, the next way runs."""
    how = _restart_with(c, lambda: c.backend.add_channel(c.spec.domain))
    c.cache.clear()
    if not _wait_agent(c, BOOT_SECONDS):
        raise VmError("the channel was added, but no agent answers after the start (qemu-guest-agent is probably "
                      "not installed in the VM)")
    return f"shut down ({how}), the agent's virtio channel added to the definition, started; the agent answers"


def _w_customize_why_not(c: Context) -> str | None:
    if c.flags.get("no-boot"):
        return "the VM did not boot after its start: an agent installed in it would not help"
    tools = c.tools()
    if not tools.get("virt-customize"):
        return "virt-customize is not installed on the hypervisor"
    disk = c.info().os_disk()
    if disk is None or not disk.source:
        return "the domain's OS disk cannot be told from its definition"
    return None


def _os_disk_path(c: Context) -> str:
    disk = c.info().os_disk()
    if "/" in disk.source and not disk.source.startswith("/"):        # pool/volume
        pool, _, vol = disk.source.partition("/")
        path = c.backend.vol_path(pool, vol)
        if path is None:
            raise VmError(f"the OS disk's volume {disk.source} has no path")
        return path
    return disk.source


def _w_customize(c: Context) -> str:
    path = _os_disk_path(c)
    args = ["virt-customize", "-q", "-a", path, "--install", "qemu-guest-agent", "--run-command",
            "systemctl enable qemu-guest-agent"]

    def change() -> None:
        if not c.info().channel:
            c.backend.add_channel(c.spec.domain)
        r = c.backend.hv.run(args, timeout=c.limit(CUSTOMIZE_SECONDS), check=False)
        if r.returncode != 0 and c.tools().get("sudo"):
            r = c.backend.hv.run(["sudo", "-n", *args], timeout=c.limit(CUSTOMIZE_SECONDS), check=False)
        if r.returncode != 0:
            from .vm_libvirt import _tail
            raise VmError(f"virt-customize failed: {_tail(r.stderr)}")
    how = _restart_with(c, change)
    if not _wait_agent(c, BOOT_SECONDS):
        raise VmError("the agent was installed, but does not answer after the start")
    return f"shut down ({how}), qemu-guest-agent installed with virt-customize on the hypervisor, started"


def _w_rebuild_why_not(c: Context) -> str | None:
    if not c.allow_rebuild:
        return "a task's startup never rebuilds (the task pauses route-down; `python -m scout vm repair` does it)"
    if c.state() != "missing" and c.info().data_disk() is None and _ssh_kind(c.ssh()) == "connected":
        return (f"the VM works over ssh and has no data disk: a rebuild would lose {LOST_WITHOUT_DATA}; it is done "
                f"only when asked (`python -m scout vm rebuild {c.spec.name}`)")
    return None


BOOTSTRAP: tuple[Way, ...] = (
    Way("agent", "the guest agent already answers", _w_agent_why_not, lambda c: "the agent answers"),
    Way("channel", "the domain has no virtio channel for the agent: added to its definition, the domain started "
                   "again (an agent installed in the VM then answers)", _w_channel_why_not, _w_channel,
        disruptive=True),
    Way("virt-customize", "the package installed into the shut-down OS disk by virt-customize on the hypervisor (with "
                          "`sudo -n` when plain fails and sudo needs no password); the virtio channel added to the "
                          "domain's definition when it is missing", _w_customize_why_not, _w_customize,
        disruptive=True),
    Way("rebuild", "rebuild the VM from its declaration (the agent comes with cloud-init)", _w_rebuild_why_not,
        lambda c: rebuild(c, "no other way reaches root in the VM"), disruptive=True),
)


# -- rebuild -----------------------------------------------------------------------------------------------------

SEED_TOOLS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("cloud-localds", ("cloud-localds", "seed.iso", "user-data", "meta-data")),
    ("genisoimage", ("genisoimage", "-quiet", "-output", "seed.iso", "-volid", "cidata", "-joliet", "-rock",
                     "user-data", "meta-data")),
    ("mkisofs", ("mkisofs", "-quiet", "-output", "seed.iso", "-volid", "cidata", "-joliet", "-rock", "user-data",
                 "meta-data")),
    ("xorriso", ("xorriso", "-as", "mkisofs", "-quiet", "-output", "seed.iso", "-volid", "cidata", "-joliet",
                 "-rock", "user-data", "meta-data")),
)

IMAGE_SCRIPT = r"""set -eu
uri=$1; pool=$2; vol=$3; url=$4; sha=$5
d=$(mktemp -d); trap 'rm -rf "$d"' EXIT
verify() {
  virsh -c "$uri" vol-download --pool "$pool" "$vol" "$d/check"
  got=$(sha256sum "$d/check" | cut -d' ' -f1)
  [ "$got" = "$sha" ] || { echo "cached image sha256 is $got, not the pinned $sha" >&2; exit 3; }
}
if virsh -c "$uri" vol-info --pool "$pool" "$vol" >/dev/null 2>&1; then verify; echo have; exit 0; fi
curl -fsSL --retry 3 -o "$d/image" "$url"
got=$(sha256sum "$d/image" | cut -d' ' -f1)
[ "$got" = "$sha" ] || { echo "the image's sha256 is $got, not the pinned $sha" >&2; exit 3; }
virsh -c "$uri" vol-create-as "$pool" "$vol" "$(wc -c < "$d/image" | tr -d ' ')" --format qcow2 >/dev/null
virsh -c "$uri" vol-upload --pool "$pool" "$vol" "$d/image"
verify
echo fetched
"""

SEED_SCRIPT = r"""set -eu
uri=$1; pool=$2; vol=$3; shift 3
d=$(mktemp -d); trap 'rm -rf "$d"' EXIT; chmod 0700 "$d"
tar -x -f - -C "$d"
cd "$d"
"$@" >/dev/null
virsh -c "$uri" vol-upload --pool "$pool" "$vol" seed.iso
echo seeded
"""


def user_data(spec: VmSpec, pubkey: str, host_private: str, host_public: str, *, blank: bool = False) -> str:
    """The cloud-init user data of a VM Scout builds: the data disk mounted before anything else (bootcmd: the same
    script fstab and move-home use; the Scout user with the uid its files on the data disk have), the Scout user with
    Scout's public key, the host key Scout generated, no password login, the guest agent, then Tailscale (its state
    is on the data disk: the VM rejoins the tailnet as the same machine). setup.sh then runs through the agent."""
    doc = {
        "hostname": spec.hostname,
        "bootcmd": [] if blank else [["sh", "-c", DATA_MOUNT]],
        "users": [{"name": spec.user, "shell": "/bin/bash", "lock_passwd": True,
                   "ssh_authorized_keys": [pubkey]}],
        "ssh_pwauth": False,
        "disable_root": True,
        "ssh_deletekeys": True,
        "ssh_genkeytypes": [],
        "ssh_keys": {"ed25519_private": host_private, "ed25519_public": host_public},
        "package_update": True,
        "packages": list(spec.packages),
        "runcmd": [["systemctl", "enable", "--now", "qemu-guest-agent"],
                   ["sh", "-c", "command -v tailscale >/dev/null 2>&1 || curl -fsSL https://tailscale.com/install.sh "
                                "| sh"],
                   ["sh", "-c", "systemctl enable --now tailscaled && (tailscale status >/dev/null 2>&1 || true)"]],
    }
    if not blank:
        # cloud-init runs later modules even after a bootcmd error.
        for command in doc["runcmd"][1:]:
            command[2] = "test -f /run/scout-mounted || exit 1; " + command[2]
    return "#cloud-config\n" + yaml.safe_dump(doc, sort_keys=False, width=1000)


def _seed_tar(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = len(data), 0, 0o600
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _generation(c: Context) -> int:
    pattern = re.compile(rf"^{re.escape(c.spec.domain)}-os-(\d+)\.qcow2$")
    used = [int(m.group(1)) for v in c.backend.volumes(c.spec.pool) if (m := pattern.match(v))]
    return max(used, default=0) + 1


LOST_WITHOUT_DATA = ("the browser profiles and their sign-ins, the site profiles, podman's images and the PIA "
                     "secrets (docs/SETUP.md §7.4: the person's one step), and the tailnet identity (the new VM "
                     "joins with `sudo tailscale up` on its console)")


def _scope(c: Context) -> dict:
    return dict(host=c.decl.hypervisor.host, uri=c.spec.uri, pool=c.spec.pool, domain=c.spec.domain)


def _identity(c: Context, volume: str) -> dict:
    path = c.backend.vol_path(c.spec.pool, volume)
    if not path:
        raise VmError(f"cannot resolve storage identity for {volume}")
    # File-backed pools. The creation time distinguishes a replacement reusing the same inode.
    stat = c.backend.hv.run(["stat", "-c", "%d:%i:%w", "--", path]).stdout.decode().strip()
    if not stat or stat.endswith(":-"):
        raise VmError(f"cannot prove file identity for {volume}; volume retained")
    return dict(**_scope(c), volume=volume, path=path, stat=stat)


def _remember(c: Context, volume: str, kind: str) -> dict:
    item = _identity(c, volume)
    def change(d: dict) -> None:
        d.setdefault("volumes", []).append(dict(item, kind=kind))
        if kind == "data" and c.spec.name in d.get("initializing", {}):
            d["initializing"][c.spec.name] = item
        if kind == "seed":
            d.setdefault("pending_seeds", {})[c.spec.name] = item
    _update_state(change)
    return item


def _clean_seed(c: Context) -> None:
    s, lv = c.spec, c.backend
    item = _read_state().get("pending_seeds", {}).get(s.name)
    if not item:
        return
    vol = item["volume"]
    if (dict(item, kind="seed") not in _read_state().get("volumes", []) or
            any(item.get(k) != v for k, v in _scope(c).items())):
        raise VmError(f"unverified seed {vol}; retained for inspection")
    if vol not in lv.volumes(s.pool) and not lv.vol_path(s.pool, vol):
        _update_state(lambda d: d["pending_seeds"].pop(s.name))
        return
    if _identity(c, vol) != item:
        raise VmError(f"seed {vol} identity changed; retained for inspection")
    sources = (item["path"], f"{s.pool}/{vol}")
    if lv.state(s.domain) != "missing":
        for live, info in enumerate(_definitions(lv, s.domain)):
            disk = info.disk("sda")
            if disk and disk.device == "cdrom" and disk.source in sources:
                lv.eject(s.domain, live=bool(live))
    for domain in lv.domains():
        for info in _definitions(lv, domain):
            if any(d.source in sources for d in info.disks):
                raise VmError(f"seed {vol} still referenced; retained for inspection")
    if _identity(c, vol) != item:
        raise VmError(f"seed {vol} replaced; retained for inspection")
    lv.vol_delete(s.pool, vol)
    if vol in lv.volumes(s.pool):
        raise VmError(f"failed to delete seed {vol}; run vm repair again")
    _update_state(lambda d: d["pending_seeds"].pop(s.name))


def _restore_pin(address: str, previous: str | None, generated: str) -> None:
    p = known_hosts_path()
    with _locked(p):
        if known_key(address) != generated:
            return
        lines = [line for line in _known_lines() if line.split()[:1] != [address]]
        if previous:
            lines.append(f"{address} {previous}")
        _write_atomic(p, "".join(line + "\n" for line in lines))


def _rollback(c: Context, recovery: dict) -> None:
    """Replayable until the previous definition, pin and power state are back. Keep the seed on any doubt."""
    s, lv = c.spec, c.backend
    old = recovery["xml"]
    address = recovery["address"]
    if recovery["scope"] != _scope(c) or address != c.host().address:
        raise VmError("VM declaration changed during rebuild; restore the declaration before vm repair")
    if known_key(address) not in (recovery["previous"], recovery["generated"]):
        raise VmError("VM pin changed during rebuild; inspect known_hosts before vm repair")
    data = recovery["data"]
    if data and (data["volume"] != s.data_volume or _identity(c, s.data_volume) != data):
        raise VmError("data volume changed during rebuild; preserve both copies and inspect vms.json")
    state = lv.state(s.domain)
    if state == "missing":
        if old:
            raise VmError("original domain disappeared during rebuild; inspect vms.json before recovery")
    elif lv.info(s.domain).xml != old:
        # libvirt normalizes XML on define. Identify our replacement by its staged disks instead.
        for item in (recovery["os"], recovery["seed"]):
            if _identity(c, item["volume"]) != item:
                raise VmError("rebuild volume changed; preserve the disks and inspect vms.json")
        for info in _definitions(lv, s.domain):
            os_disk, seed = info.os_disk(), info.disk("sda")
            if (not os_disk or os_disk.source != recovery["os"]["path"] or
                    not seed or seed.device != "cdrom" or seed.source != recovery["seed"]["path"]):
                raise VmError("unexpected domain during rebuild recovery; inspect vms.json before vm repair")
        if state != "shut off":
            # Even the immediate exception path may have lost contact mid-write.
            c.reset()
            manual = (f"Keep both disks and the seed. Check {s.domain} at the hypervisor console, wait for "
                      "cloud-init, setup and disk migration to finish, then shut down cleanly from the guest "
                      "and run `python -m scout vm repair`. Never force power off.")
            try:
                f = c.facts() if state == "running" else None
            except (VmError, HypervisorError, OSError) as exc:
                raise VmError(f"cannot verify replacement guest activity. {manual}") from exc
            if (not f or f.moving or f.setup.startswith("running") or
                    f.cloud_init not in ("done", "error", "disabled")):
                raise VmError(f"replacement guest work still running or unverified. {manual}")
            lv.shutdown(s.domain, force=False)
            if lv.state(s.domain) != "shut off":
                raise VmError(f"replacement did not stop. {manual}")
        if old:
            lv.define(old)
        else:
            lv.undefine(s.domain)
    _restore_pin(address, recovery["previous"], recovery["generated"])
    if recovery["state"] == "running":
        lv.start(s.domain)
    _update_state(lambda d: d["rebuilds"].pop(s.name))
    c.reset()


def rebuild(c: Context, why: str) -> str:
    """A fresh OS disk from the pinned image, the same data disk, cloud-init. Never for a VM a live task uses."""
    s, lv = c.spec, c.backend
    busy = live_tasks()
    if busy:
        raise VmError(f"live tasks use the VM ({', '.join(busy)}): it is never rebuilt under them; run `python -m "
                      "scout vm repair` once they end")
    lost = ""
    original_state = lv.state(s.domain)
    existing = original_state != "missing"
    if existing:
        have = _attached(c)
        if not have and lv.agent_ping(s.domain) is None:
            f = c.facts()
            if f and (f.data_disk or f.data_label):
                raise VmError("guest data disk absent from domain definition; keeping both copies")
            _r_move_home(c, "before a rebuild")
            c.reset()
            have = _attached(c)
        if have:
            f = c.facts()
            if not f or not f.home_on_data:
                raise VmError("data move incomplete or unverified; keeping both disks and the old VM. "
                              "Verify both mounts and run vm repair before rebuilding")
        elif s.data_volume in lv.volumes(s.pool):
            raise VmError("detached data disk; keeping both copies until migration can be verified")
    initializing = _unfinished_data(c)
    if initializing and existing and have:
        # A previous move finished both mounts but the client missed its acknowledgement.
        _update_state(lambda d: d["initializing"].pop(s.name))
        initializing = None
    data_new = initializing is not None or s.data_volume not in lv.volumes(s.pool)
    if data_new:
        lost = LOST_WITHOUT_DATA
    # Keep an unfinished volume out of bootcmd. Only move-home may initialize it after cloud-init.
    data_id = initializing if data_new else _identity(c, s.data_volume)
    # the base image, pinned by sha256, cached as a volume of the pool
    cache = hashlib.sha256(json.dumps([_scope(c), s.image.sha256]).encode()).hexdigest()
    image = _read_state().get("images", {}).get(cache)
    if not image:
        image = s.image.volume if s.image.volume in lv.volumes(s.pool) else "scout-base-" + secrets.token_hex(16)
    r = lv.hv.run(["sh", "-c", IMAGE_SCRIPT, "scout-image", lv.uri, s.pool, image, s.image.url,
                   s.image.sha256], timeout=c.limit(IMAGE_SECONDS), check=False)
    if r.returncode != 0:
        from .vm_libvirt import _tail
        raise VmError(f"the base image could not be fetched on the hypervisor: {_tail(r.stderr)}")
    _update_state(lambda d: d.setdefault("images", {}).update({cache: image}))
    host = c.host()
    tools = c.tools()
    tool = next((argv for name, argv in SEED_TOOLS if tools.get(name)), None)
    if tool is None:
        raise VmError("the hypervisor has no tool to make a cloud-init seed (cloud-localds, genisoimage, mkisofs, "
                      "xorriso); fix: install cloud-image-utils or genisoimage there")
    gen = _generation(c)
    os_vol = s.os_volume(gen)
    lv.vol_clone(s.pool, image, os_vol)
    lv.vol_resize(s.pool, os_vol, s.os_disk_gb)
    os_id = _remember(c, os_vol, "os")
    old = lv.info(s.domain) if existing else None
    previous = known_key(host.address)
    private, public = generate_host_key(s.name)
    meta = f"instance-id: {s.domain}-{gen}\nlocal-hostname: {s.hostname}\n"
    seed = _seed_tar({"user-data": user_data(s, c.pubkey(), private, public, blank=data_new), "meta-data": meta})
    seed_vol = f"{s.domain}-seed-{secrets.token_hex(16)}.iso"
    lv.virsh("vol-create-as", s.pool, seed_vol, "8M", "--format", "raw")
    seed_id = _remember(c, seed_vol, "seed")
    try:
        lv.hv.run(["sh", "-c", SEED_SCRIPT, "scout-seed", lv.uri, s.pool, seed_vol, *tool], data=seed,
                  timeout=c.limit(300.0))
        current = _identity(c, s.data_volume) if s.data_volume in lv.volumes(s.pool) else None
        if current != data_id or (existing and _attached(c) != have):
            raise VmError("data disk changed during staging; old VM retained")
        paths = {os_vol: os_id["path"], seed_vol: seed_id["path"]}
        if data_id:
            paths[s.data_volume] = data_id["path"]
        xml = domain_xml(DomainSpec(s.domain, s.memory_mb, s.vcpus, s.pool, os_vol,
                                    None if data_new else s.data_volume, seed_vol, s.network, s.arch, paths))
        if old:
            # Redefine in place with the original UUID. Never undefine an adopted UEFI domain.
            import xml.etree.ElementTree as ET
            uuid = ET.fromstring(old.xml).findtext("uuid")
            if uuid:
                xml = xml.replace("</name>", f"</name><uuid>{uuid}</uuid>", 1)
        journal = dict(scope=_scope(c), xml=old.xml if old else None, state=original_state,
                       address=host.address, previous=previous, generated=public, os=os_id, seed=seed_id,
                       data=data_id)
        _update_state(lambda d: d.setdefault("rebuilds", {}).update({s.name: journal}))
        if old:
            lv.shutdown(s.domain)
        lv.define(xml)
        record_host_key(host.address, public, s.name, "generated by Scout before first boot")
        lv.start(s.domain)
        c.reset()
        if not _wait_agent(c, BOOT_SECONDS):
            raise VmError("the rebuilt VM's guest agent did not answer")
        code, result, _ = c.guest("cloud-init-wait", [], timeout=CLOUD_INIT_SECONDS)
        if code or result.strip() != b"cloud_init=done":
            raise VmError("cloud-init failed or did not finish")
        if data_new:
            _r_move_home(c, "initialize the new data disk")
            c.reset()
        f = c.facts()
        if not _attached(c) or not f or not f.home_on_data:
            raise VmError("rebuilt VM failed data mount or ID mapping verification")
        lv.autostart(s.domain)

        def note(d: dict) -> None:
            d["rebuilds"].pop(s.name)
            d.setdefault("vms", {})[s.name] = {"built": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "generation": gen,
                                               "host_key": fingerprint(public), "domain": s.domain}
        _update_state(note)
    except BaseException:
        # The inventory is authoritative even if interrupted immediately after either atomic rename.
        recovery = _read_state().get("rebuilds", {}).get(s.name)
        if recovery:
            _rollback(c, recovery)
        _clean_seed(c)
        raise
    _clean_seed(c)
    c.flags["rebuilt"] = True
    kept = [old.os_disk().source.rpartition("/")[2]] if old and old.os_disk() else []
    said = (f"rebuilt as generation {gen} from {s.image.name} ({s.image.sha256[:12]}), data disk {s.data_volume} "
            f"{'new' if data_new else 'kept'}, host key {fingerprint(public)} recorded before the first boot")
    if lost:
        c.flags["lost"] = lost
        said += f"; lost (no data disk could be kept): {lost}"
    if kept:
        said += f"; the old OS disk is kept ({', '.join(kept)})"
    return said


# -- the loop ------------------------------------------------------------------------------------------------------

@dataclass
class Action:
    repair: str
    why: str
    outcome: str                      # ok, failed, skipped, waits, planned, needs-rebuild
    detail: str = ""
    seconds: float = 0.0


@dataclass
class VmReport:
    vm: str
    findings: dict[str, Finding] = field(default_factory=dict)        # after the repairs
    before: dict[str, Finding] = field(default_factory=dict)          # the first check
    actions: list[Action] = field(default_factory=list)
    problem: str = ""                                                 # the VM could not be checked at all
    rebuild_needed: bool = False

    @property
    def drift(self) -> list[str]:
        return [n for n, f in self.findings.items() if f.status == DRIFTED]

    def lines(self) -> list[str]:
        out = [f"vm {self.vm}:" + (f" {self.problem}" if self.problem else "")]
        for a in self.actions:
            out.append(f"  {a.outcome.upper():<7} {a.repair:<16} {a.detail or a.why}")
        for n, f in self.findings.items():
            fix = f" (repair: {f.repair})" if f.repair and f.status != OK else ""
            out.append(f"  {f.status:<7} {n:<16} {f.evidence}{fix}")
        return out


def backend_for(spec: VmSpec, decl: Declaration, **kw: Any) -> Any:
    hv = Hypervisor(decl.hypervisor.host, decl.hypervisor.user, decl.hypervisor.key)
    return BACKENDS[spec.backend](hv, spec.uri, **kw)


BACKENDS: dict[str, type] = {"libvirt": Libvirt}


def _contexts(name: str | None, *, decl: Declaration | None = None, backend: Any = None,
              **kw: Any) -> tuple[Declaration, list[Context]]:
    decl = decl or load_vms()
    if not decl.configured:
        raise VmError("no hypervisor is configured: Scout cannot manage its VMs; fix: set SCOUT_HYPERVISOR_HOST, "
                      "SCOUT_HYPERVISOR_USER and SCOUT_HYPERVISOR_KEY in .env (docs/SETUP.md §5.7)")
    if name is not None and name not in decl.vms:
        raise VmError(f"{name!r} is not a VM declared in {decl.source} (declared: {', '.join(decl.vms) or 'none'}); "
                      "Scout never touches a domain that is not declared")
    specs = [decl.vms[name]] if name else list(decl.vms.values())
    return decl, [Context(s, decl, backend if backend is not None else backend_for(s, decl), **kw) for s in specs]


def status(name: str | None = None, **kw: Any) -> list[VmReport]:
    """Every check of every declared VM (or one), read only."""
    _, ctxs = _contexts(name, **kw)
    out = []
    for c in ctxs:
        rep = VmReport(c.spec.name)
        try:
            rep.findings = rep.before = check(c)
        except Exception as e:  # noqa: BLE001
            rep.problem = scrub(f"{type(e).__name__}: {e}")
        out.append(rep)
    return out


def repair(name: str | None = None, *, dry_run: bool = False, allow_rebuild: bool = True,
           seconds: float | None = None, force_rebuild: bool = False, **kw: Any) -> list[VmReport]:
    """The repairs each VM's drift calls for, in REPAIRS order, each at most once, the checks read again after each;
    then the checks once more. A disruptive repair waits for the live tasks that use the VM (reported); a rebuild only
    with `allow_rebuild`. Every action is one line in $SCOUT_HOME/vms.log."""
    _, ctxs = _contexts(name, dry_run=dry_run, allow_rebuild=allow_rebuild, **kw)
    reports = []
    for c in ctxs:
        if seconds is not None:
            c.deadline = c.clock() + seconds
        reports.append(_repair_one(c, force_rebuild))
    return reports


@contextmanager
def repair_lock(vm: str, seconds: float | None) -> Iterator[None]:
    """One repair of a VM at a time on this machine (two runs starting together): the second waits for the first,
    within its own time limit, then checks again."""
    from .config import scout_home
    scout_home()
    fd = os.open(home_path(f"vm-{vm}.repair.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    end = time.monotonic() + (3600.0 if seconds is None else max(0.0, seconds))
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise VmError(f"another repair of {vm} runs on this machine; this one waited for it and stops "
                                  "here (the next check goes on)") from None
                time.sleep(1.0)
        yield
    finally:
        os.close(fd)


def _repair_one(c: Context, force_rebuild: bool) -> VmReport:
    if c.dry_run:
        return _repair_locked(c, force_rebuild)
    try:
        with repair_lock(c.spec.name, c.left()):
            _reconcile(c)
            return _repair_locked(c, force_rebuild)
    except (VmError, HypervisorError, OSError) as e:
        return VmReport(c.spec.name, problem=scrub(e))


def _repair_locked(c: Context, force_rebuild: bool) -> VmReport:
    rep = VmReport(c.spec.name)
    tried: set[str] = set()
    findings = rep.before = check(c)
    if findings["hypervisor"].status != OK:
        rep.findings, rep.problem = findings, findings["hypervisor"].evidence
        return rep
    for _ in range(MAX_ROUNDS):
        wanted = {f.repair: (n, f) for n, f in findings.items() if f.status != OK and f.repair}
        if force_rebuild and "rebuild" not in tried:
            wanted = {"rebuild": ("rebuild", Finding(DRIFTED, "the person asked for a rebuild (`scout vm rebuild`)",
                                                     "rebuild"))}
        todo = [r for r in REPAIRS if r.name in wanted and r.name not in tried]
        if not todo:
            break
        if c.dry_run:
            for r in todo:
                check_name, f = wanted[r.name]
                rep.actions.append(Action(r.name, f"{check_name}: {f.evidence}", "planned",
                                          f"would {r.meaning}" + _would_wait(c, r)))
            break
        r = todo[0]
        tried.add(r.name)
        check_name, f = wanted[r.name]
        why = f"{check_name}: {f.evidence}"
        act = _run_repair(c, r, why)
        rep.actions.append(act)
        if act.outcome == "failed" and r.name in ("move-home", "run-setup", "rebuild", "bootstrap-agent"):
            break
        if act.outcome == "needs-rebuild":
            rep.rebuild_needed = True
        if c.left() is not None and c.left() <= 0:
            break
        c.reset()
        findings = check(c)
    if not c.dry_run and rep.actions:
        c.reset()
        findings = check(c)
    rep.findings = findings
    domain = findings.get("domain")
    if not c.allow_rebuild and domain is not None and domain.status != OK and domain.repair == "rebuild":
        rep.rebuild_needed = True
    return rep


def _would_wait(c: Context, r: Repair) -> str:
    if r.disruptive and live_tasks():
        return f" (waits: live tasks use the VM: {', '.join(live_tasks())})"
    if r.name == "rebuild" and not c.allow_rebuild:
        return " (not from a task's startup)"
    return ""


def _run_repair(c: Context, r: Repair, why: str) -> Action:
    vm = c.spec.name
    if r.name == "rebuild" and not c.allow_rebuild:
        log_action(vm, r.name, why, 0.0, "needs-rebuild", "a task's startup never rebuilds")
        return Action(r.name, why, "needs-rebuild", "a rebuild is needed; a task's startup never rebuilds: `python -m "
                                                    "scout vm repair` (or the next unattended session) does it")
    if not r.disruptive and r.name != "bootstrap-agent":
        return _perform(c, r, why)
    try:
        with use_lease(maintenance=True):
            busy = live_tasks()
            if busy:
                raise VmError(f"live tasks use the VM ({', '.join(busy)}); run vm repair after them")
            facts = c.cache.get("facts")
            if facts and (facts.moving or (facts.setup.startswith("running") and r.name != "run-setup")):
                raise VmError("guest maintenance is in progress; wait for it to finish")
            p = _pending(c)
            _write_atomic(p, r.name)
            act = _perform(c, r, why)
            inventory = _read_state()
            if not c.flags.get("guest_pending") and not any(
                    vm in inventory.get(key, {}) for key in ("pending_seeds", "rebuilds")):
                p.unlink()
            return act
    except VmError as e:
        detail = f"waits: {e}"
        log_action(vm, r.name, why, 0.0, "waits", detail)
        return Action(r.name, why, "waits", detail)


def _perform(c: Context, r: Repair, why: str) -> Action:
    vm = c.spec.name
    c.notify(f"vm {vm}: {r.name}: {scrub(why, 200)}")
    began = c.clock()
    try:
        detail = r.run(c, why)
        outcome = "ok"
    except (HypervisorError, VmError, OSError) as e:
        detail, outcome = scrub(e, 900), "failed"
        if r.name == "bootstrap-agent" and not c.allow_rebuild and "rebuild:" in str(e):
            outcome = "needs-rebuild"
    took = c.clock() - began
    log_action(vm, r.name, why, took, outcome, detail)
    c.notify(f"vm {vm}: {r.name}: {outcome}: {scrub(detail, 300)}")
    return Action(r.name, why, outcome, scrub(detail, 900), took)


# -- a task's startup and the doctor ---------------------------------------------------------------------------------

VM_PROBES = ("browser-config", "vm-name", "vm-ssh", "vm-helper")


@dataclass
class StartupOutcome:
    notes: list[str] = field(default_factory=list)
    pause: str | None = None            # the task pauses route-down with this reason (a rebuild is needed)
    repaired: bool = False


def at_startup(report: Any, *, unattended: bool = False, seconds: float | None = None) -> StartupOutcome:
    """N9's VM probes failed or warned at a task's startup: in auto the matching repairs run (within
    STARTUP_REPAIR_SECONDS; a rebuild only in an unattended session), then the probes again, and their notes replace
    the old ones. In report mode the drift is a note. Never raises."""
    out = StartupOutcome()
    ctx = getattr(report, "ctx", None)
    if ctx is None:
        return out
    bad = [n for n in ("vm-ssh", "vm-helper") if n in ctx.results and ctx.results[n].status in ("FAIL", "WARN")]
    if not bad:
        return out
    try:
        mode = manage_mode()
        if mode == "off":
            return out
        decl = load_vms()
        if not decl.configured:
            out.notes.append("vm: Scout could repair the browser VM itself with a hypervisor to reach it; fix: the "
                             "one-time step of docs/SETUP.md §5.7 (SCOUT_HYPERVISOR_HOST, SCOUT_HYPERVISOR_USER, "
                             "SCOUT_HYPERVISOR_KEY)")
            return out
        browser = [s.name for s in decl.vms.values() if s.role == "browser"]
        if not browser:
            return out
        if mode == "report":
            for rep in status(browser[0], decl=decl):
                drift = [f"{n} ({rep.findings[n].evidence})" for n in rep.drift]
                if drift:
                    out.notes.append(f"vm {rep.vm}: drift: {'; '.join(drift)[:500]}. SCOUT_VM_MANAGE=report: nothing "
                                     "was repaired. Fix: `python -m scout vm repair`.")
            return out
        reports = repair(browser[0], decl=decl, allow_rebuild=unattended, doctor_ctx=ctx,
                         seconds=STARTUP_REPAIR_SECONDS if seconds is None else seconds)
    except Exception as e:  # noqa: BLE001 - the startup check goes on with N9's notes
        out.notes.append(f"vm: could not be repaired ({scrub(f'{type(e).__name__}: {e}', 300)})")
        return out
    for rep in reports:
        for a in rep.actions:
            out.notes.append(f"vm {rep.vm}: {a.repair}: {a.outcome}: {a.detail[:300]}")
            out.repaired = out.repaired or a.outcome == "ok"
        if rep.rebuild_needed:
            out.pause = (f"the browser VM {rep.vm} needs a rebuild ({'; '.join(rep.drift) or 'it cannot be reached'}), "
                         "and a task's startup never rebuilds. Run `python -m scout vm repair` (or let the next "
                         "unattended session do it)")
    if out.repaired:                      # N9's probes again, with a fresh context: their notes replace the old ones
        from . import doctor
        fresh = doctor.Context(http_seconds=ctx.http_seconds, vm_seconds=doctor.STARTUP_VM_SECONDS)
        again = doctor.run(fresh, tuple(p for p in doctor.PROBES if p.name in VM_PROBES))
        prefixes = tuple(f"{n}:" for n in VM_PROBES)
        report.notes[:] = [n for n in report.notes if not n.startswith(prefixes)]
        for p, r in again:
            ctx.results[p.name] = r
            if r.status in ("WARN", "FAIL"):
                report.notes.append(f"{p.name}: {r.detail.rstrip('.')}." + (f" Fix: {r.fix}." if r.fix else ""))
            for var, value in r.use.items():
                os.environ[var] = value
    return out


def doctor_result(ctx: Any) -> tuple[str, str, str]:
    """For `scout doctor`'s vm-manage probe: (status, detail, fix). Read only: report mode, whatever the setting."""
    try:
        mode = manage_mode()
    except VmError as e:
        return "FAIL", str(e).split("; fix: ")[0], str(e).split("; fix: ")[-1]
    if mode == "off":
        return "SKIP", f"skipped: {MANAGE_VAR}=off: Scout checks and repairs nothing on its VMs", ""
    try:
        decl = load_vms()
    except Exception as e:  # noqa: BLE001 - ConfigError, VmError
        return "FAIL", f"the VM declarations could not be read: {e}", "fix the file and key named (config/vms.yaml)"
    if not decl.configured:
        return ("SKIP", "skipped: no hypervisor is configured (SCOUT_HYPERVISOR_HOST): Scout cannot manage its VMs; "
                        "docs/SETUP.md §5.7 is the person's one-time step", "")
    try:
        reports = status(decl=decl, doctor_ctx=ctx)
    except VmError as e:
        return "WARN", str(e), "python -m scout vm status"
    bad = []
    for rep in reports:
        if rep.problem:
            bad.append(f"{rep.vm}: {rep.problem}")
        bad += [f"{rep.vm} {n}: {rep.findings[n].evidence}" for n in rep.drift]
    if not bad:
        return "OK", f"no drift on {', '.join(r.vm for r in reports)} ({MANAGE_VAR}={mode})", ""
    later = ("Scout repairs it by itself at the next task's start" if mode == "auto"
             else f"{MANAGE_VAR}=report: Scout repairs nothing by itself")
    return "WARN", "; ".join(bad)[:800], f"`python -m scout vm repair` ({later}; `--dry-run` shows the plan)"


# -- the command ------------------------------------------------------------------------------------------------------

def cmd_vm(a: Any) -> int:
    """python -m scout vm status|repair|rebuild: the person's commands (they run in every mode but off)."""
    try:
        mode = manage_mode()
    except VmError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if mode == "off":
        print(f"error: {MANAGE_VAR}=off: Scout's VM management is off; fix: set {MANAGE_VAR}=auto or report in .env",
              file=sys.stderr)
        return 2
    try:
        if a.vm_cmd == "status":
            reports = status(a.name)
        elif a.vm_cmd == "repair":
            reports = repair(a.name, dry_run=a.dry_run)
        else:
            reports = repair(a.name, force_rebuild=True)
    except Exception as e:  # noqa: BLE001 - ConfigError, VmError: the cause and the fix
        print(f"error: {scrub(e, 800)}", file=sys.stderr)
        return 2
    if getattr(a, "json", False):
        print(json.dumps([{"vm": r.vm, "problem": r.problem,
                           "findings": {n: f.__dict__ for n, f in r.findings.items()},
                           "actions": [x.__dict__ for x in r.actions]} for r in reports], indent=1))
    else:
        for r in reports:
            print("\n".join(r.lines()))
    failed = any(x.outcome == "failed" for r in reports for x in r.actions)
    return 1 if failed or any(r.problem for r in reports) else 0
