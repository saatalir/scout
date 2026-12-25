"""Phase 3 D1 — the disposable desktop: a container on the browser VM with a virtual screen, a window manager and
Chromium, opened per task and removed when the task closes it (or ends).

Scout drives it only through the `scout-browser desktop-*` helper commands over SSH (Scout's key, BatchMode),
and, since V2 C6, through `computer_act` (scout/computer/loop.py: command lines, the element table over AT-SPI,
every line judged by the gate); the vision loop (`scout/vision.py`) acts there only when the desktop helper cannot be
reached. The container (rootless podman) has
no capabilities, a read-only root, no access to the VM's loopback services (the signed-in browsers' DevTools
ports), and its live view (noVNC) is published on the VM's 127.0.0.1 only; Scout reaches it through an SSH tunnel.

V2 C4: the image carries `desk-helper` (deploy/desktop/), which `scout/computer/desktop_backend.py` drives over
one ssh connection per task (the element table over AT-SPI, XTest input). The image is Scout's to build, with no
sudo on the VM: its label `scout.desktop.hash` holds the sha256 of the files in `IMAGE_FILES`; when the image is
missing or its label differs from the repository's, `ensure_image` copies those files over ssh and runs `podman
build` as the Scout user (rootless), saying what it does and how long it took; a failed build names the cause and
the fix (`BUILD_FAILURES`).

Limits, by design:
- No Tor route: with the task's Tor choice on, the desktop is not opened (it would leave without Tor).
- Files the desktop's browser downloads stay in the container until `desktop_close` or file hand-off cleanup copies them out; each passes
  the same verification as any download. Removing the container removes everything else.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import re
import shlex
import subprocess
import sys
import tarfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .browser import hosts
from .browser.config import Profile

DESKTOP_TOOLS = [
    {"type": "function", "function": {
        "name": "desktop_open",
        "description": "Open a URL in a disposable desktop (a fresh browser and desktop apps on a virtual screen, "
                       "removed afterwards). Only when the real browser cannot do the step: a native dialog, a "
                       "plugin, a page that breaks under automation, a desktop app. Then act with computer_act "
                       "(command lines; the answer to desktop_open is the first screen); desktop_close when done.",
        "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
    {"type": "function", "function": {
        "name": "desktop_close",
        "description": "Close the desktop: files its browser downloaded are copied out and verified first.",
        "parameters": {"type": "object", "properties": {}, "required": []}}},
]
DESKTOP_TOOL_NAMES = {t["function"]["name"] for t in DESKTOP_TOOLS}


# -- the image (V2 C4) ---------------------------------------------------------------------------------------------
IMAGE = "scout-desktop"                       # the default tag; the VM's scout-browser may run another
                                              # (SCOUT_DESKTOP_IMAGE there): `image_tag` asks it which, once per start
IMAGE_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}")     # a tag Scout puts on a podman command line
IMAGE_LABEL = "scout.desktop.hash"
DESKTOP_DIR = Path(__file__).resolve().parent.parent / "deploy" / "desktop"
# What the image is built from, and what its label's hash covers: the Containerfile and every file it copies
# (`test_the_containerfile_copies_every_file_the_hash_covers`). A file of deploy/desktop/ that is not in the image is
# listed in NOT_IN_IMAGE.
IMAGE_FILES = ("Containerfile", "desktop-entry", "desk-helper")
NOT_IN_IMAGE = ("fixture_app.py",)            # the live check's GTK app (scripts/desktop_check.py copies it in)
EXECUTABLE = ("desktop-entry", "desk-helper")
STATE_SECONDS = 30.0                          # asking podman about the image
BUILD_SECONDS = 1800.0                        # a whole build on the 2-core VM, downloads included
TAG_SECONDS = 30.0                            # asking scout-browser which tag it runs
STOP_SECONDS = 60.0                           # desktop-stop
START_SECONDS = 150.0                         # desktop-start (the container and its browser's first window)
TUNNEL_SECONDS = 10.0                         # the live view's tunnel
# The whole of `Desktop.start`, a first build included: the sum of its steps' own limits (each step stops at its
# own). desktop_open's tool limit is at least this (scout/agent.py), so a first build never outlives the call.
OPEN_SECONDS = TAG_SECONDS + 2 * STATE_SECONDS + BUILD_SECONDS + STOP_SECONDS + START_SECONDS + TUNNEL_SECONDS
BUILD_ESTIMATE = "5 to 15 minutes"            # what the person is told a first build takes (Debian packages ~1 GB)


class DesktopImageError(hosts.BrowserHostError):
    """The image cannot be checked or built; the message names the cause and the fix."""


class DesktopCancelled(hosts.BrowserHostError):
    """The caller gave up on a start (its time ran out): nothing more is made, and what was made is removed."""


@dataclass(frozen=True)
class BuildFailure:
    pattern: re.Pattern
    cause: str
    fix: str


# What a failed `podman build` (or the copy before it) says, read in order: the first match decides.
BUILD_FAILURES: tuple[BuildFailure, ...] = (
    BuildFailure(re.compile(r"podman: (command )?not found|podman: No such file", re.I),
                 "podman is not installed on the VM",
                 "rerun deploy/browser-vm/setup.sh on the VM (it installs podman)"),
    BuildFailure(re.compile(r"no space left on device", re.I),
                 "the VM's disk is full", "free space on the VM (`podman system prune` as the Scout user removes old "
                                          "images), then open the desktop again"),
    BuildFailure(re.compile(r"Temporary failure resolving|Could not resolve|Failed to fetch|Unable to fetch|"
                            r"connection (refused|timed out)|i/o timeout|TLS handshake", re.I),
                 "the VM could not download the base image or Debian's packages",
                 "check the VM's internet access (ssh to it and try `podman pull "
                 "docker.io/library/debian:bookworm-slim`), then open the desktop again"),
    BuildFailure(re.compile(r"newuidmap|subuid|subgid|user namespaces|cannot set up namespace", re.I),
                 "rootless podman is not set up for the Scout user",
                 "rerun deploy/browser-vm/setup.sh on the VM (it sets up subuid and subgid), then open the desktop "
                 "again"),
    BuildFailure(re.compile(r"Unable to locate package|has no installation candidate", re.I),
                 "a package the Containerfile names is not in Debian",
                 "fix the package list in deploy/desktop/Containerfile"),
    BuildFailure(re.compile(r"tar: |mktemp: ", re.I),
                 "copying deploy/desktop/ to the VM failed",
                 "check that the VM's temporary folder is writable, then open the desktop again"),
)


def image_files(folder: Path | None = None) -> dict[str, bytes]:
    """One snapshot of the image's files (each read once): the label and the archive are both made from it, so a
    file changed meanwhile can never be packaged under the old label."""
    folder = folder or DESKTOP_DIR
    return {name: (folder / name).read_bytes() for name in IMAGE_FILES}


def image_hash(folder: Path | None = None, files: dict[str, bytes] | None = None) -> str:
    """The sha256 of the image's files (names and bytes, in IMAGE_FILES order): the image's label."""
    files = files if files is not None else image_files(folder)
    h = hashlib.sha256()
    for name in IMAGE_FILES:
        h.update(name.encode() + b"\0" + files[name] + b"\0")
    return h.hexdigest()


def image_tar(folder: Path | None = None, files: dict[str, bytes] | None = None) -> bytes:
    """The image's files as a tar stream (fixed times and owners; the scripts executable)."""
    files = files if files is not None else image_files(folder)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name in IMAGE_FILES:
            data = files[name]
            info = tarfile.TarInfo(name)
            info.size, info.mtime, info.mode = len(data), 0, 0o755 if name in EXECUTABLE else 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _ssh(host: Any, remote: list[str], *, timeout: float, data: bytes | None = None) -> subprocess.CompletedProcess:
    """One command on the VM over ssh (rule 8: SSH_OPTS, the target after `--`)."""
    argv = ["ssh", *hosts.SSH_OPTS, *host.ssh_opts, "--", host.target, shlex.join(remote)]
    try:
        return subprocess.run(argv, input=data, stdin=None if data is not None else subprocess.DEVNULL,
                              capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise DesktopImageError(f"ssh {host.target} {remote[0]} took longer than {timeout:.0f}s; fix: run "
                                "`python -m scout doctor`") from None


def check_tag(tag: Any) -> str:
    """A tag as the VM named it, checked before it goes on a command line (never an option, never a space)."""
    if not isinstance(tag, str) or not IMAGE_TAG.fullmatch(tag):
        raise DesktopImageError(f"the VM names the desktop image {str(tag)[:60]!r}, which is not an image tag; fix: "
                                "set SCOUT_DESKTOP_IMAGE on the VM to a plain tag (or unset it: scout-desktop)")
    return tag


def image_tag(profile: Profile, timeout: float = TAG_SECONDS) -> str:
    """The tag the VM's desktop-start runs (scout-browser's SCOUT_DESKTOP_IMAGE, else scout-desktop), from its own
    `version` answer: inspection, the build and the start then use the same one. A helper too old to say: the
    default, which is what it runs."""
    try:
        info = _run(hosts.run_helper(profile, "version", timeout=timeout))
    except hosts.BrowserHostError:
        return IMAGE
    return check_tag(info.get("image") or IMAGE)


def image_state(host: Any, timeout: float = STATE_SECONDS, image: str = IMAGE) -> tuple[str, str]:
    """("current" | "old" | "missing", detail): the image `image` on the VM against the repository's
    deploy/desktop/."""
    tag = check_tag(image)
    r = _ssh(host, ["podman", "image", "inspect", "--format", f'{{{{ index .Config.Labels "{IMAGE_LABEL}" }}}}',
                    tag], timeout=timeout)
    err = r.stderr.decode(errors="replace")
    if r.returncode != 0:
        if r.returncode == 255:
            raise DesktopImageError(f"ssh {host.target} failed: {err.strip()[-300:]}; fix: run `python -m scout "
                                    "doctor`")
        if r.returncode == 127 or re.search(r"podman: (command )?not found", err, re.I):
            raise DesktopImageError("podman is not installed on the VM; fix: rerun deploy/browser-vm/setup.sh there")
        if re.search(r"image not known|no such image|failed to find image", err, re.I):
            return "missing", f"there is no {tag} image on the VM"
        raise DesktopImageError(f"podman image inspect failed on the VM: {err.strip()[-300:]}")
    label = r.stdout.decode(errors="replace").strip()
    want = image_hash()
    if label == want:
        return "current", f"the {tag} image matches deploy/desktop/ ({want[:12]})"
    shown = label[:12] if re.fullmatch(r"[0-9a-f]{64}", label) else "none"
    return "old", f"the {tag} image was built from another deploy/desktop/ (label {shown}, here {want[:12]})"


def build_image(host: Any, timeout: float = BUILD_SECONDS, image: str = IMAGE,
                folder: Path | None = None) -> float:
    """Copy the image's files to the VM and build it there as the Scout user, tagged `image`; the seconds it took.
    The label and the archive come from one snapshot of the files."""
    script = ('set -e; d=$(mktemp -d "${TMPDIR:-/tmp}/scout-desktop-build.XXXXXX"); trap \'rm -rf "$d"\' EXIT; '
              'tar -x -C "$d"; podman build --label "$1" -t "$2" "$d"')
    files = image_files(folder)
    began = time.monotonic()
    r = _ssh(host, ["sh", "-c", script, "scout-desktop-build", f"{IMAGE_LABEL}={image_hash(files=files)}",
                    check_tag(image)], timeout=timeout, data=image_tar(files=files))
    if r.returncode != 0:
        text = (r.stderr + b"\n" + r.stdout).decode(errors="replace")
        f = next((f for f in BUILD_FAILURES if f.pattern.search(text)), None)
        last = " | ".join(line.strip() for line in r.stderr.decode(errors="replace").strip().splitlines()[-3:])
        if f is not None:
            raise DesktopImageError(f"building the desktop image failed: {f.cause}; fix: {f.fix} ({last[-300:]})")
        said = last[-400:] or "no message"
        raise DesktopImageError(f"building the desktop image failed (exit {r.returncode}): {said}; fix: read the "
                                "message, then open the desktop again (`podman build` runs as the Scout user on the "
                                "VM, no sudo)")
    return time.monotonic() - began


def _say(text: str) -> None:
    print(f"scout: {text}", file=sys.stderr, flush=True)


def ensure_image(host: Any, notify: Callable[[str], Any] = _say, image: str = IMAGE) -> str:
    """Build the image `image` (the tag the VM's desktop-start runs: `image_tag`) when it is missing or older than
    deploy/desktop/; what was there ("current", "old", "missing")."""
    state, detail = image_state(host, image=image)
    if state == "current":
        return state
    notify(f"{detail}: building it on the VM now, as the Scout user with rootless podman (no sudo); a first build "
           f"takes about {BUILD_ESTIMATE}, a change to deploy/desktop/ less")
    seconds = build_image(host, image=image)
    after, detail = image_state(host, image=image)
    if after != "current":
        raise DesktopImageError(f"the desktop image was built but does not carry deploy/desktop/'s hash ({detail}); "
                                "fix: run `python -m scout doctor` (another tag or a failing build on the VM)")
    notify(f"the desktop image was built in {seconds:.0f} s")
    return state


def desktop_name(task_id: str) -> str:
    name = re.sub(r"[^a-z0-9_-]+", "-", task_id.lower()).strip("-_")
    return (name or "task")[:40].rstrip("-_") or "task"


def _run(coro):
    return asyncio.run(coro)


def copy_download(d: Any, file: dict, destination: Path):
    """Fetch and verify a finished download, for both desktop_close and file hand-offs."""
    from .tools import web
    name = file["name"]
    data = d.fetch(name)
    if "bytes" in file and len(data) != file["bytes"]:
        raise OSError(f"{name} changed during desktop copy")
    kind = web.sniff_kind(data[:4096], "")
    return web.verify_bytes(data, f"desktop:{d.name}/{name}", "", web.safe_name(name, kind),
                            destination, kind=kind, expected_kind="any", names=[name])


class Desktop:
    def __init__(self, profile: Profile, name: str, notify: Callable[[str], Any] = _say):
        if profile.host.kind == "local":
            raise hosts.BrowserHostError("there is no disposable desktop in local mode (SCOUT_WHERE=local): "
                                         "it runs only on the browser VM")
        self.profile, self.name, self.notify = profile, name, notify
        self.info: dict = {}
        self.tunnel: subprocess.Popen | None = None
        self.live_view: str | None = None
        self.local_port: int | None = None
        self.adopted_tunnel: tuple[int, str] | None = None      # a tunnel an earlier run left for a person (C6)

    def helper(self, *args: str, timeout: float = 60.0) -> dict:
        return _run(hosts.run_helper(self.profile, *args, timeout=timeout))

    @property
    def container(self) -> str:
        """The immutable ID returned by podman run. A name can be reused by another task."""
        cid = self.info.get("container_id")
        if not isinstance(cid, str) or not re.fullmatch("[0-9a-f]{64}", cid):
            raise hosts.BrowserHostError("missing or invalid desktop container ID; check the VM manually")
        return cid

    def command(self, action: str, *args: str, timeout: float = 60.0) -> dict:
        return self.helper(action, self.name, "--container-id", self.container, *args, timeout=timeout)

    def backend(self, **kw: Any):
        """V2 C4: the computer-use backend of this desktop (one ssh connection to its desk-helper)."""
        from .computer.desktop_backend import VMDesktopBackend
        return VMDesktopBackend.for_desktop(self, **kw)

    def start(self, url: str, geometry: str = "1280x800") -> dict:
        """The image (built first when it is missing or old), then the container and its live view's tunnel.
        `cancelled` (set by the caller, a callable) is asked before every step that makes something: once the
        caller gave up (desktop_open's time ran out), no container is made, and one made meanwhile is removed."""
        image = image_tag(self.profile)
        self._go_on()
        ensure_image(self.profile.host, self.notify, image=image)
        self._go_on()
        self.info = self.helper("desktop-start", self.name, "--require-id", "--url", url,
                                "--geometry", geometry, timeout=START_SECONDS)
        _ = self.container  # validate before opening the tunnel
        try:
            self._go_on()
            self._open_tunnel()
            self._go_on()
        except Exception:
            self.stop()                            # cancelled or the tunnel failed: nobody else would close it
            raise
        return {"desktop": self.name, "size": f"{self.info['width']}x{self.info['height']}",
                "live_view": self.live_view}

    cancelled: Callable[[], bool] | None = None

    def _go_on(self) -> None:
        if self.cancelled is not None and self.cancelled():
            raise DesktopCancelled(f"the desktop {self.name} was not opened: desktop_open gave up waiting for it")

    def _open_tunnel(self, local: int | None = None) -> None:
        """The live view's tunnel: the VM's 127.0.0.1 view port to a free local port (rule 6: never 0.0.0.0)."""
        local = local or hosts.free_port()
        host = self.profile.host
        self.tunnel = subprocess.Popen(
            ["ssh", *hosts.SSH_OPTS, *host.ssh_opts, "-N", "-o", "ExitOnForwardFailure=yes",
             "-L", f"127.0.0.1:{local}:127.0.0.1:{self.info['view_port']}", "--", host.target],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.local_port = local
        self.live_view = f"http://127.0.0.1:{local}/vnc.html?autoconnect=1&resize=scale"

    # -- V2 C6: kept for a person across a hand-off ---------------------------------------------------------------
    def keep(self) -> dict:
        """What the record keeps of a desktop left running for a person (a hand-off): enough to find it again and
        to let go of its live view's tunnel later. The tunnel keeps running after this process ends."""
        tunnel = self.tunnel
        pid = tunnel.pid if tunnel is not None and tunnel.poll() is None else None
        from .liveness import process_start
        started = process_start(pid) if pid else None
        if not pid and self.adopted_tunnel:
            old_pid, old_start = self.adopted_tunnel
            if process_start(old_pid) == old_start:
                pid, started = old_pid, old_start
        info = {k: self.info.get(k) for k in ("container_id", "view_port", "width", "height")}
        return {"profile": self.profile.name, "info": info,
                "live_view": self.live_view, "local_port": getattr(self, "local_port", None), "tunnel_pid": pid,
                "tunnel_started": started}

    @classmethod
    def adopt(cls, profile: Profile, name: str, kept: dict, notify: Callable[[str], Any] = _say) -> "Desktop":
        """The desktop a hand-off kept, found again: its container must still be running on the VM; its live view's
        tunnel is the one left running when it is still there (the same process: pid and start time), else a new
        one on the same local port when it is free."""
        d = cls(profile, name, notify)
        d.info = dict(kept.get("info") or {})
        d.command("desktop-check")
        if not d.info.get("view_port"):
            raise hosts.BrowserHostError("the record does not say where the desktop's live view is")
        pid, started = kept.get("tunnel_pid"), kept.get("tunnel_started")
        from .liveness import process_start
        if pid and started and process_start(int(pid)) == started:
            d.adopted_tunnel = (int(pid), started)
            d.local_port, d.live_view = kept.get("local_port"), kept.get("live_view")
        else:
            d._open_tunnel()
        return d

    @classmethod
    def release_kept(cls, task_id: str, kept: dict, before_stop: Callable[[Desktop], None] | None = None) -> None:
        """Remove only this task's container and original tunnel, without opening a new tunnel."""
        from .browser.config import load_browser_config
        name = desktop_name(task_id)
        if kept.get("name") != name:
            raise ValueError("the kept desktop name does not match the task")
        cfg = load_browser_config()
        d = cls(cfg.profile(kept.get("profile") or cfg.search.profile), name)
        d.info = dict(kept.get("info") or {})
        if before_stop:
            before_stop(d)
        pid, started = kept.get("tunnel_pid"), kept.get("tunnel_started")
        if pid and started:
            d.adopted_tunnel = (int(pid), started)
        d.stop()

    def _end_adopted_tunnel(self) -> None:
        """Let go of a tunnel an earlier run of this task left for a person: only that same process (pid and start
        time checked again just before)."""
        adopted = getattr(self, "adopted_tunnel", None)
        self.adopted_tunnel = None
        if not adopted:
            return
        import os
        import signal
        from .liveness import pid_exists, process_start
        pid, started = adopted
        current = process_start(pid)
        if current is None and pid_exists(pid):
            raise OSError("the live view tunnel's start time could not be checked")
        if current == started:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    def screen(self) -> "DesktopScreen":
        return DesktopScreen(self)

    def files(self) -> list[dict]:
        return self.command("desktop-files")["files"]

    def fetch(self, file: str) -> bytes:
        got = self.command("desktop-fetch", file, timeout=180)
        return base64.b64decode(got["data_b64"], validate=True)

    def stop(self) -> None:
        try:
            self.command("desktop-stop", timeout=STOP_SECONDS)
        finally:
            self._end_adopted_tunnel()
            if self.tunnel is not None and self.tunnel.poll() is None:
                self.tunnel.terminate()
                try:
                    self.tunnel.wait(5)
                except subprocess.TimeoutExpired:
                    self.tunnel.kill()
            self.tunnel = None


class DesktopScreen:
    """The desktop as a `scout.vision.Screen`. It cannot see inside the page, so `at` and `focused` return None:
    the vision gates then decide from what is on screen (and refuse typing without a described target)."""
    name = "desktop"

    def __init__(self, desktop: Desktop):
        self.d = desktop

    def shot(self) -> bytes:
        return base64.b64decode(self.d.command("desktop-shot", timeout=45)["png_b64"])

    def click(self, x: int, y: int) -> None:
        self.d.command("desktop-act", "--click", f"{x},{y}")
        time.sleep(1.0)

    def type_text(self, text: str) -> None:
        self.d.command("desktop-act", "--type", text, timeout=150)

    def key(self, key: str) -> None:
        self.d.command("desktop-act", "--key", key)
        time.sleep(1.0)

    def scroll(self, dy: int) -> None:
        self.d.command("desktop-act", "--scroll", str(max(1, abs(dy) // 140) * (1 if dy > 0 else -1)))
        time.sleep(0.5)

    def at(self, x: int, y: int) -> dict | None:
        return None

    def focused(self) -> dict | None:
        return None

    def state(self) -> dict[str, Any]:
        return {"desktop": self.d.name}
