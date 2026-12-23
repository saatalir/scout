"""V2 C11 — a person's own Linux desktop (X11): `LocalX11Backend`, in this process, on this machine's session.

The person's files, accounts and other apps are there, so this backend adds three things to every gate C3 keeps
(it is never `disposable`: an unchecked or destructive terminal command asks the person):

- **Bound to one app** (scout/computer/binding.py): by pid and process start time, and by window. A frame shows
  only that app's windows (everything else black), the element table lists only its elements (AT-SPI apps of that
  pid, on what the frame shows), every event aimed outside them is refused, and while the app is gone, shows no
  window or is not in front every acting line is refused (fail closed). `open` is refused: it would start another
  app. Only the app's own windows are reported (`windows`): another app's name or title never reaches the model.
- **Elements only by default.** Scout acts through accessibility only (press an element's action, focus it,
  insert text into it). Real pointer and keyboard events (XTest) need `SCOUT_COMPUTER_DRIVE=yes`; without it a line
  that needs them is refused with that fix.
- **The person comes first** (scout/computer/person.py): an input monitor (`XInputSource`, XInput2 raw events,
  listen only) sees the person's keyboard and mouse; their input pauses Scout at once (what Scout holds is let go,
  the turn refused, the model told) until they have been idle for `person.IDLE_SECONDS`; Escape twice stops the run
  through C10's stop. Scout's own events come from the XTest device and are never taken for the person's.

Scout lets go only of what it pressed itself (`_held`, `_release_all`): never a key the person holds.

The X11 and AT-SPI code is desk-helper's (deploy/desktop/desk-helper, C4), imported as a module (`helper()`): the
helper must stay one self-contained file in the desktop image, and moving its classes into a package both import
would change the image's hash (every VM desktop rebuilt) for no change in behaviour. The OS libraries (python3-xlib,
python3-gi with Atspi 2.0) are imported only when this backend connects; when they are missing the error names the
Debian/Ubuntu packages (`LIBRARIES`).

Ported in design from Freefall's Linux client (https://github.com/walidboulanouar/freefall at 67d3757, MIT licence;
see LICENSES/freefall-MIT.txt): `clients/linux/src/windows.rs` (windows by `_NET_WM_PID`, bottom to top, owned only
when the pid's start time matches), `clients/core/src/privacy.rs` (private mode), `clients/linux/src/monitor.rs`
(XInput2 raw events, XTest devices are the agent's own).
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import select
import struct
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import binding as bnd
from . import events as ev
from . import person
from .backend import Backend, Element, Frame, Result
from .desktop_backend import _element, _wire_event, neutral_name

ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = ROOT / "deploy" / "desktop" / "desk-helper"
SETTING = "SCOUT_COMPUTER_DRIVE"
VIEW_RECHECK = 0.2              # seconds: during a long post the binding is checked again at least this often
WINDOW_DEPTH = 3                # how deep under a top-level window its client (WM_STATE, _NET_WM_PID) is looked for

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


# ------------------------------------------------------------------------------------------------ libraries
@dataclass(frozen=True)
class Library:
    name: str
    module: str
    debian: str                  # the Debian/Ubuntu packages
    pip: str                     # the same for a virtualenv without system packages
    meaning: str


LIBRARIES: tuple[Library, ...] = (
    Library("python3-xlib", "Xlib", "python3-xlib", "python-xlib",
            "the screen, the windows, XTest input and the XInput2 input monitor"),
    Library("python3-gi (Atspi 2.0)", "gi", "python3-gi gir1.2-atspi-2.0 at-spi2-core", "PyGObject",
            "the accessibility tree (the element table, pressing and typing into elements)"),
)


def missing_fix(lib: Library) -> str:
    return (f"install {lib.debian} (`sudo apt install {lib.debian}`); Scout's virtualenv sees them only when it was "
            f"made with --system-site-packages, otherwise `pip install {lib.pip}` in it")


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


def session_problem(environ: dict | None = None, platform: str | None = None) -> LocalError | None:
    """Why this machine's session cannot be a local desktop now, or None: Linux, an X11 session, a DISPLAY."""
    env = os.environ if environ is None else environ
    plat = platform or sys.platform
    if not plat.startswith("linux"):
        return LocalError(f"the local desktop is a Linux (X11) session; this machine is {plat}",
                          "use the VM's disposable desktop (no --desktop local); macOS comes with V2 C12")
    if env.get("WAYLAND_DISPLAY") or str(env.get("XDG_SESSION_TYPE", "")).lower() == "wayland":
        return LocalError("this is a Wayland session: Scout's local desktop needs X11 (Wayland, through the desktop "
                          "portals, is V2 C13, later)",
                          "log out and choose an X11 (Xorg) session at the login screen, or use the VM's desktop")
    if not env.get("DISPLAY"):
        return LocalError("no X11 display: DISPLAY is not set (Scout must run inside your desktop session)",
                          "run Scout from a terminal in your X11 desktop session")
    return None


