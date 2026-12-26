"""V2 C11/C12 — a person's own desktop, whatever its platform: what Linux (C11, scout/computer/local_x11.py) and macOS
(C12, scout/computer/local_mac.py) share, and the one table that picks the backend by platform.

- **`LOCAL_PLATFORMS`**, one table: which backend and which startup checks `--desktop local` uses on this machine
  (Linux: X11, C11; macOS: C12). Windows or Wayland is one more entry (AGENTS.md §5, "Add a desktop platform").
- **`LocalBackend`**, the platform-neutral half of a person's own desktop (a `Backend`, never `disposable`): bound
  to one app (scout/computer/binding.py), the person first (scout/computer/person.py: their input pauses Scout and
  lets go of what Scout holds, Escape twice stops the run), elements only unless `SCOUT_COMPUTER_DRIVE=yes`, every
  pointer event inside the app's windows, `open` refused, Scout letting go only of what it pressed itself. A
  platform implements the OS hooks (`_snapshot`, `_screen_rect`, `_pieces`, `_send`, `_flush`, `_lookup`, `_press`,
  `_focus`, `_insert`, `_pointer`, `_to_points`, and where keys go: `_system_shortcut`, `_keyboard_problem`,
  `_focused_field`). Fail closed throughout (the review of 2026-12-25): the binding read again before every event,
  the live pointer before a click or scroll, the focused field before keys, a whole chord before its first key, the
  person after every blocking call (a release left pending while the lock is busy), a lost accessibility answer
  never done again another way.
- **`LocalDesktop`**, the person's own desktop as the agent opens it (nothing is started or removed), with the
  backend of this platform.

Ported in design from Freefall's private mode and input arbiter (`clients/core/src/privacy.rs`, `safety.rs`;
https://github.com/walidboulanouar/freefall at 67d3757, MIT licence; see LICENSES/freefall-MIT.txt).
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from .. import input_guard
from . import binding as bnd
from . import events as ev
from . import keys as keytable
from . import person
from .backend import Backend, Element, Result

SETTING = "SCOUT_COMPUTER_DRIVE"
POINTER_SLACK = 1.0             # points: the live pointer this far from where Scout put it counts as moved
UNKNOWN_FOCUS = "unknown"       # `_focused_field`: the OS could not say which field has the focus

DRIVE_OFF = ("real pointer and keyboard events are off on your own desktop: Scout acts through accessibility only "
             "(press #N, focus #N, type #N \"…\"). Fix: the person sets SCOUT_COMPUTER_DRIVE=yes in .env to let Scout "
             "drive the pointer and keyboard")
OPEN_REFUSED = ("open is refused on your own desktop: it would start another app, and Scout works only in the app it "
                "is bound to")


class LocalError(Exception):
    """The local desktop cannot be used: the cause and the fix."""

    def __init__(self, cause: str, fix: str = ""):
        super().__init__(cause + (f". Fix: {fix}" if fix else ""))
        self.cause, self.fix = cause, fix


@dataclass(frozen=True)
class Check:
    """One startup check of the local desktop (`scout doctor --desktop local`)."""
    name: str
    ok: bool
    detail: str
    fix: str = ""


def drive_enabled(environ: dict | None = None) -> bool:
    """SCOUT_COMPUTER_DRIVE=yes: real pointer and keyboard events on the person's own desktop; empty or no: elements
    only. Anything else is a ValueError with the fix (`.env` read first when `environ` is not given)."""
    if environ is None:
        from dotenv import load_dotenv
        from ..config import ROOT as root
        load_dotenv(root / ".env", override=False)
    raw = str((environ if environ is not None else os.environ).get(SETTING, "")).strip().lower()
    if raw in ("", "no"):
        return False
    if raw == "yes":
        return True
    raise ValueError(f"{SETTING} is {raw[:20]!r}. Fix: set it to yes or no in .env (empty: no)")


def ancestors(probe: Any, pid: int | None = None) -> frozenset[int]:
    """This process and every process it descends from (the terminal Scout runs in is never bound)."""
    out, cur = set(), pid if pid is not None else os.getpid()
    while cur and cur > 1 and cur not in out and len(out) < 64:
        out.add(cur)
        parent = getattr(probe, "parent", None)
        cur = parent(cur) if callable(parent) else None
    return frozenset(out)


TMUX_SECONDS = 5.0


def tmux_clients(environ: dict, run: Callable[..., Any] | None = None) -> list[int]:
    """The pids of the tmux clients attached to the server Scout runs under (the terminals showing it); [] when
    tmux cannot say."""
    socket = str(environ.get("TMUX") or "").split(",")[0]
    cmd = ["tmux", *(["-S", socket] if socket else []), "list-clients", "-F", "#{client_pid}"]
    try:
        out = (run or subprocess.run)(cmd, capture_output=True, text=True, timeout=TMUX_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    if getattr(out, "returncode", 1) != 0:
        return []
    return [int(x) for x in str(out.stdout or "").split() if x.isdigit() and int(x) > 1]


def host_pids(probe: Any, environ: dict | None = None, run: Callable[..., Any] | None = None) -> frozenset[int]:
    """Every process that shows Scout to the person, never bound (C11 #9): Scout's ancestors and, inside tmux, the
    ancestors of each attached client (a tmux server is a child of no terminal: the terminal that shows Scout is the
    client's). Fail closed: inside tmux with no client found, or inside GNU screen (which cannot say), LocalError."""
    env = os.environ if environ is None else environ
    own = set(ancestors(probe))
    if env.get("TMUX"):
        clients = tmux_clients(env, run)
        if not clients:
            raise LocalError("Scout runs inside tmux, and the terminal that shows it cannot be found (tmux lists no "
                             "attached client): Scout could bind to its own terminal",
                             "attach the tmux session in your terminal first, or run Scout outside tmux")
        for pid in clients:
            own |= ancestors(probe, pid)
    if env.get("STY"):
        raise LocalError("Scout runs inside GNU screen, which cannot say which terminal shows it: Scout could bind to "
                         "its own terminal", "run Scout outside screen (an attached tmux session is fine)")
    return frozenset(own)


# ------------------------------------------------------------------------------------------------ the platforms
@dataclass(frozen=True)
class LocalPlatform:
    """One platform `--desktop local` knows: `prefixes` of `sys.platform` it applies to; `backend` and `preflight`
    are "module:name", imported only when used (so another platform's libraries are never needed)."""
    name: str                       # a name in keys.PLATFORMS
    prefixes: tuple[str, ...]
    meaning: str
    backend: str
    preflight: str

    def load(self, what: str) -> Any:
        module, _, attr = getattr(self, what).partition(":")
        return getattr(importlib.import_module(module), attr)


LOCAL_PLATFORMS: tuple[LocalPlatform, ...] = (
    LocalPlatform("linux", ("linux",), "your Linux session (X11; Wayland is V2 C13), bound to one app (C11)",
                  "scout.computer.local_x11:LocalX11Backend", "scout.computer.local_x11:preflight"),
    LocalPlatform("macos", ("darwin",), "your Mac, bound to one app, with the three macOS permissions (C12)",
                  "scout.computer.local_mac:LocalMacBackend", "scout.computer.local_mac:preflight"),
)


def current_platform() -> str:
    """This machine's `sys.platform` (tests replace it to pick another platform's backend over fakes)."""
    return sys.platform


def platform_for(os_platform: str | None = None) -> LocalPlatform:
    """The entry of LOCAL_PLATFORMS for this machine (or `os_platform`); LocalError with the fix when none fits."""
    plat = os_platform or current_platform()
    for p in LOCAL_PLATFORMS:
        if any(plat.startswith(x) for x in p.prefixes):
            return p
    known = ", ".join(f"{p.name} ({'/'.join(p.prefixes)})" for p in LOCAL_PLATFORMS)
    raise LocalError(f"your own desktop is not supported on {plat} (known: {known})",
                     "use the VM's disposable desktop (run without --desktop local)")


def backend_class(os_platform: str | None = None) -> type:
    return platform_for(os_platform).load("backend")


def preflight(os_platform: str | None = None) -> list[Check]:
    """`scout doctor`'s checks of this machine's own desktop (the platform's own preflight)."""
    try:
        p = platform_for(os_platform)
    except LocalError as e:
        return [Check("platform", False, e.cause, e.fix)]
    return p.load("preflight")()


# ------------------------------------------------------------------------------------------------ the shared backend
class Cut(Exception):
    """A post or an action cut short: the reason (the person, the binding, an aim outside the app)."""


class Unsure(Exception):
    """An accessibility call that may or may not have taken effect (its reply was lost: a timeout, an error after it
    was sent). Never retried, by that way or another: the model reads the screen again."""


MAYBE = ("{what} gave no clear answer ({why}): it may or may not have happened. Nothing else was tried (a click or "
         "keys could do it twice); read the screen again before going on")


class Refused(Exception):
    """An OS layer's refusal of one event or action, with a seam code."""

    def __init__(self, error: str, code: str = "failed"):
        super().__init__(error)
        self.code = code


@dataclass(frozen=True)
class PointerBounds:
    """Compare the captured view by value when checking consecutive screen reads."""
    view: bnd.View

    def __call__(self, x: float, y: float) -> bool:
        return self.view.allows(x, y)


class LocalBackend(Backend):
    """A person's own desktop, bound to one app (the platform-neutral half). `ask(summary)` asks the person (the app
    in front); `on_stop(reason)` is C10's stop for Escape twice; `app` is the task's --app."""
    name = "local"
    disposable = False                    # a person's own desktop, never: C3's terminal rules ask the person
    os_errors: tuple[type[BaseException], ...] = (Refused,)    # what an OS layer raises for one refused event

    def __init__(self, *, app: str | None = None, ask: Callable[[str], bool] | None = None,
                 on_stop: Callable[[str], Any] | None = None, drive: bool | None = None, source: Any = None,
                 probe: Any = None, own_pids: frozenset[int] | None = None, environ: dict | None = None,
                 platform: str | None = None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Any] = time.sleep, idle_seconds: float = person.IDLE_SECONDS,
                 run: Callable[..., Any] | None = None):
        self.app = app
        self.run = run                        # subprocess.run for tmux (tests give a fake)
        self.ask = ask or (lambda summary: False)
        self.on_stop = on_stop
        self.drive = drive
        self.source = source
        self.probe = probe
        self.own_pids = own_pids
        self.environ, self.os_platform = environ, platform
        self.clock, self.sleep = clock, sleep
        self.idle_seconds = idle_seconds
        self.binding: bnd.Binding | None = None
        self.monitor: person.PersonMonitor | None = None
        self.partial: str | None = None
        self.asked: list[str] = []
        self.last_view: bnd.View | None = None
        self._keys: list[str] = []            # what Scout itself holds (key table names), in the order pressed
        self._buttons: list[str] = []
        self._pointer_at: tuple[float, float] | None = None     # where Scout last put the pointer
        self._aimed: tuple[float, float] | None = None          # the live point a button or scroll was checked at
        self._acting_at: tuple[float, float] | None = None      # the element an action is on (event units)
        self._lock = threading.RLock()
        self._release_pending = False         # the person took over while the lock was busy: let go on its exit

    # -- connecting
    def connect(self, timeout: float | None = None) -> Result:
        try:
            self._connect()
        except LocalError as e:
            self.close()
            return Result.fail(f"{self.name}: {e}", "unsupported")
        except Exception as e:  # noqa: BLE001
            self.close()
            return Result.fail(f"{self.name}: could not connect ({type(e).__name__}: {e})")
        b = self.binding
        return Result({"app": b.app, "pid": b.process.pid, "bound_by": b.how, "drive": self.drive})

    def _connect(self) -> None:
        raise NotImplementedError

    def _drive_setting(self) -> None:
        if self.drive is None:
            try:
                self.drive = drive_enabled(self.environ)
            except ValueError as e:
                raise LocalError(str(e)) from None

    def _bind(self, windows: list[bnd.Window], front: int | None) -> bnd.Binding:
        req = bnd.Request(self.app, windows, front, self.probe, frozenset(self.own_pids or ()), self.ask)
        chosen = bnd.choose(req)
        self.asked = list(req.asked)
        if isinstance(chosen, str):
            raise LocalError(f"not bound to an app: {chosen}")
        self.binding = chosen
        return chosen

    def _start_monitor(self, default_source: Callable[[], Any]) -> None:
        """The person's input monitor; without it Scout never acts on the person's own desktop."""
        self.monitor = person.PersonMonitor(idle_seconds=self.idle_seconds, clock=self.clock,
                                            on_pause=self._person_took_over, on_stop=self._person_stopped)
        source = self.source or default_source()
        try:
            source.start(self.monitor.feed, self.monitor.died)
        except LocalError as e:
            raise LocalError(f"the input monitor could not start ({e.cause}); Scout never acts on your own desktop "
                             "without it (your input must be able to pause and stop it)", e.fix) from None
        self.source = source

    def describe(self) -> str:
        """What the model is told about this desktop when it opens."""
        b = self.binding
        if b is None:
            return "not connected"
        return (f"This is the person's own desktop, bound to {b.describe()}: you see only its windows (the rest is "
                f"black) and act only while it is in front. "
                + ("Real pointer and keyboard events are on (SCOUT_COMPUTER_DRIVE=yes). " if self.drive else
                   "Elements only: act with press #N, focus #N and type #N \"…\" (real pointer and keyboard events "
                   "are off). ")
                + f"When the person uses their keyboard or mouse Scout pauses until they have been idle for "
                  f"{self.idle_seconds:g} s; Escape twice stops the run. open is refused here." + self._describe_more())

    def _describe_more(self) -> str:
        return ""

    def close(self) -> None:
        if self.monitor is not None:
            self.monitor.close()
        if self.source is not None and callable(getattr(self.source, "stop", None)):
            try:
                self.source.stop()
            except Exception:  # noqa: BLE001
                pass
        if self._can_send():
            try:
                self._release_own()
            except Exception:  # noqa: BLE001
                pass

    # -- the person
    def _person_took_over(self) -> None:
        """At once, from the monitor's thread: let go of what Scout holds. When an operation holds the lock (a post,
        a capture, an accessibility call), the release is left pending and served the moment that operation lets go
        of the lock (`_guard`); the operation itself checks the person again after every blocking call. Where Scout
        put the pointer is forgotten: the person may have moved it."""
        self._release_pending = True
        self._pointer_at = None
        self._serve_release()

    def _serve_release(self) -> None:
        """Let go of what Scout holds when a release is pending and the lock is free now (else its holder serves it
        when it lets go: whoever releases the lock last looks again)."""
        while self._release_pending:
            if not self._lock.acquire(blocking=False):
                return
            try:
                self._release_pending = False
                try:
                    self._release_own()
                except Exception:  # noqa: BLE001
                    pass
            finally:
                self._lock.release()

    @contextmanager
    def _guard(self) -> Iterator[None]:
        """The backend's lock for one operation; a release the person's input left pending is served on its exit."""
        self._lock.acquire()
        try:
            yield
        finally:
            self._lock.release()
            self._serve_release()

    def _person_stopped(self, reason: str) -> None:
        self._person_took_over()
        if self.on_stop is not None:
            self.on_stop(reason)

    def pause_reason(self) -> str | None:
        return self.monitor.pause_reason() if self.monitor is not None else "the desktop is not connected"

    def wait_for_person(self, seconds: float = person.WAIT_SECONDS, stop: threading.Event | None = None) -> bool:
        """Wait until the person has been idle long enough (at most `seconds`); True when Scout may go on."""
        if self.monitor is None:
            return False
        real = self.sleep is time.sleep

        def step(s: float) -> None:                 # a stop wakes a real wait at once
            if real and stop is not None:
                stop.wait(s)
            else:
                self.sleep(s)
        return self.monitor.wait_idle(seconds, stop, sleep=step)

    # -- the binding
    def view(self) -> bnd.View:
        if self.binding is None:
            return bnd.View(bnd.GONE, app=self.app or "the app")
        windows, front = self._snapshot()
        v = bnd.view(self.binding, windows, front, self.probe, self._screen_rect())
        v = self._more_view(v)
        self.last_view = v
        return v

    @property
    def pointer_allowed(self) -> Callable[[float, float], bool]:
        """Freeze the binding used for the last element table, in event coordinates."""
        return PointerBounds(self.last_view or bnd.View(bnd.GONE))

    def _more_view(self, v: bnd.View) -> bnd.View:
        """A platform may show more of the bound app (macOS: its menu bar's titles while it is in front)."""
        return v

    def _may_act(self) -> tuple[bnd.View | None, Result | None]:
        if self.binding is None or self.monitor is None:
            return None, Result.fail(f"{self.name}: not connected", "failed")
        why = self._interrupted()
        if why:
            return None, Result.fail(why, "refused")
        v = self.view()
        if not v.acting:
            return v, Result.fail(f"{v.reason}; {v.fix}", "refused")
        return v, None

    def _interrupted(self) -> str | None:
        return self.monitor.pause_reason() if self.monitor is not None else "not connected"

    def _check_now(self, at: tuple[float, float] | None = None) -> bnd.View:
        """Just before an accessibility action changes anything (a press, a focus, text set): Cut when the person
        took over or the run stopped, when the binding no longer allows acting (the app gone or not in front), or
        when the element (`at`, default the one being acted on) is no longer on what Scout may see of the app."""
        why = self._interrupted()
        if why:
            raise Cut(why)
        v = self.view()
        if not v.acting:
            raise Cut(f"{v.reason}; {v.fix}")
        at = at if at is not None else self._acting_at
        if at is not None and not bnd.contains(v.keep, *at):
            raise Cut(f"the element is no longer on what Scout may see of {v.app} (another window covers it, or it "
                      "moved); look again")
        # Accessibility lookups and the last binding read can each block.
        if why := input_guard.problem():
            raise Cut(why)
        return v

    # -- posting real events (SCOUT_COMPUTER_DRIVE=yes only)
    def _post(self, events: list[ev.Event], timeout: float) -> Result | None:
        view, bad = self._may_act()
        if bad is not None:
            return bad
        if not self.drive:
            return Result.fail(DRIVE_OFF, "refused")
        return self._post_checked(events, view, timeout)

    def _post_checked(self, events: list[ev.Event], view: bnd.View, timeout: float) -> Result | None:
        """Post the events one piece at a time. Before anything goes: the whole batch's chords (a desktop-wide
        shortcut is refused before its first key goes down). Before every piece: the person, the deadline and the
        binding read again (the app alive and in front, C12 #1), a pointer event aimed (`_aim`: the live pointer for
        a button or a scroll), and before keys the field with the focus (`_keyboard_check`). After every piece and
        after the final flush the person again: what was held is let go and the post refused."""
        deadline = self.clock() + timeout
        with self._guard():
            try:
                self._chords(events)
                for e in events:
                    for piece in self._pieces(e):
                        why = self._interrupted()
                        if why:
                            raise Cut(why)
                        if self.clock() > deadline:
                            raise Cut(f"the events took longer than {timeout:g} s; what Scout held was let go")
                        if not isinstance(e, (ev.KeyUp, ev.MouseUp)):     # letting go always goes through
                            view = self.view()
                            if not view.acting:
                                raise Cut(f"{view.reason}; {view.fix}")
                        self._aim(e, view)
                        if isinstance(e, (ev.KeyDown, ev.Text)):
                            # Even a printable character can advance focus to a different field.
                            self._keyboard_check(view, e)
                        # Do not prevent releases needed for cleanup.
                        if not isinstance(e, (ev.KeyUp, ev.MouseUp)):
                            if why := input_guard.problem():
                                raise Cut(why)
                        self._send(piece)
                        self._track(e)
                        why = self._interrupted()
                        if why:
                            raise Cut(why)
                self._flush()
                why = self._interrupted()
                if why:
                    raise Cut(why)
            except Cut as c:
                self._release_own()
                return Result.fail(str(c), "refused")
            except self.os_errors as r:
                self._release_own()
                return Result.fail(f"{self.name}: {r}", getattr(r, "code", "failed"))
            except BaseException:
                self._release_own()
                raise
        return None

    def _chords(self, events: list[ev.Event]) -> None:
        """Every chord the batch makes, with the keys Scout already holds, checked before the first key goes down:
        a shortcut the desktop or the OS takes (`_system_shortcut`) is refused, and so is typed text while a key that
        makes it a shortcut is held."""
        held = set(self._keys)
        for e in events:
            if isinstance(e, ev.KeyDown):
                held.add(e.key)
                what = self._system_shortcut(frozenset(held))
                if what:
                    raise Cut(f"{'+'.join(sorted(held))} {what}, outside the app Scout is bound to: refused")
            elif isinstance(e, ev.KeyUp):
                held.discard(e.key)
            elif isinstance(e, ev.Text) and e.text:
                chord = keytable.CHORD_MODIFIERS & held
                if chord:
                    raise Cut(f"typing while {'+'.join(sorted(chord))} is held would press shortcuts, not type: "
                              "refused (let go first, or press the shortcut on its own line)")

    def _keyboard_check(self, view: bnd.View, e: ev.Event) -> None:
        """Keys go only to a field Scout can verify: the platform says the keyboard goes to the bound app
        (`_keyboard_problem`: X11's input focus, the Mac's focused window), and the bound app's focused field, read
        now, is not a password field and is on what the frame shows (a field another window covers was not in the
        table, so the gate could not judge it). A text-entering key needs that field known."""
        why = self._keyboard_problem(view)
        if why:
            raise Cut(why)
        try:
            field = self._focused_field()
        except Exception:  # noqa: BLE001 - unreadable: unknown (fail closed below)
            field = UNKNOWN_FOCUS
        if isinstance(field, dict):
            if field.get("password"):
                raise Cut("the field with the focus is a password field: keys are refused there")
            x, y, w, h = self._to_points(field.get("rect") or (0, 0, 0, 0))
            if not bnd.contains(view.keep, x + w / 2, y + h / 2):
                raise Cut(f"the field with the focus is not on what Scout may see of {view.app} (another window "
                          "covers it, or it is off the screen): keys are refused until it is shown")
            return
        if isinstance(e, ev.Text) or (isinstance(e, ev.KeyDown) and keytable.enters_text({*self._keys, e.key})):
            raise Cut(f"which field of {view.app} has the focus cannot be read, so typing is refused (focus #N, or "
                      "type #N \"…\")")

    def _aim(self, e: ev.Event, view: bnd.View) -> None:
        """A pointer event lands on what the frame shows of the app: a move's target; a button or a scroll at the
        live pointer (read now, never where Scout last put it), which must still be where Scout put it. Releases
        are always let through (letting go never fails on the aim)."""
        if isinstance(e, ev.MouseMove):
            if not view.allows(e.x, e.y):
                raise Cut(f"the point {e.x:g},{e.y:g} is outside {view.app}'s windows (another app or the desktop "
                          "is there): refused")
            return
        if isinstance(e, (ev.MouseDown, ev.Scroll)):
            at = tuple(float(v) for v in self._pointer())
            if self._pointer_at is not None and max(abs(at[0] - self._pointer_at[0]),
                                                    abs(at[1] - self._pointer_at[1])) > POINTER_SLACK:
                raise Cut("the pointer moved since Scout put it there (the person, or the app): refused; move onto "
                          "the app again first")
            if not view.allows(*at):
                raise Cut(f"the pointer is outside {view.app}'s windows: refused (move onto the app first)")
            self._aimed = at

    def _track(self, e: ev.Event) -> None:
        if isinstance(e, ev.MouseMove):
            self._pointer_at = (e.x, e.y)
        elif isinstance(e, ev.MouseDown) and e.button not in self._buttons:
            self._buttons.append(e.button)
        elif isinstance(e, ev.MouseUp) and e.button in self._buttons:
            self._buttons.remove(e.button)
        elif isinstance(e, ev.KeyDown) and e.key not in self._keys:
            self._keys.append(e.key)
        elif isinstance(e, ev.KeyUp) and e.key in self._keys:
            self._keys.remove(e.key)

    def _release_own(self) -> list[str]:
        """Let go of what Scout itself holds (never what the person holds), buttons first."""
        gone: list[str] = []
        if not self._can_send():
            return gone
        with self._lock:
            for b in list(self._buttons):
                try:
                    for piece in self._pieces(ev.MouseUp(b)):
                        self._send(piece)
                finally:
                    self._buttons.remove(b)
                gone.append(f"mouse_{b}")
            for k in reversed(list(self._keys)):
                try:
                    for piece in self._pieces(ev.KeyUp(k)):
                        self._send(piece)
                except Cut:                    # no such key here: nothing was sent
                    pass
                finally:
                    self._keys.remove(k)
                gone.append(k)
            if gone:
                try:
                    self._flush()
                except Exception:  # noqa: BLE001
                    pass
        return gone

    # -- acting on an element
    def _act(self, element: Element, action: str, text: str | None, timeout: float) -> Result:
        view, bad = self._may_act()
        if bad is not None:
            return bad
        x, y, w, h = self._to_points(element.rect)
        cx, cy = x + w / 2, y + h / 2
        if not bnd.contains(view.keep, cx, cy):
            return Result.fail(f"element #{element.id} is not on what Scout may see of {view.app} (another window "
                               "covers it, or it is off its windows); look again", "refused")
        with self._guard():
            self._acting_at = (cx, cy)
            try:
                return self._act_on(element, action, text, timeout, view, cx, cy)
            except Cut as c:
                return Result.fail(str(c), "refused")
            except Refused as r:
                return Result.fail(str(r), r.code)
            finally:
                self._acting_at = None

    def _act_on(self, element: Element, action: str, text: str | None, timeout: float, view: bnd.View,
                cx: float, cy: float) -> Result:
        """One element action; every platform hook calls `_check_now` just before it changes anything, and the
        person is asked again after every hook (an accessibility call blocks)."""
        found = self._lookup(element)
        if isinstance(found, Result):
            return found
        handle, entry = found
        if action == "type" and entry.get("password"):
            return Result.fail("typing into a password field is refused", "refused")
        if action != "focus" and not entry.get("enabled"):
            return Result.fail(f"element #{element.id} is disabled", "refused")
        self._check_now()
        try:
            return self._act_by(element, action, text, timeout, view, cx, cy, handle, entry)
        except Unsure as u:                          # a reply lost: never done again by another way
            return Result.fail(MAYBE.format(what=f"{action} #{element.id} through accessibility", why=u), "failed")

    def _act_by(self, element: Element, action: str, text: str | None, timeout: float, view: bnd.View,
                cx: float, cy: float, handle: Any, entry: dict) -> Result:
        if action == "press":
            if self._safely(self._press, handle):
                return Result("ax-press")
            self._check_now()
            if not self.drive:
                return Result.fail(f"element #{element.id} has no accessibility action to press, and {DRIVE_OFF}",
                                   "unsupported")
            return self._click(cx, cy, view, timeout) or Result("pointer-press")
        focused = bool(self._safely(self._focus, handle))
        self._check_now()
        if action == "focus":
            if focused:
                return Result("ax-focus")
            if not self.drive:
                return Result.fail(f"element #{element.id} cannot take the focus through accessibility, and "
                                   f"{DRIVE_OFF}", "unsupported")
            return self._click(cx, cy, view, timeout) or Result("pointer-focus")
        # The focus moved: the element is read again before any text goes in (still the one judged, not a password
        # field now: a field may turn secure, or the app may swap it, once focused).
        again = self._lookup(element)
        if isinstance(again, Result):
            return again
        handle, entry = again
        if entry.get("password"):
            return Result.fail("typing into a password field is refused", "refused")
        how = self._safely(self._insert, handle, text or "", entry)
        if how:
            return Result(how if isinstance(how, str) else "ax-insert")
        self._check_now()
        if not self.drive:
            return Result.fail(f"element #{element.id} takes no text through accessibility, and {DRIVE_OFF}",
                               "unsupported")
        if not focused:
            r = self._click(cx, cy, view, timeout)
            if r is not None:
                return r
        field = self._focused_field()               # keys go to the focus: it must be this element, read now
        x, y, w, h = self._to_points(entry.get("rect") or element.rect)
        if not isinstance(field, dict) or field.get("password") or \
                not _same_place(self._to_points(field.get("rect") or (0, 0, 0, 0)), (x, y, w, h)):
            return Result.fail(f"the field with the focus is not element #{element.id} as judged (or it cannot be "
                               "read, or it is a password field): nothing was typed; look again", "changed")
        return self._post_checked([ev.Text(text or "")], view, timeout) or Result("keys-type")

    @staticmethod
    def _safely(fn: Callable[..., Any], *args: Any) -> Any:
        """A platform hook. False or None from it means "no accessible way" (then the pointer or keys, only when
        driving). A Cut (the person, the binding) or a Refused (a password field) stops the action; any other error
        is Unsure: the call may have taken effect with its answer lost, so nothing else is tried."""
        try:
            return fn(*args)
        except (Cut, Refused, Unsure):
            raise
        except Exception as e:  # noqa: BLE001
            raise Unsure(f"{type(e).__name__}: {str(e)[:120]}") from None

    def _click(self, x: float, y: float, view: bnd.View, timeout: float) -> Result | None:
        return self._post_checked([ev.MouseMove(x, y), ev.MouseDown("left"), ev.MouseUp("left")], view, timeout)

    def _open(self, target: str, what: str, timeout: float) -> Result:
        return Result.fail(OPEN_REFUSED, "refused")

    def _held(self, timeout: float) -> list[str]:
        return [*self._keys, *(f"mouse_{b}" for b in self._buttons)]

    def _release_all(self, timeout: float) -> list[str]:
        return self._release_own()

    # -- beyond the seam
    def windows(self, timeout: float = 10.0) -> Result:
        """The bound app's own windows only (never another app's name or title): title, app, focused, rectangle."""
        try:
            v = self.view()
            _, front = self._snapshot()
        except Exception as e:  # noqa: BLE001
            return Result.fail(f"{self.name}: windows failed: {type(e).__name__}: {e}")
        return Result([{"title": w.title, "app": w.app, "focused": v.front and w.id == front, "rect": list(w.rect)}
                       for w in v.windows])

    # -- the OS hooks a platform implements
    def _snapshot(self) -> tuple[list[bnd.Window], int | None]:
        """Every window bottom to top (in event units) and the id of the one in front."""
        raise NotImplementedError

    def _screen_rect(self) -> bnd.Rect:
        raise NotImplementedError

    def _can_send(self) -> bool:
        """Whether events can be sent at all (an OS layer is there to let go through)."""
        return False

    def _pieces(self, e: ev.Event) -> list[Any]:
        """What one planned event is sent as (typed text one character at a time: a pause cuts typing at once)."""
        return [e]

    def _send(self, piece: Any) -> None:
        raise NotImplementedError

    def _flush(self) -> None:
        pass

    def _pointer(self) -> tuple[float, float]:
        raise NotImplementedError

    def _system_shortcut(self, held: frozenset[str]) -> str | None:
        """What a chord of these keys (key table names) does when the desktop or the OS takes it (never the app),
        or None."""
        return None

    def _keyboard_problem(self, view: bnd.View) -> str | None:
        """Why the keyboard does not go to the bound app now (X11: the input focus is another client's; a Mac: the
        focused window is not on the main display), or None. The default refuses: a platform must say."""
        return "this desktop cannot say where the keyboard goes: keys are refused"

    def _focused_field(self) -> dict | str | None:
        """The bound app's focused element read now ({"rect": capture pixels, "password": bool}), None when none
        has the focus, UNKNOWN_FOCUS when it cannot be read."""
        return UNKNOWN_FOCUS

    def _to_points(self, rect: tuple) -> tuple[float, float, float, float]:
        """An element's rectangle (capture pixels) in event units (X11: the same; a Retina Mac: points)."""
        x, y, w, h = rect
        return float(x), float(y), float(w), float(h)

    def _lookup(self, element: Element) -> tuple[Any, dict] | Result:
        """The element the table showed, read again now (its handle and its entry), or the refusal."""
        raise NotImplementedError

    def _press(self, handle: Any) -> bool:
        return False

    def _focus(self, handle: Any) -> bool:
        return False

    def _insert(self, handle: Any, text: str, entry: dict) -> str | bool | None:
        """Text into the element through accessibility: how, or None (no accessible way). A password field raises
        Refused: it is never typed into, by any way."""
        return None


def _same_place(a: tuple, b: tuple, slack: float = 1.0) -> bool:
    return all(abs(float(p) - float(q)) <= slack for p, q in zip(a, b))


# ------------------------------------------------------------------------------------------------ the desktop
LOCAL_DESKTOP_OPEN = {"type": "function", "function": {
    "name": "desktop_open",
    "description": "Open the person's own desktop (this task's desktop is theirs, not a disposable one): Scout binds "
                   "to one app (the task's --app, or the window in front, which the person confirms), sees only its "
                   "windows and acts only there with computer_act; open is refused there and no URL is opened. Only "
                   "when the step needs that app. desktop_close when done.",
    "parameters": {"type": "object", "properties": {"url": {"type": "string", "description": "not used here"}},
                   "required": []}}}


class LocalDesktop:
    """The person's own desktop as the agent opens it (the counterpart of scout/desktop.py's `Desktop`): nothing is
    started or removed; `backend()` is the bound session, this platform's (`LOCAL_PLATFORMS`); the vision tools never
    act here."""
    local = True
    live_view = None

    def __init__(self, name: str, *, app: str | None = None, ask: Callable[[str], bool] | None = None,
                 on_stop: Callable[[str], Any] | None = None, backend_factory: Callable[..., Any] | None = None):
        self.name, self.app = name, app
        self.ask, self.on_stop = ask, on_stop
        self.backend_factory = backend_factory
        self._backend: Any = None

    def start(self, url: str | None = None) -> dict:
        out = {"desktop": f"your own ({self._platform_title()})"}
        if url:
            out["url_note"] = ("Scout opens nothing on the person's own desktop: it works in the app it is bound to "
                               f"(the URL {url[:200]} was not opened)")
        return out

    @staticmethod
    def _platform_title() -> str:
        try:
            return {"linux": "local X11", "macos": "your Mac"}.get(platform_for().name, platform_for().name)
        except LocalError:
            return current_platform()

    def backend(self, **kw: Any) -> Any:
        factory = self.backend_factory or backend_class()
        self._backend = factory(app=self.app, ask=self.ask, on_stop=self.on_stop, **kw)
        return self._backend

    def screen(self) -> Any:
        raise RuntimeError("the vision tools never act on the person's own desktop: computer_act does, bound to one app")

    def files(self) -> list[dict]:
        return []

    def fetch(self, file: str) -> bytes:
        raise FileNotFoundError(file)

    def stop(self) -> None:
        if self._backend is not None and callable(getattr(self._backend, "close", None)):
            self._backend.close()
