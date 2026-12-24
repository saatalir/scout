"""Start a profile's browser on its host and expose its debugging endpoint locally.

Local host: launch the browser on this machine (or reuse one already listening
on the profile's port).

SSH host: ask the host's `scout-browser` helper to start the profile, then
forward a local port to the browser's loopback-only debugging port over SSH.
Scout always talks to http://127.0.0.1:<local port>, wherever the browser runs.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import socket
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable

import httpx

from .config import Profile

MAC_APPS = {
    "brave": "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "chrome": "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
}
LINUX_BINARIES = {
    "brave": ["brave-browser", "brave"],
    "chrome": ["google-chrome", "google-chrome-stable"],
    "chromium": ["chromium", "chromium-browser"],
}
LOCAL_PROFILES = Path(os.getenv("SCOUT_LOCAL_PROFILES", Path.home() / ".scout" / "profiles"))
# Every ssh call Scout makes (AGENTS.md rule 8): batch mode (no prompt of any kind) and strict host-key checking, so
# no ssh_config setting (StrictHostKeyChecking=no or accept-new) can make a run accept a new or changed host key. A
# new VM's key is added by the person, after comparing fingerprints (docs/SETUP.md §11.1), or (V2 N13) by Scout for a
# VM it manages: a key it generated before the VM's first boot, or one read through the guest agent when none is known
# (Scout's own known_hosts in SCOUT_HOME, passed by Host.ssh_opts). The target always comes after "--", so a host or
# user that begins with "-" can never be read as an option.
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]


class BrowserHostError(RuntimeError):
    pass


@dataclass
class Endpoint:
    """A running browser reachable from this machine."""
    http_url: str                       # http://127.0.0.1:<port>
    ws_url: str                         # the CDP websocket, rewritten to the local port
    version: str
    info: dict = field(default_factory=dict)
    _cleanup: list[Callable[[], Awaitable[None]]] = field(default_factory=list, repr=False)

    async def release(self) -> None:
        while self._cleanup:
            fn = self._cleanup.pop()
            try:
                await fn()
            except Exception as e:  # noqa: BLE001 - cleanup must not mask the real error
                print(f"[scout.browser] cleanup failed: {e}", file=sys.stderr)


LAUNCH_SECONDS = 30.0      # how long a local browser just started may take to answer on its debugging port


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def wait_for_cdp(port: int, timeout: float = 30.0, proc: asyncio.subprocess.Process | None = None,
                       what: str = "browser") -> dict:
    """Poll /json/version until the debugging endpoint answers."""
    deadline = asyncio.get_running_loop().time() + timeout
    async with httpx.AsyncClient(timeout=1.5) as client:
        while True:
            if proc is not None and proc.returncode is not None:
                err = (await proc.stderr.read()).decode(errors="replace")[-400:] if proc.stderr else ""
                raise BrowserHostError(f"{what} exited with code {proc.returncode}: {err.strip()}")
            try:
                r = await client.get(f"http://127.0.0.1:{port}/json/version")
                if r.status_code == 200:
                    return r.json()
            except httpx.HTTPError:
                pass
            if asyncio.get_running_loop().time() > deadline:
                raise BrowserHostError(f"{what} did not answer on 127.0.0.1:{port} within {timeout:.0f}s")
            await asyncio.sleep(0.25)


def _endpoint(local_port: int, version: dict, info: dict) -> Endpoint:
    # The websocket URL names the browser's own port; rewrite it to the local one
    # so it works through a tunnel too.
    ws = version["webSocketDebuggerUrl"]
    path = ws.split("/devtools/", 1)[1]
    return Endpoint(http_url=f"http://127.0.0.1:{local_port}",
                    ws_url=f"ws://127.0.0.1:{local_port}/devtools/{path}",
                    version=version.get("Browser", "?"), info=info)


async def _terminate(proc: asyncio.subprocess.Process, grace: float = 5.0) -> None:
    if proc.returncode is not None:
        return
    proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), grace)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()


# -- local -------------------------------------------------------------------

def local_binary(browser: str, chromium_path: str | None) -> str:
    if browser == "chromium" and chromium_path:
        return chromium_path
    if sys.platform == "darwin" and browser in MAC_APPS and Path(MAC_APPS[browser]).exists():
        return MAC_APPS[browser]
    for cand in LINUX_BINARIES.get(browser, []):
        if shutil.which(cand):
            return shutil.which(cand)  # type: ignore[return-value]
    raise BrowserHostError(f"No local binary for browser {browser!r}")


def browser_args(profile: Profile, port: int, data_dir: Path) -> list[str]:
    w, h = profile.window
    args = [f"--user-data-dir={data_dir}", f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check",
            "--disable-session-crashed-bubble", f"--window-size={w},{h}", f"--lang={profile.locale}"]
    if sys.platform == "darwin":
        # Without this, every launch asks the macOS Keychain for "Chromium Safe Storage" (a password
        # prompt). Local profiles are for development and tests; real sign-ins live on the VM.
        args.append("--use-mock-keychain")
    if profile.headless:
        args.append("--headless=new")
    if os.environ.get("SCOUT_IN_SANDBOX") == "1" and profile.host.kind == "local":
        # Set only by scripts/delegate.py, whose sandbox-exec already confines the browser: macOS cannot
        # nest Chromium's own sandbox inside it (the page process crashes).
        args.append("--no-sandbox")
    if profile.proxy:
        args.append(f"--proxy-server={profile.proxy}")
    if profile.extensions:
        args.append("--load-extension=" + ",".join(profile.extensions))
    return args + list(profile.flags)


SOCKET_PATH_LIMIT = 108       # sockaddr_un.sun_path on Linux
SOCKET_PATH_TAIL = 64         # "/.org.chromium.Chromium.XXXXXX/SingletonSocket" is 46 bytes; other builds differ a little


def browser_tmpdir_fits(data_dir: Path) -> bool:
    """Q4: may the browser's own temp files (TMPDIR) go inside this profile folder? A Chromium browser makes its
    singleton socket at <TMPDIR>/<its folder>/SingletonSocket and, except on macOS (whose builds allow long
    paths), aborts at start when that path does not fit a Unix socket address. A task folder is usually too deep
    for that on Linux: the browser's own temp files then stay in the system temp folder."""
    if sys.platform == "darwin":
        return True
    return len(os.fsencode(str(data_dir))) + SOCKET_PATH_TAIL < SOCKET_PATH_LIMIT