# ------------------------------------------------------------------------------------------------ desk-helper
_HELPER: Any = None


def helper() -> Any:
    """deploy/desktop/desk-helper as a module (it has no .py ending: it is a command in the desktop image)."""
    global _HELPER
    if _HELPER is None:
        mod = sys.modules.get("desk_helper")
        if mod is None or Path(getattr(mod, "__file__", "")).resolve() != HELPER_PATH.resolve():
            loader = importlib.machinery.SourceFileLoader("desk_helper", str(HELPER_PATH))
            spec = importlib.util.spec_from_loader("desk_helper", loader)
            mod = importlib.util.module_from_spec(spec)
            sys.modules["desk_helper"] = mod
            loader.exec_module(mod)
        _HELPER = mod
    return _HELPER


# ------------------------------------------------------------------------------------------------ processes
def proc_stat(pid: int, proc: Path = Path("/proc")) -> list[str] | None:
    """/proc/<pid>/stat's fields from the state on (the command name, which may hold spaces and brackets, is cut at
    its last ")")."""
    try:
        raw = (proc / str(int(pid)) / "stat").read_text()
    except (OSError, ValueError):
        return None
    _, sep, rest = raw.rpartition(")")
    return rest.split() if sep else None


class ProcProbe:
    """A process's start time from /proc (clock ticks since boot, field 22): a reused pid has another one."""

    def __init__(self, proc: Path = Path("/proc")):
        self.proc = proc

    def start_time(self, pid: int) -> str | None:
        fields = proc_stat(pid, self.proc)
        return fields[19] if fields and len(fields) > 19 else None

    def parent(self, pid: int) -> int | None:
        fields = proc_stat(pid, self.proc)
        try:
            return int(fields[1]) if fields else None
        except (ValueError, IndexError):
            return None


def ancestors(probe: Any, pid: int | None = None) -> frozenset[int]:
    """This process and every process it descends from (the terminal Scout runs in is never bound)."""
    out, cur = set(), pid if pid is not None else os.getpid()
    while cur and cur > 1 and cur not in out and len(out) < 64:
        out.add(cur)
        parent = getattr(probe, "parent", None)
        cur = parent(cur) if callable(parent) else None
    return frozenset(out)


