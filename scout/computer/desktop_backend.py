"""V2 C4 — the backend of the disposable desktop on the browser VM: `VMDesktopBackend`.

One long-lived ssh process per task runs `podman exec -i <container> desk-helper` on the VM (Scout's key, batch
mode, strict host-key checking: `hosts.SSH_OPTS`, the target after `--`). The helper (deploy/desktop/desk-helper,
inside the container's image) answers one JSON line per request; this class turns the `Backend` seam's calls
(scout/computer/backend.py) into those requests.

- **Timeouts per call.** Each request has one absolute deadline, the seam's timeout from its start: it covers
  taking the connection, a reconnect, writing the request (a write the helper does not read is bounded too; one cut
  short closes the connection, so half a request never reaches the next one) and waiting for the answer. An answer
  that comes later, or whose id matches no waiting request, is dropped.
- **A lost connection** (ssh ended, the helper died) is reconnected once. The new helper is asked to let go of
  everything first (`hello` with `release`), so afterwards every key and button is known to be up. A read (capture,
  elements, held, windows) or a release is then sent again; an action (post, act, open) is not: it fails with the
  cause, so a line is never run twice. Each connection has a `generation`; the driver pins the one its turn's
  screen was read on (`pin_generation`), and an action is refused on any other (what was held went up with the old
  helper: a chord would lose its modifier).
- **Failures name the cause and the fix** (`FAILURES`, one table read over ssh's and podman's error text: no
  podman, the image missing, the container gone, an image without the helper, a helper of another version, the
  accessibility bus missing).
- **Capture** sends the hash of the last frame; an unchanged screen answers without pixels and the last frame is
  returned again (the same bytes: C5's change test sees it at once).
- **Elements** that cannot be read (no accessibility bus) are an error with the cause and the fix; a desktop with no
  accessible elements is an empty table. A table the helper cut short says why in `partial`.
- A password field's text never crosses the wire: the helper never reads it, and `Element` drops a value anyway.

`disposable = True`: the container is Scout's own and is removed when the task ends (C3's gate reads this).
"""

from __future__ import annotations

import json
import os
import re
import select
import shlex
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable

from . import events as ev
from . import keys as keytable
from .backend import Backend, Element, Frame, Result

PROTOCOL = 1                     # deploy/desktop/desk-helper's PROTOCOL; a different one is refused
HELPER = "desk-helper"           # its name inside the image
CONNECT_SECONDS = 30.0           # ssh, podman exec and the first answer
CLOSE_SECONDS = 3.0
STDERR_LINES = 40                # kept for the cause of a failure (the helper never logs typed text)

# Keys the X server may report held that the key table names by another keysym (right-hand modifiers).
X11_ALIASES = {"Control_R": "ctrl", "Shift_R": "shift", "Alt_R": "alt", "Meta_L": "alt", "Meta_R": "alt",
               "Super_R": "cmd", "ISO_Level3_Shift": "alt"}
_FROM_X11 = {k.on.get("linux"): k.name for k in keytable.KEYS if k.on.get("linux")}


class WireLost(ConnectionError):
    """The ssh process or the helper ended."""


@dataclass(frozen=True)
class Failure:
    """One way the connection fails, read from ssh's, podman's or the helper's text: the first match decides."""
    name: str
    pattern: re.Pattern
    cause: str
    fix: str
    code: str = "failed"
    example: str = ""            # a text it must recognise (test_every_failure_recognises_its_example)


FAILURES: tuple[Failure, ...] = (
    Failure("no-podman", re.compile(r"podman: (command )?not found|podman: No such file", re.I),
            "podman is not installed on the browser VM",
            "rerun deploy/browser-vm/setup.sh on the VM (it installs podman), then open the desktop again",
            "unsupported", "sh: podman: command not found"),
    Failure("image-missing", re.compile(r"image not known|no such image|scout-desktop.*(not found|missing)", re.I),
            "the desktop image is missing on the VM",
            "open the desktop again: Scout builds the image first (scout/desktop.py)", "unsupported",
            "Error: scout-desktop: image not known"),
    Failure("container-gone", re.compile(r"no container with name or id|no such container|container .* is not "
                                         r"running|container state improper", re.I),
            "the desktop's container is gone (it was stopped or removed)",
            "open the desktop again (desktop_open)", "gone",
            "Error: no container with name or ID \"scout-desk-t1\" found: no such container"),
    Failure("no-helper", re.compile(r"desk-helper.*(not found|no such file|executable file)|executable file "
                                    r"`?desk-helper`? not found", re.I),
            "the desktop image is older than C4: it has no desk-helper",
            "close the desktop and open it again: Scout rebuilds an old image before it starts one", "unsupported",
            "Error: crun: executable file `desk-helper` not found in $PATH: No such file or directory"),
    Failure("python-missing", re.compile(r"python3.*(not found|no such file)", re.I),
            "the desktop image has no python3 for desk-helper",
            "close the desktop and open it again: Scout rebuilds an old image", "unsupported",
            "/usr/bin/env: 'python3': No such file or directory"),
    Failure("ssh", re.compile(r"Permission denied \(publickey\)|Host key verification failed|Could not resolve "
                              r"hostname|Connection refused|Connection timed out|No route to host", re.I),
            "ssh to the browser VM failed",
            "run `python -m scout doctor`: it names what moved and the fix", "failed",
            "scout@vm: Permission denied (publickey)."),
)