async def start_local(profile: Profile, chromium_path: str | None = None, temp_root: Path | None = None) -> Endpoint:
    """temp_root (Q4): where a temporary profile (stop_on_exit) keeps its data, its log and, where the path allows
    (browser_tmpdir_fits), the browser's own temp files: the task's scratch folder. Without it, the system temp
    folder (a browser started outside a task)."""
    # Reuse a browser already listening on the profile's port: that is how an
    # existing local session is attached to.
    if profile.port:
        try:
            ver = await wait_for_cdp(profile.port, timeout=0.5)
            return _endpoint(profile.port, ver, {"reused": True, "profile": profile.name})
        except BrowserHostError:
            pass

    port = profile.port or free_port()
    # A site profile (V2 S1) keeps its data in its own folder under SCOUT_HOME, also when its base stops the
    # browser at the end of a task: stop_on_exit then stops the browser and keeps the data.
    temp = profile.stop_on_exit and not profile.data_dir
    if temp and temp_root is not None:
        Path(temp_root).mkdir(parents=True, exist_ok=True)
    data_dir = (Path(tempfile.mkdtemp(prefix=f"scout-{profile.name}-", dir=temp_root)) if temp
                else Path(profile.data_dir) if profile.data_dir else LOCAL_PROFILES / profile.name)
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700 if profile.data_dir else 0o777)
    if profile.data_dir:                       # a site profile's cookies and sign-ins: private, whatever the umask
        for folder in (data_dir.parent, data_dir):
            os.chmod(folder, 0o700)
    env = dict(os.environ, TZ=profile.timezone)
    if temp and temp_root is not None and browser_tmpdir_fits(data_dir):
        env["TMPDIR"] = str(data_dir)          # the browser's own temp files go with its profile, removed on stop
    # Browser output goes to a file: an unread pipe fills up and stalls the browser.
    log_path = data_dir.parent / f"{data_dir.name}.log"
    log = open(log_path, "ab")
    try:
        proc = await asyncio.create_subprocess_exec(
            local_binary(profile.browser, chromium_path), *browser_args(profile, port, data_dir),
            stdin=asyncio.subprocess.DEVNULL, stdout=log, stderr=log, env=env, start_new_session=True)
    finally:
        log.close()
    try:
        ver = await wait_for_cdp(port, timeout=LAUNCH_SECONDS, proc=proc,
                                 what=f"{profile.browser} ({profile.name}); log {log_path}")
    except BaseException:
        await _terminate(proc)
        raise
    ep = _endpoint(port, ver, {"reused": False, "profile": profile.name, "pid": proc.pid,
                               "data_dir": str(data_dir)})
    if profile.stop_on_exit:
        async def stop() -> None:
            await _terminate(proc)
            if temp:
                shutil.rmtree(data_dir, ignore_errors=True)
                log_path.unlink(missing_ok=True)
        ep._cleanup.append(stop)
    return ep


# -- ssh ---------------------------------------------------------------------