# ------------------------------------------------------------------------------------------------ X11 (OS layer)
class X11Local:
    """This session's X server: desk-helper's `X11Screen` (pixels, XTest input) and the windows by their owners.
    Fakes in tests stand in for it with the same methods."""

    def __init__(self, screen: Any):
        self.x = screen
        self._res: bool | None = None          # the X-Resource extension (a window's owner), once known

    @classmethod
    def open(cls, display: str | None = None) -> "X11Local":
        try:
            import Xlib  # noqa: F401
        except ImportError as e:
            raise LocalError(f"python3-xlib is missing ({e})", missing_fix(LIBRARIES[0])) from None
        mod = helper()
        try:
            return cls(mod.X11Screen(display))
        except mod.Refusal as e:
            raise LocalError(f"cannot use the X display {display or os.environ.get('DISPLAY')}: {e}",
                             "run Scout inside your X11 session; the X server needs the XTest extension") from None

    def __getattr__(self, name: str) -> Any:                # size, grab, motion, button, key, keysym, sync …
        return getattr(self.x, name)

    def pointer(self) -> tuple[int, int]:
        p = self.x.root.query_pointer()
        return int(p.root_x), int(p.root_y)

    def _prop(self, w: Any, name: str) -> Any:
        try:
            p = w.get_full_property(self.x.d.intern_atom(name), self.x.X.AnyPropertyType)
            return p.value if p is not None else None
        except Exception:  # noqa: BLE001: a window that went away meanwhile
            return None

    def _res_pid(self, w: Any) -> int | None:
        """The pid of the X client that made a window, from the X-Resource extension (a pop-up menu often has no
        _NET_WM_PID); None when the server cannot say."""
        if self._res is False:
            return None
        try:
            from Xlib.ext import res
            if self._res is None:
                self._res = bool(self.x.d.has_extension(res.extname))
                if not self._res:
                    return None
            got = self.x.d.res_query_client_ids([{"client": int(w.id), "mask": res.LocalClientPIDMask}])
            for i in got.ids:
                if i.spec.mask & res.LocalClientPIDMask and len(i.value):
                    return int(i.value[0]) or None
        except Exception:  # noqa: BLE001 - unknown: the window counts as another app's (blacked out)
            return None
        return None

    def _client(self, w: Any, depth: int = 0) -> Any:
        """The client window under a top-level one (the one with WM_STATE or _NET_WM_PID), or None."""
        if self._prop(w, "WM_STATE") is not None or self._prop(w, "_NET_WM_PID") is not None:
            return w
        if depth >= WINDOW_DEPTH:
            return None
        try:
            kids = w.query_tree().children
        except Exception:  # noqa: BLE001
            return None
        for k in kids:
            found = self._client(k, depth + 1)
            if found is not None:
                return found
        return None

    def snapshot(self) -> tuple[list[bnd.Window], int | None]:
        """Every top-level window bottom to top (the root's children: override-redirect menus and pop-ups too), with
        its owner's pid, and the id of the window in front (_NET_ACTIVE_WINDOW, else the input focus)."""
        X = self.x.X
        root = self.x.root
        out: list[bnd.Window] = []
        frames: dict[int, int] = {}
        for top in root.query_tree().children:
            try:
                attrs = top.get_attributes()
                geo = top.get_geometry()
            except Exception:  # noqa: BLE001: gone meanwhile
                continue
            viewable = attrs.map_state == X.IsViewable
            client = self._client(top) if viewable else None
            pid = None
            title, app, aliases = "", "", ()
            if client is not None:
                raw = self._prop(client, "_NET_WM_PID")
                pid = int(raw[0]) if raw is not None and len(raw) and int(raw[0]) > 0 else None
            if viewable and pid is None:                  # a pop-up or a client without _NET_WM_PID: its maker
                pid = self._res_pid(client if client is not None else top)
            if client is not None:
                try:
                    name = self._prop(client, "_NET_WM_NAME") or client.get_wm_name() or ""
                    title = name.decode("utf-8", "replace") if isinstance(name, bytes) else str(name)
                    cls_ = client.get_wm_class() or ("", "")
                    app, aliases = (cls_[-1] or cls_[0]), tuple(n for n in cls_[:-1] if n)
                except Exception:  # noqa: BLE001
                    pass
            wid = int(client.id if client is not None else top.id)
            frames[int(top.id)] = wid
            out.append(bnd.Window(wid, pid, (int(geo.x), int(geo.y), int(geo.width) + 2 * int(geo.border_width),
                                             int(geo.height) + 2 * int(geo.border_width)),
                                  viewable, app, title[:200], aliases))
        active = self._prop(root, "_NET_ACTIVE_WINDOW")
        front = int(active[0]) if active is not None and len(active) and int(active[0]) else None
        if front is None:
            try:
                focus = self.x.d.get_input_focus().focus
                w = focus
                while w is not None and not isinstance(w, int) and int(w.id) != int(root.id):
                    if int(w.id) in frames:
                        front = frames[int(w.id)]
                        break
                    w = w.query_tree().parent
            except Exception:  # noqa: BLE001
                front = None
        elif front not in {w.id for w in out}:
            front = frames.get(front, front)
        return out, front


class AtspiLocal:
    """desk-helper's `AtspiBus` on this session's accessibility bus, and the pid of each app."""

    def __init__(self, bus: Any):
        self.b = bus

    @classmethod
    def open(cls) -> "AtspiLocal":
        try:
            import gi  # noqa: F401
        except ImportError as e:
            raise LocalError(f"python3-gi is missing ({e})", missing_fix(LIBRARIES[1])) from None
        mod = helper()
        try:
            return cls(mod.AtspiBus())
        except mod.Refusal as e:
            raise LocalError(f"the accessibility bus cannot be used: {str(e).split(': ', 1)[-1]}",
                             f"{missing_fix(LIBRARIES[1])}; make sure your desktop runs at-spi2 (GNOME, KDE, Xfce "
                             "and MATE do; `gsettings set org.gnome.desktop.interface toolkit-accessibility true` on "
                             "GNOME)") from None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.b, name)

    def process_id(self, app: Any) -> int | None:
        try:
            return int(app.get_process_id())
        except Exception:  # noqa: BLE001
            return None