def explain(text: str) -> Failure | None:
    for f in FAILURES:
        if f.pattern.search(text or ""):
            return f
    return None


class Wire:
    """One ssh process running the helper: requests out on stdin, answers in on stdout by id."""

    def __init__(self, argv: list[str], *, tap: Callable[[str, str], Any] | None = None):
        self.argv = list(argv)
        self.tap = tap
        self.proc = subprocess.Popen(self.argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE)        # buffered: a frame is one long line
        self.cond = threading.Condition()
        self.answers: dict[int, dict] = {}
        self.waiting: set[int] = set()
        self.first: dict | None = None
        self.closed = False
        self.dropped = 0
        self.stderr: deque[str] = deque(maxlen=STDERR_LINES)
        self.next_id = 0
        self.lock = threading.Lock()             # one writer at a time
        self.fd = self.proc.stdin.fileno()       # written directly, never blocking: a write has a deadline too
        os.set_blocking(self.fd, False)
        threading.Thread(target=self._read, daemon=True, name="desk-wire-out").start()
        threading.Thread(target=self._read_err, daemon=True, name="desk-wire-err").start()

    def _read(self) -> None:
        try:
            for raw in iter(self.proc.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if self.tap is not None:
                    self.tap("in", line)
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                with self.cond:
                    if self.first is None:
                        self.first = msg
                    rid = msg.get("id")
                    if isinstance(rid, int) and rid in self.waiting:
                        self.answers[rid] = msg
                    else:
                        self.dropped += 1             # late, or for no request of ours
                    self.cond.notify_all()
        except (OSError, ValueError):
            pass
        finally:
            with self.cond:
                self.closed = True
                self.cond.notify_all()

    def _read_err(self) -> None:
        try:
            for raw in iter(self.proc.stderr.readline, b""):
                self.stderr.append(raw.decode("utf-8", "replace").rstrip()[:400])
        except (OSError, ValueError):
            pass

    def alive(self) -> bool:
        return not self.closed and self.proc.poll() is None

    def error_text(self) -> str:
        return "\n".join(self.stderr)

    def _write(self, data: bytes, deadline: float) -> None:
        """All of `data` before `deadline`, or TimeoutError (the caller closes the connection: part of a line may
        be in the pipe)."""
        view, done = memoryview(data), 0
        while done < len(data):
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("the desktop helper did not take the request in time")
            _, ready, _ = select.select([], [self.fd], [], min(left, 0.25))
            if not ready:
                continue
            try:
                done += os.write(self.fd, view[done:])
            except BlockingIOError:
                continue

    def kill(self) -> None:
        """End the connection at once (a request cut short in the middle)."""
        try:
            self.proc.kill()
        except OSError:
            pass
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def call(self, op: str, args: dict, timeout: float | None = None, *, deadline: float | None = None) -> dict:
        """Send one request; its answer, or TimeoutError, or WireLost. One absolute deadline (`deadline`, else
        `timeout` from now) covers waiting for the writer's turn, the write and the answer."""
        deadline = deadline if deadline is not None else time.monotonic() + float(timeout or 0)
        if not self.lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise TimeoutError(f"the desktop helper did not take {op} in time (another request was being sent)")
        try:
            self.next_id += 1
            rid = self.next_id
            line = json.dumps({"id": rid, "op": op, "args": args}, separators=(",", ":"))
            with self.cond:
                self.waiting.add(rid)
            try:
                if self.tap is not None:
                    self.tap("out", line)
                if self.closed:
                    raise OSError("closed")
                self._write(line.encode() + b"\n", deadline)
            except TimeoutError:
                with self.cond:
                    self.waiting.discard(rid)
                self.kill()                     # half a line must never reach the next request
                raise TimeoutError(f"the desktop helper did not take {op} in time; the connection was closed") \
                    from None
            except (OSError, ValueError):
                with self.cond:
                    self.waiting.discard(rid)
                raise WireLost("the connection to the desktop helper is closed") from None
        finally:
            self.lock.release()
        with self.cond:
            try:
                while rid not in self.answers:
                    if self.closed:
                        raise WireLost("the connection to the desktop helper ended")
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError(f"the desktop helper did not answer {op} in time")
                    self.cond.wait(min(left, 0.25))
                    if rid not in self.answers and self.proc.poll() is not None:
                        self.closed = True
                return self.answers.pop(rid)
            finally:
                self.waiting.discard(rid)

    def close(self) -> None:
        """End the connection: the helper sees the end of its input and lets go of everything."""
        for stream in (self.proc.stdin,):
            try:
                stream.close()
            except OSError:
                pass
        try:
            self.proc.wait(CLOSE_SECONDS)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            try:
                self.proc.wait(CLOSE_SECONDS)
            except subprocess.TimeoutExpired:
                pass
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except OSError:
                pass
        with self.cond:
            self.closed = True
            self.cond.notify_all()


def helper_command(host: Any, container: str) -> list[str]:
    """The ssh command that runs the helper in the container (rule 8: SSH_OPTS, the target after `--`)."""
    from ..browser import hosts
    return ["ssh", *hosts.SSH_OPTS, *host.ssh_opts, "-T", "--", host.target,
            shlex.join(["podman", "exec", "-i", container, HELPER])]


def _element(d: dict) -> Element:
    rect = d.get("rect") or (0, 0, 0, 0)
    password = bool(d.get("password"))
    return Element(id=int(d["id"]), role=str(d.get("role") or ""), name=str(d.get("name") or ""),
                   value=None if password or d.get("value") is None else str(d.get("value")),
                   enabled=bool(d.get("enabled", True)), rect=tuple(float(v) for v in rect[:4]),
                   password=password, focused=bool(d.get("focused")))


def _wire_event(e: ev.Event, platform: str) -> dict | Result:
    if isinstance(e, ev.MouseMove):
        return {"t": "move", "x": e.x, "y": e.y}
    if isinstance(e, (ev.MouseDown, ev.MouseUp)):
        return {"t": "down" if isinstance(e, ev.MouseDown) else "up", "b": e.button}
    if isinstance(e, (ev.KeyDown, ev.KeyUp)):
        name = keytable.platform_name(e.key, platform)
        if name is None:
            return Result.fail(f"there is no {e.key} key on the Linux desktop", "unsupported")
        return {"t": "key_down" if isinstance(e, ev.KeyDown) else "key_up", "k": name}
    if isinstance(e, ev.Text):
        return {"t": "text", "s": e.text}
    if isinstance(e, ev.Scroll):
        return {"t": "scroll", "dx": e.dx, "dy": e.dy}
    return Result.fail(f"the desktop helper does not post {type(e).__name__}", "refused")


def neutral_name(x11: str) -> str:
    """A key the X server reports held, by the key table's name (an unknown one keeps its X11 name, marked)."""
    if x11.startswith("mouse_"):
        return x11
    return _FROM_X11.get(x11) or X11_ALIASES.get(x11) or _FROM_X11.get(x11.lower()) or f"x11:{x11}"


class VMDesktopBackend(Backend):
    """The disposable desktop container on the browser VM, through desk-helper over one ssh connection."""
    name = "vm-desktop"
    platform = "linux"
    disposable = True

    def __init__(self, command: list[str], *, connect_timeout: float = CONNECT_SECONDS,
                 tap: Callable[[str, str], Any] | None = None):
        self.command = list(command)
        self.connect_timeout = connect_timeout
        self.tap = tap
        self.wire: Wire | None = None
        self.hello: dict = {}
        self.partial: str | None = None          # why the last element table is incomplete, if it is
        self.reconnects = 0
        self.generation = 0                      # one more for each connection made (the driver pins it)
        self._pinned: int | None = None
        self._frame: Frame | None = None
        self._hash: str | None = None
        self._lock = threading.RLock()

    @classmethod
    def for_desktop(cls, desktop: Any, **kw: Any) -> "VMDesktopBackend":
        """For a started `scout.desktop.Desktop` (its host and container)."""
        return cls(helper_command(desktop.profile.host, desktop.container), **kw)

    # -- the connection
    def _failure(self, wire: Wire | None, what: str) -> Result:
        text = wire.error_text() if wire is not None else ""
        f = explain(text)
        if f is not None:
            return Result.fail(f"{self.name}: {f.cause}; fix: {f.fix}", f.code)
        tail = text.strip().splitlines()[-1][:300] if text.strip() else "no message"
        return Result.fail(f"{self.name}: {what} ({tail}); fix: run `python -m scout doctor`, then open the desktop "
                           "again", "failed")

    def connect(self, timeout: float | None = None) -> Result:
        """Start the ssh connection and the helper; check its version; let go of anything held."""
        with self._lock:
            self._drop_wire()
            timeout = timeout or self.connect_timeout
            try:
                wire = Wire(self.command, tap=self.tap)
            except OSError as e:
                return Result.fail(f"{self.name}: cannot start ssh: {e}; fix: install OpenSSH's client", "failed")
            try:
                answer = wire.call("hello", {"release": True}, timeout)
            except TimeoutError:
                wire.close()
                return Result.fail(f"{self.name}: the desktop helper did not answer within {timeout:g} s; fix: "
                                   "check the VM with `python -m scout doctor`", "timeout")
            except WireLost:
                time.sleep(0.05)                    # let the error text arrive
                wire.close()
                return self._failure(wire, "the connection to the desktop helper ended at once")
            version = answer.get("version", (wire.first or {}).get("version"))
            if version != PROTOCOL:
                wire.close()
                return Result.fail(f"{self.name}: the desktop helper speaks version {version!r}, Scout speaks "
                                   f"{PROTOCOL}; fix: close the desktop and open it again (Scout rebuilds an image "
                                   "whose deploy/desktop/ differs)", "unsupported")
            if not answer.get("ok"):
                wire.close()
                return Result.fail(f"{self.name}: {answer.get('error')}; fix: {answer.get('fix') or 'open the '
                                   'desktop again'}", answer.get("code") or "failed")
            self.wire, self.hello = wire, answer.get("value") or {}
            self.generation += 1
            # The last frame stays: its hash is the screen's, whichever helper computed it (a capture sent again
            # after a reconnect asks with it and may get "unchanged").
            return Result(self.hello)

    def _drop_wire(self) -> None:
        if self.wire is not None:
            self.wire.close()
            self.wire = None

    def close(self) -> None:
        """End the connection (the helper lets go of everything as its input ends)."""
        with self._lock:
            self._drop_wire()

    @property
    def accessibility(self) -> bool:
        return bool(self.hello.get("accessibility"))

    def pin_generation(self, generation: int | None) -> None:
        """The driver's pin: actions (post, act, open) run only on this connection (None: on any)."""
        self._pinned = generation

    def _wire_for(self, deadline: float, lost: "Wire | None" = None) -> tuple["Wire | None", Result | None]:
        """The live connection, (re)connecting when there is none or `lost` is still the current one, within the
        call's deadline. Only this part holds the lock: a call in flight never keeps another thread (a release,
        C10's stop) from sending."""
        left = deadline - time.monotonic()
        if not self._lock.acquire(timeout=max(left, 0.0)):
            return None, Result.fail(f"{self.name}: the connection is busy reconnecting; try again", "timeout")
        try:
            if self.wire is not None and self.wire is not lost and self.wire.alive():
                return self.wire, None
            left = deadline - time.monotonic()
            if left <= 0:
                return None, Result.fail(f"{self.name}: no time was left to reconnect to the desktop helper",
                                         "timeout")
            had = self.wire is not None
            r = self.connect(left)
            if not r.ok:
                return None, r
            if had:
                self.reconnects += 1
            return self.wire, None
        finally:
            self._lock.release()

    def _renewed(self, op: str) -> Result | None:
        """An action on a connection other than the pinned one: refused before it is sent."""
        if op in REPEATABLE or self._pinned is None or self.generation == self._pinned:
            return None
        return Result.fail(f"{self.name}: the connection to the desktop was renewed since the screen was read: "
                           f"everything held was let go, so {op} was not run (read the screen again)", "failed")

    def request(self, op: str, args: dict, timeout: float) -> Result:
        """One request: its value, or a Result with the error, within one deadline (`timeout` from now: the
        connection, a reconnect, the write and the answer). A lost connection is reconnected once; only a
        repeatable request is sent again."""
        deadline = time.monotonic() + timeout
        wire, failed = self._wire_for(deadline)
        if failed is not None:
            return failed
        for attempt in (1, 2):
            renewed = self._renewed(op)
            if renewed is not None:
                return renewed
            try:
                answer = wire.call(op, args, deadline=deadline)
            except TimeoutError as e:
                return Result.fail(f"{self.name}: {e} (within {timeout:g} s)", "timeout")
            except WireLost:
                time.sleep(0.05)                     # let ssh's or podman's last words arrive
                cause = self._failure(wire, "the connection to the desktop helper was lost")
                if attempt == 2:
                    return cause
                wire, failed = self._wire_for(deadline, lost=wire)
                if failed is not None:
                    return Result.fail(f"{cause.error}; reconnecting failed: {failed.error}", failed.code)
                if op not in REPEATABLE:
                    return Result.fail(f"{self.name}: the connection was lost during {op}; it was reconnected "
                                       "and everything held was let go; the line was not run again (read the "
                                       "screen before trying it again)", "failed")
                continue
            if answer.get("ok"):
                return Result(answer.get("value"))
            fix = answer.get("fix")
            return Result.fail(f"{self.name}: {answer.get('error')}" + (f"; fix: {fix}" if fix else ""),
                               answer.get("code") or "failed")
        return Result.fail(f"{self.name}: {op} failed", "failed")               # not reached

    # -- the seam
    def _capture(self, timeout: float) -> Frame | Result:
        deadline = time.monotonic() + timeout
        frame, since = self._frame, self._hash
        r = self.request("capture", {"since": since} if frame is not None and since else {}, timeout)
        if not r.ok:
            return r
        v = r.value
        if v.get("unchanged"):
            if frame is not None and v.get("hash") == since:
                return frame
            # "Unchanged" against a frame this backend no longer has: ask once more for the pixels themselves.
            r = self.request("capture", {}, max(deadline - time.monotonic(), 0.001))
            if not r.ok:
                return r
            v = r.value
            if "png_b64" not in v:
                return Result.fail(f"{self.name}: the desktop helper sent no frame", "failed")
        import base64
        frame = Frame(base64.b64decode(v["png_b64"]), int(v["width"]), int(v["height"]))
        self._frame, self._hash = frame, v.get("hash")
        return frame

    def _elements(self, timeout: float) -> list[Element] | Result:
        r = self.request("elements", {}, timeout)
        if not r.ok:
            return r
        self.partial = r.value.get("partial")
        return [_element(d) for d in r.value.get("elements") or []]

    def _post(self, events: list[ev.Event], timeout: float) -> Result | None:
        wired = []
        for e in events:
            w = _wire_event(e, self.platform)
            if isinstance(w, Result):
                return w
            wired.append(w)
        r = self.request("post", {"events": wired, "seconds": timeout}, timeout + 1.0)
        return r if not r.ok else None

    def _act(self, element: Element, action: str, text: str | None, timeout: float) -> Result:
        want = {"id": element.id, "role": element.role, "name": element.name, "rect": list(element.rect),
                "enabled": element.enabled, "password": element.password}
        args: dict = {"element": want, "action": action, "seconds": timeout}
        if text is not None:
            args["text"] = text
        r = self.request("act", args, timeout + 1.0)
        return r if not r.ok else Result(r.value if isinstance(r.value, str) else None)

    def _open(self, target: str, what: str, timeout: float) -> Result | None:
        r = self.request("open", {"target": target, "what": what}, timeout)
        return r if not r.ok else None

    def _held(self, timeout: float) -> list[str] | Result:
        r = self.request("held", {}, timeout)
        return r if not r.ok else [neutral_name(str(n)) for n in r.value or []]

    def _release_all(self, timeout: float) -> list[str] | Result:
        r = self.request("release_all", {}, timeout)
        return r if not r.ok else [neutral_name(str(n)) for n in r.value or []]

    # -- beyond the seam
    def windows(self, timeout: float = 10.0) -> Result:
        """The top-level windows: title, app, focused, rectangle."""
        try:
            return self.request("windows", {}, timeout)
        except Exception as e:  # noqa: BLE001: never raises, like the seam
            return Result.fail(f"{self.name}: windows failed: {type(e).__name__}: {e}")


# Requests sent again after a reconnect (reads and letting go); the helper's OPERATIONS say the same per entry.
REPEATABLE = frozenset({"hello", "capture", "elements", "held", "release_all", "windows"})