# V2 N13: the helper runs as the Scout user, so Scout updates it in that user's own ~/.local/bin over its everyday ssh
# (no root). A host whose helper is the standard one calls that copy when it is there, else the one configured
# (setup.sh makes /usr/local/bin/scout-browser a link to it).
STANDARD_HELPERS = ("/usr/local/bin/scout-browser", "scout-browser")
PREFER_USER_HELPER = 'h="$HOME/.local/bin/scout-browser"; [ -x "$h" ] || h="$0"; exec "$h" "$@"'


def helper_remote(host, *args: str) -> str:
    """The remote command line that runs the host's helper with these arguments."""
    if host.helper in STANDARD_HELPERS:
        return shlex.join(["sh", "-c", PREFER_USER_HELPER, host.helper, *args])
    return shlex.join([host.helper, *args])


async def run_helper(profile: Profile, *args: str, timeout: float = 60.0) -> dict:
    """Run `scout-browser <args>` on the profile's host over SSH; return its JSON."""
    host = profile.host
    remote = helper_remote(host, *args)
    proc = await asyncio.create_subprocess_exec(
        "ssh", *SSH_OPTS, *host.ssh_opts, "--", host.target, remote,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise BrowserHostError(f"ssh {host.target} timed out after {timeout:.0f}s") from None
    lines = [l for l in out.decode(errors="replace").splitlines() if l.strip()]
    try:
        result = json.loads(lines[-1])
    except (IndexError, json.JSONDecodeError):
        raise BrowserHostError(
            f"ssh {host.target} {remote!r} failed (exit {proc.returncode}): "
            f"{err.decode(errors='replace').strip()[-400:] or 'no output'}") from None
    if not result.get("ok"):
        raise BrowserHostError(f"{host.name}: {result.get('error', result)}")
    return result


def helper_start_args(profile: Profile) -> list[str]:
    w, h = profile.window
    args = ["start", profile.name, "--port", str(profile.port), "--browser", profile.browser,
            "--window", f"{w},{h}", "--locale", profile.locale, "--timezone", profile.timezone]
    if profile.headless:
        args.append("--headless")
    if profile.proxy:
        args += ["--proxy", profile.proxy]
    for ext in profile.extensions:
        args += ["--extension", ext]
    for flag in profile.flags:
        args.append(f"--flag={flag}")
    return args


async def start_ssh(profile: Profile) -> Endpoint:
    if not profile.port:
        raise BrowserHostError(f"profile {profile.name}: a remote profile needs a fixed port")
    started = await run_helper(profile, *helper_start_args(profile))

    local_port = free_port()
    tunnel = await asyncio.create_subprocess_exec(
        "ssh", *SSH_OPTS, *profile.host.ssh_opts, "-N", "-o", "ExitOnForwardFailure=yes",
        "-L", f"127.0.0.1:{local_port}:127.0.0.1:{profile.port}", "--", profile.host.target,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        ver = await wait_for_cdp(local_port, timeout=20, proc=tunnel, what=f"ssh tunnel to {profile.host.name}")
    except BaseException:
        await _terminate(tunnel)
        raise
    ep = _endpoint(local_port, ver, {**started, "host": profile.host.name, "local_port": local_port})

    async def close_tunnel() -> None:
        await _terminate(tunnel)
    ep._cleanup.append(close_tunnel)
    if profile.stop_on_exit:
        async def stop_remote() -> None:
            await run_helper(profile, "stop", profile.name)
        ep._cleanup.insert(0, stop_remote)   # runs last, after the tunnel closes
    return ep


async def start_profile(profile: Profile, chromium_path: str | None = None,
                        temp_root: Path | None = None) -> Endpoint:
    if profile.host.kind == "local":
        return await start_local(profile, chromium_path, temp_root=temp_root)
    return await start_ssh(profile)


# -- files on a remote host (browser downloads) -------------------------------

async def ssh_run(profile: Profile, argv: list[str], *, timeout: float = 120.0,
                  max_bytes: int | None = None) -> bytes:
    """Run one command on the profile's SSH host (Scout's key, BatchMode); return its stdout.
    Used for browser downloads: the browser saves the file on the VM, Scout copies it back over SSH."""
    host = profile.host
    proc = await asyncio.create_subprocess_exec(
        "ssh", *SSH_OPTS, *host.ssh_opts, "--", host.target, shlex.join(argv),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise BrowserHostError(f"ssh {host.target} {argv[0]} timed out after {timeout:.0f}s") from None
    if proc.returncode != 0:
        raise BrowserHostError(f"ssh {host.target} {argv[0]} failed (exit {proc.returncode}): "
                               f"{err.decode(errors='replace').strip()[-300:]}")
    if max_bytes is not None and len(out) > max_bytes:
        raise BrowserHostError(f"the file is larger than {max_bytes // 1_000_000} MB")
    return out