class BoundBus:
    """A bus that shows only the bound app: `apps()` gives the AT-SPI apps of that pid (an app whose pid cannot be
    read is not shown); everything else is the bus's own."""

    def __init__(self, bus: Any, pid: int):
        self.bus, self.pid = bus, pid

    def apps(self) -> list:
        out = []
        for a in self.bus.apps():
            try:
                pid = self.bus.process_id(a)
            except Exception:  # noqa: BLE001
                pid = None
            if pid == self.pid:
                out.append(a)
        return out

    def __getattr__(self, name: str) -> Any:
        return getattr(self.bus, name)


# ------------------------------------------------------------------------------------------------ the input monitor
XI_RAW_KEY_PRESS, XI_RAW_KEY_RELEASE, XI_RAW_BUTTON_PRESS, XI_RAW_BUTTON_RELEASE, XI_RAW_MOTION = 13, 14, 15, 16, 17
SCROLL_BUTTONS = (4, 5, 6, 7)


def from_raw(evtype: int, detail: int, sourceid: int, escape: frozenset[int], xtest: frozenset[int],
             at: float) -> person.InputEvent | None:
    """One XInput2 raw event as an InputEvent (Freefall monitor.rs `from_raw`): an XTest device's is Scout's own."""
    own = sourceid in xtest
    if evtype == XI_RAW_KEY_PRESS:
        return person.InputEvent("key_down", at, escape=detail in escape, own=own)
    if evtype == XI_RAW_KEY_RELEASE:
        return person.InputEvent("key_up", at, own=own)
    if evtype == XI_RAW_BUTTON_PRESS:
        return person.InputEvent("scroll" if detail in SCROLL_BUTTONS else "button_down", at, own=own)
    if evtype == XI_RAW_BUTTON_RELEASE:
        return None if detail in SCROLL_BUTTONS else person.InputEvent("button_up", at, own=own)
    if evtype == XI_RAW_MOTION:
        return person.InputEvent("move", at, own=own)
    return None


def is_xtest_device(name: str) -> bool:
    return "XTEST" in str(name)


class XInputSource:
    """XInput2 raw events on the root window, on a connection of its own, in its own thread; listen only."""
    name = "x11-xinput2"

    def __init__(self, display: str | None = None, clock: Callable[[], float] = time.monotonic):
        self.display_name = display
        self.clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.d: Any = None

    def start(self, push: Callable[[person.InputEvent], Any], died: Callable[[str], Any]) -> None:
        try:
            from Xlib import XK, display as xdisplay
            from Xlib.ext import xinput
        except ImportError as e:
            raise LocalError(f"python3-xlib is missing ({e})", missing_fix(LIBRARIES[0])) from None
        try:
            d = xdisplay.Display(self.display_name)
            if not d.query_extension("XInputExtension").present:
                raise LocalError("the X server has no XInput extension", "XInput2 is part of every Xorg server: "
                                 "update it")
            version = d.xinput_query_version()
            if (version.major_version, version.minor_version) < (2, 0):
                raise LocalError(f"the X server's XInput is {version.major_version}.{version.minor_version}; the "
                                 "monitor needs 2.0", "update the X server")
            devices = d.xinput_query_device(xinput.AllDevices).devices
            xtest = frozenset(int(dev.deviceid) for dev in devices if is_xtest_device(dev.name))
            esc_sym = XK.string_to_keysym("Escape")
            first = d.display.info.min_keycode
            mapping = d.get_keyboard_mapping(first, d.display.info.max_keycode - first + 1)
            escape = frozenset(first + i for i, row in enumerate(mapping) if esc_sym in tuple(row))
            mask = (xinput.RawKeyPressMask | xinput.RawKeyReleaseMask | xinput.RawButtonPressMask
                    | xinput.RawButtonReleaseMask | xinput.RawMotionMask)
            d.screen().root.xinput_select_events([(xinput.AllMasterDevices, mask)])
            d.flush()
        except LocalError:
            raise
        except Exception as e:  # noqa: BLE001
            raise LocalError(f"the input monitor could not listen to the X server ({type(e).__name__}: {e})",
                             "run Scout inside your X11 session") from None
        if not xtest:
            d.close()
            raise LocalError("the X server lists no XTest device, so Scout's own events could not be told from yours",
                             "the XTest extension is part of every Xorg server: update it")
        self.d = d
        opcode = d.query_extension("XInputExtension").major_opcode
        self._thread = threading.Thread(target=self.listen, args=(d, opcode, escape, xtest, push, died),
                                        name="scout-person-input", daemon=True)
        self._thread.start()

    def listen(self, d: Any, opcode: int, escape: frozenset[int], xtest: frozenset[int],
               push: Callable[[person.InputEvent], Any], died: Callable[[str], Any]) -> None:
        """Read raw events until stopped; an end of the connection (or any error) is `died` unless stopped."""
        why = "the X connection ended"
        try:
            fd = d.fileno()
            while not self._stop.is_set():
                ready, _, _ = select.select([fd], [], [], 0.2)
                if not ready and not d.pending_events():
                    continue
                while d.pending_events():
                    e = d.next_event()
                    if getattr(e, "extension", None) != opcode:
                        continue
                    data = e.data if isinstance(e.data, (bytes, bytearray)) else b""
                    if len(data) < 12:
                        continue
                    _dev, _t, detail, source = struct.unpack("=HIIH", bytes(data[:12]))
                    got = from_raw(int(e.evtype), detail, source, escape, xtest, self.clock())
                    if got is not None:
                        push(got)
        except Exception as e:  # noqa: BLE001
            why = f"{type(e).__name__}: {e}"
        if not self._stop.is_set():
            died(why)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(1.0)
        try:
            if self.d is not None:
                self.d.close()
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------------------------------------------ the backend
class _Cut(Exception):
    """A post or an action cut short: the reason (the person, the binding, an aim outside the app)."""


class LocalX11Backend(Backend):
    """A person's own X11 session, bound to one app. `ask(summary)` asks the person (the app in front);
    `on_stop(reason)` is C10's stop for Esc twice; `app` is the task's --app. The OS layer (`screen`, `bus`,
    `source`, `probe`) is made at `connect` unless given (tests give fakes)."""
    name = "local-x11"
    platform = "linux"
    disposable = False                    # a person's own desktop, never: C3's terminal rules ask the person

    def __init__(self, *, app: str | None = None, ask: Callable[[str], bool] | None = None,
                 on_stop: Callable[[str], Any] | None = None, drive: bool | None = None, screen: Any = None,
                 bus: Any = None, source: Any = None, probe: Any = None, own_pids: frozenset[int] | None = None,
                 environ: dict | None = None, platform: str | None = None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Any] = time.sleep, idle_seconds: float = person.IDLE_SECONDS):
        self.app = app
        self.ask = ask or (lambda summary: False)
        self.on_stop = on_stop
        self.drive = drive
        self.screen, self.bus, self.source = screen, bus, source
        self.probe = probe
        self.own_pids = own_pids
        self.environ, self.os_platform = environ, platform
        self.clock, self.sleep = clock, sleep
        self.idle_seconds = idle_seconds
        self.binding: bnd.Binding | None = None
        self.monitor: person.PersonMonitor | None = None
        self.helper: Any = None
        self.partial: str | None = None
        self.asked: list[str] = []
        self.last_view: bnd.View | None = None
        self._keys: list[str] = []            # what Scout itself holds (key table names), in the order pressed
        self._buttons: list[str] = []
        self._pointer: tuple[float, float] | None = None
        self._lock = threading.RLock()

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
        if self.screen is None:                  # a given (fake) screen means no real session is needed
            problem = session_problem(self.environ, self.os_platform)
            if problem is not None:
                raise problem
        if self.drive is None:
            try:
                self.drive = drive_enabled(self.environ)
            except ValueError as e:
                raise LocalError(str(e)) from None
        self.probe = self.probe or ProcProbe()
        if self.own_pids is None:
            self.own_pids = ancestors(self.probe)
        self.screen = self.screen or X11Local.open()
        self.bus = self.bus or AtspiLocal.open()
        windows, front = self.screen.snapshot()
        req = bnd.Request(self.app, windows, front, self.probe, frozenset(self.own_pids), self.ask)
        chosen = bnd.choose(req)
        self.asked = list(req.asked)
        if isinstance(chosen, str):
            raise LocalError(f"not bound to an app: {chosen}")
        self.binding = chosen
        self.monitor = person.PersonMonitor(idle_seconds=self.idle_seconds, clock=self.clock,
                                            on_pause=self._person_took_over, on_stop=self._person_stopped)
        source = self.source or XInputSource(clock=self.clock)
        try:
            source.start(self.monitor.feed, self.monitor.died)
        except LocalError as e:
            raise LocalError(f"the input monitor could not start ({e.cause}); Scout never acts on your own desktop "
                             "without it (your input must be able to pause and stop it)", e.fix) from None
        self.source = source
        self.helper = helper().Helper(screen=self.screen, bus=BoundBus(self.bus, chosen.process.pid),
                                      clock=self.clock, sleep=self.sleep)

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
                  f"{self.idle_seconds:g} s; Escape twice stops the run. open is refused here.")

    def close(self) -> None:
        if self.monitor is not None:
            self.monitor.close()
        if self.source is not None and callable(getattr(self.source, "stop", None)):
            try:
                self.source.stop()
            except Exception:  # noqa: BLE001
                pass
        if self.screen is not None:
            try:
                self._release_own()
            except Exception:  # noqa: BLE001
                pass

    # -- the person
    def _person_took_over(self) -> None:
        """At once, from the monitor's thread: let go of what Scout holds (a post in flight lets go itself)."""
        if self._lock.acquire(blocking=False):
            try:
                self._release_own()
            except Exception:  # noqa: BLE001
                pass
            finally:
                self._lock.release()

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
        windows, front = self.screen.snapshot()
        w, h = self.screen.size()
        v = bnd.view(self.binding, windows, front, self.probe, (0, 0, int(w), int(h)))
        self.last_view = v
        return v

    def _may_act(self) -> tuple[bnd.View | None, Result | None]:
        if self.binding is None or self.monitor is None:
            return None, Result.fail(f"{self.name}: not connected", "failed")
        why = self.monitor.pause_reason()
        if why:
            return None, Result.fail(why, "refused")
        v = self.view()
        if not v.acting:
            return v, Result.fail(f"{v.reason}; {v.fix}", "refused")
        return v, None

    def _interrupted(self) -> str | None:
        return self.monitor.pause_reason() if self.monitor is not None else "not connected"

    # -- the seam
    def _capture(self, timeout: float) -> Frame:
        mod = helper()
        with self._lock:
            before = self.view()
            data, w, h, fmt = self.screen.grab()
            after = self.view()
        keep = after.keep if before.same(after) else ()      # the windows moved during the grab: nothing shown
        rgb = bnd.mask_rgb(mod.to_rgb(data, w, h, fmt), w, h, keep)
        return Frame(mod.png(rgb, w, h), w, h)

    def _elements(self, timeout: float) -> list[Element] | Result:
        v = self.view()
        if v.state in (bnd.GONE, bnd.NO_WINDOW):
            self.partial = f"{v.reason}; {v.fix}"
            return []
        mod = helper()
        with self._lock:
            try:
                got = self.helper.op_elements({})
            except mod.Refusal as e:
                return Result.fail(f"{self.name}: {e}" + (f"; fix: {e.fix}" if e.fix else ""), e.code)
            table = []
            for d in got["elements"]:
                x, y, w, h = d["rect"]
                if bnd.contains(v.keep, x + w // 2, y + h // 2):
                    table.append(d)
                else:                                  # covered by another window: not shown, not listed
                    self.helper.listed.pop(d["id"], None)
        notes = [got.get("partial")] + ([f"{v.reason}: acting is refused until it is"] if not v.acting else [])
        self.partial = "; ".join(n for n in notes if n) or None
        return [_element(d) for d in table]

    def _post(self, events: list[ev.Event], timeout: float) -> Result | None:
        view, bad = self._may_act()
        if bad is not None:
            return bad
        if not self.drive:
            return Result.fail(DRIVE_OFF, "refused")
        return self._post_checked(events, view, timeout)

    def _post_checked(self, events: list[ev.Event], view: bnd.View, timeout: float) -> Result | None:
        mod = helper()
        deadline = self.clock() + timeout
        checked = self.clock()
        with self._lock:
            try:
                for e in events:
                    for wire in self._wired(e):
                        why = self._interrupted()
                        if why:
                            raise _Cut(why)
                        if self.clock() > deadline:
                            raise _Cut(f"the events took longer than {timeout:g} s; what Scout held was let go")
                        if self.clock() - checked >= VIEW_RECHECK:
                            view, checked = self.view(), self.clock()
                            if not view.acting:
                                raise _Cut(f"{view.reason}; {view.fix}")
                        self._aim(e, view)
                        self.helper._post_one(wire)
                        self._track(e)
                self.screen.sync()
            except _Cut as c:
                self._release_own()
                return Result.fail(str(c), "refused")
            except mod.Refusal as r:
                self._release_own()
                return Result.fail(f"{self.name}: {r}", r.code)
            except BaseException:
                self._release_own()
                raise
        return None

    def _wired(self, e: ev.Event) -> list[dict]:
        if isinstance(e, ev.Text):                      # one character at a time: a pause cuts typing at once
            return [{"t": "text", "s": ch} for ch in e.text]
        w = _wire_event(e, self.platform)
        if isinstance(w, Result):
            raise _Cut(w.error or "this event cannot be posted here")
        return [w]

    def _aim(self, e: ev.Event, view: bnd.View) -> None:
        """A pointer event lands on what the frame shows of the app; releases are always let through (letting go
        never fails on the aim)."""
        if isinstance(e, ev.MouseMove):
            if not view.allows(e.x, e.y):
                raise _Cut(f"the point {e.x:g},{e.y:g} is outside {view.app}'s windows (another app or the desktop "
                           "is there): refused")
            return
        if isinstance(e, (ev.MouseDown, ev.Scroll)):
            at = self._pointer if self._pointer is not None else self.screen.pointer()
            if not view.allows(*at):
                raise _Cut(f"the pointer is outside {view.app}'s windows: refused (move onto the app first)")

    def _track(self, e: ev.Event) -> None:
        if isinstance(e, ev.MouseMove):
            self._pointer = (e.x, e.y)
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
        if self.helper is None:
            return gone
        with self._lock:
            for b in list(self._buttons):
                try:
                    self.helper._post_one({"t": "up", "b": b})
                finally:
                    self._buttons.remove(b)
                gone.append(f"mouse_{b}")
            for k in reversed(list(self._keys)):
                w = _wire_event(ev.KeyUp(k), self.platform)
                try:
                    if isinstance(w, dict):
                        self.helper._post_one(w)
                finally:
                    self._keys.remove(k)
                gone.append(k)
            if gone:
                try:
                    self.screen.sync()
                except Exception:  # noqa: BLE001
                    pass
        return gone

    def _act(self, element: Element, action: str, text: str | None, timeout: float) -> Result:
        view, bad = self._may_act()
        if bad is not None:
            return bad
        x, y, w, h = element.rect
        cx, cy = x + w / 2, y + h / 2
        if not bnd.contains(view.keep, cx, cy):
            return Result.fail(f"element #{element.id} is not on what Scout may see of {view.app} (another window "
                               "covers it, or it is off its windows); look again", "refused")
        mod = helper()
        want = {"id": element.id, "role": element.role, "name": element.name, "rect": list(element.rect),
                "enabled": element.enabled, "password": element.password}
        with self._lock:
            try:
                listed = self.helper._find(want)
            except mod.Refusal as e:
                return Result.fail(str(e), e.code)
            entry, obj, bus = listed.entry, listed.obj, self.helper.bus
            if action == "type" and entry.get("password"):
                return Result.fail("typing into a password field is refused", "refused")
            if action != "focus" and not entry.get("enabled"):
                return Result.fail(f"element #{element.id} is disabled", "refused")
            why = self._interrupted()
            if why:
                return Result.fail(why, "refused")
            if action == "press":
                try:
                    index = mod.press_index(bus.action_names(obj))
                    if index is not None and bus.do_action(obj, index):
                        return Result("ax-press")
                except Exception:  # noqa: BLE001 - no accessible press: the pointer, only when driving
                    pass
                if not self.drive:
                    return Result.fail(f"element #{element.id} has no accessibility action to press, and {DRIVE_OFF}",
                                       "unsupported")
                return self._click(cx, cy, view, timeout) or Result("pointer-press")
            focused = False
            try:
                focused = bool(bus.grab_focus(obj))
            except Exception:  # noqa: BLE001
                focused = False
            if action == "focus":
                if focused:
                    return Result("ax-focus")
                if not self.drive:
                    return Result.fail(f"element #{element.id} cannot take the focus through accessibility, and "
                                       f"{DRIVE_OFF}", "unsupported")
                return self._click(cx, cy, view, timeout) or Result("pointer-focus")
            try:
                n = bus.info(obj)
                if "EditableText" in n.interfaces and bus.insert_text(obj, text):
                    return Result("ax-insert")
            except Exception:  # noqa: BLE001
                pass
            if not self.drive:
                return Result.fail(f"element #{element.id} takes no text through accessibility, and {DRIVE_OFF}",
                                   "unsupported")
            if not focused:
                r = self._click(cx, cy, view, timeout)
                if r is not None:
                    return r
            return self._post_checked([ev.Text(text or "")], view, timeout) or Result("keys-type")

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
            windows, front = self.screen.snapshot()
        except Exception as e:  # noqa: BLE001
            return Result.fail(f"{self.name}: windows failed: {type(e).__name__}: {e}")
        return Result([{"title": w.title, "app": w.app, "focused": v.front and w.id == front, "rect": list(w.rect)}
                       for w in v.windows])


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
    started or removed; `backend()` is the bound session; the vision tools never act here."""
    local = True
    live_view = None

    def __init__(self, name: str, *, app: str | None = None, ask: Callable[[str], bool] | None = None,
                 on_stop: Callable[[str], Any] | None = None, backend_factory: Callable[..., Any] | None = None):
        self.name, self.app = name, app
        self.ask, self.on_stop = ask, on_stop
        self.backend_factory = backend_factory or LocalX11Backend
        self._backend: Any = None

    def start(self, url: str | None = None) -> dict:
        out = {"desktop": "your own (local X11)"}
        if url:
            out["url_note"] = ("Scout opens nothing on the person's own desktop: it works in the app it is bound to "
                               f"(the URL {url[:200]} was not opened)")
        return out

    def backend(self, **kw: Any) -> Any:
        self._backend = self.backend_factory(app=self.app, ask=self.ask, on_stop=self.on_stop, **kw)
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


# ------------------------------------------------------------------------------------------------ startup checks
@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""


def preflight(environ: dict | None = None, platform: str | None = None, *,
              open_screen: Callable[[], Any] | None = None, open_bus: Callable[[], Any] | None = None,
              open_source: Callable[[], Any] | None = None) -> list[Check]:
    """`scout doctor`'s checks of the local desktop, in order (the first failure ends them): the session (Linux,
    X11, not Wayland), the X display, the accessibility bus, the input monitor, SCOUT_COMPUTER_DRIVE. Nothing is bound
    and no input is posted; the monitor listens for a moment and stops."""
    out: list[Check] = []
    problem = session_problem(environ, platform)
    if problem is not None:
        return [Check("x11-session", False, problem.cause, problem.fix)]
    env = os.environ if environ is None else environ
    out.append(Check("x11-session", True, f"an X11 session on DISPLAY={env.get('DISPLAY')}"))
    try:
        screen = (open_screen or X11Local.open)()
        w, h = screen.size()
        out.append(Check("x11-display", True, f"the X display answers ({w}x{h}, XTest present)"))
    except LocalError as e:
        return out + [Check("x11-display", False, e.cause, e.fix)]
    try:
        bus = (open_bus or AtspiLocal.open)()
        apps = len(bus.apps())
        out.append(Check("accessibility", True, f"the accessibility bus answers ({apps} app(s) on it)"))
    except LocalError as e:
        return out + [Check("accessibility", False, e.cause, e.fix)]
    try:
        src = (open_source or XInputSource)()
        src.start(lambda e: None, lambda why: None)
        src.stop()
        out.append(Check("input-monitor", True, "XInput2 raw events can be listened to; the XTest device is known "
                                                "(Scout's own events are told from yours)"))
    except LocalError as e:
        return out + [Check("input-monitor", False, e.cause, e.fix)]
    try:
        drive = drive_enabled(environ)
        out.append(Check("drive", True, "SCOUT_COMPUTER_DRIVE=yes: real pointer and keyboard events on" if drive else
                                        "elements only (SCOUT_COMPUTER_DRIVE is not yes)"))
    except ValueError as e:
        out.append(Check("drive", False, str(e).split(". Fix:")[0], "set SCOUT_COMPUTER_DRIVE to yes or no in .env"))
    return out
