"""Shared test setup: tests never depend on the developer's own .env choices for approvals or Tor, and never reach
the user's own Scout folder, vault or OS keyring."""

import inspect
import threading
import re
import types
from pathlib import Path
from typing import Any

import keyring.backend
import keyring.core
import pytest

# -- V2 C12: the tests never touch the real Mac -----------------------------------------------------------------------
# The macOS frameworks (PyObjC) are blocked for the whole run: no test can post an input event, capture the screen,
# make an event tap or read or ask for a permission on the machine it runs on, even where the [mac] extra is installed.
# A test of the macOS backend gives it fakes (its OS layer, or monkeypatch.setitem(sys.modules, …) with a fake module).
import sys as _sys

MAC_FRAMEWORKS = ("Quartz", "ApplicationServices", "AppKit", "Cocoa", "ScreenCaptureKit", "CoreGraphics", "objc",
                  "Foundation")
for _name in MAC_FRAMEWORKS:
    _sys.modules[_name] = None                  # `import Quartz` raises ImportError


@pytest.fixture(autouse=True)
def _neutral_policy_env(monkeypatch):
    monkeypatch.setenv("SCOUT_APPROVALS", "ask")
    monkeypatch.setenv("SCOUT_AUTO_APPROVE_DOMAINS", "")
    monkeypatch.setenv("SCOUT_AUTO_APPROVE_PAYMENTS", "")    # retired (S4): when set, run/resume print a note
    monkeypatch.delenv("SCOUT_CHAOS_DOWN", raising=False)
    for var in ("SCOUT_SIGNUP_EXCLUDE", "SCOUT_SIGNUP_MAILBOX", "SCOUT_SIGNUP_ACCEPT_TERMS"):   # S5: the defaults
        monkeypatch.setenv(var, "")
    monkeypatch.setenv("SCOUT_SIGNUP_DOMAINS", "")          # retired (S5): when set, run/resume print a note
    monkeypatch.setenv("SCOUT_CONSENT_WAIT", "0")          # no waiting for late consent banners (tests that need it set it)
    monkeypatch.setenv("SCOUT_MAX_TOKENS", "")             # the default (max) unless a test sets it; set, so .env cannot
    # V2 N8: the engine's slots: room for every test's parallel model calls (tests/test_v2_n8.py sets its own); the
    # waits at their defaults
    monkeypatch.setenv("SCOUT_ENGINE_SLOTS", "8")
    monkeypatch.setenv("SCOUT_ENGINE_WAIT", "")
    monkeypatch.setenv("SCOUT_ENGINE_QUEUE", "")
    # V2 N13: no hypervisor, the shipped declarations, management at its default: set, so .env cannot fill them in
    for var in ("SCOUT_HYPERVISOR_HOST", "SCOUT_HYPERVISOR_USER", "SCOUT_HYPERVISOR_KEY", "SCOUT_VMS_FILE",
                "SCOUT_VM_MANAGE", "SCOUT_VM_DOMAIN", "SCOUT_LIBVIRT_URI", "SCOUT_LIBVIRT_POOL"):
        monkeypatch.setenv(var, "")


@pytest.fixture(autouse=True)
def _private_task_and_library_folders(tmp_path, monkeypatch):
    """Task records and library items of a test go into its own temporary folder (a test or a module fixture that
    sets its own still does: they run after this one). Without it, a test that set neither wrote into the checkout's
    tasks/ and library-inbox/, which two test runs at once in one checkout share."""
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "default-tasks"))
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "default-library"))
    before = {t for t in threading.enumerate() if t.name.startswith("scout-sub-")}
    yield
    # A sub-agent part the test gave up (Q7: a stalled part's thread runs on as a daemon) wakes up later and still
    # writes its trace into TaskRecord.dir, which reads SCOUT_TASKS_DIR at that moment: once this fixture has put the
    # setting back, into the checkout's tasks/. Its thread ends before the test's folders are undone.
    from timing import SLOW, TEST_BROWSER_TIMEOUT
    parts = [t for t in threading.enumerate() if t.name.startswith("scout-sub-") and t not in before]
    for t in parts:
        t.join(2 * SLOW)                    # one that is just ending
    late = [t for t in parts if t.is_alive()]
    for t in late:
        t.join(TEST_BROWSER_TIMEOUT)
    assert not late, f"the test left sub-agent threads running: wake and join them in the test ({[t.name for t in late]})"


# -- nothing is left in the checkout's own folders --------------------------------------------------------------------
# Every test writes its task records and library items into its own temporary folder (above). Outside a test (a
# module fixture, a thread that outlives its test, collection), the settings point at one folder of the run's own, never
# the checkout's tasks/ and library-inbox/ (which a real Scout and other test runs share); anything found there at the
# end of the run is named and fails it, so a test that escapes is caught, not silent.

_OUTSIDE: dict[str, Path] = {}


def pytest_configure(config):
    import os
    import tempfile
    root = Path(tempfile.mkdtemp(prefix="scout-tests-outside-"))
    for var, name in (("SCOUT_TASKS_DIR", "tasks"), ("SCOUT_LIBRARY_DIR", "library-inbox")):
        _OUTSIDE[var] = root / name
        os.environ[var] = str(root / name)


def _left_outside_a_test() -> list[str]:
    return [str(p) for folder in _OUTSIDE.values() if folder.is_dir() for p in sorted(folder.iterdir())]


@pytest.fixture(autouse=True)
def _no_known_ceilings():
    """scout/budgets.py caches each server's ceiling for the process: every test starts from nothing known."""
    from scout import budgets
    budgets.forget()
    yield
    budgets.forget()


VPN_OFFLINE = "offline tests: the vpn route's container is on no VM here (tests/conftest.py; tests/test_v2_n2.py fakes one)"


@pytest.fixture(autouse=True)
def _routes_answer(monkeypatch):
    """V2 N1: a run's start checks each listed route (Tor's opens an ssh tunnel); offline tests assume tor and direct
    answer and the vpn route (N2: its container on the VM, over ssh) does not: its open and its check give
    VPN_OFFLINE and never call ssh. Tests of the check itself call scout.routes.real_start_check; tests of the vpn
    route put its real entry back (`routes.real_vpn_route`)."""
    from dataclasses import replace
    from scout import routes
    real_vpn = routes.ROUTES["vpn"]

    def offline(stack):
        raise routes.VpnUnavailable(VPN_OFFLINE)
    monkeypatch.setattr(routes, "real_vpn_route", real_vpn, raising=False)
    monkeypatch.setitem(routes.ROUTES, "vpn", replace(real_vpn, open=offline, check=lambda: VPN_OFFLINE))
    monkeypatch.setattr(routes, "real_start_check", routes.start_check, raising=False)
    monkeypatch.setattr(routes, "start_check", lambda rec: routes.choose(
        rec, {n: (VPN_OFFLINE if n == routes.VPN else None) for n in rec.routes or ()}))


@pytest.fixture(autouse=True)
def _vpn_not_remembered():
    """V2 N2: scout/vpn.py remembers a passed ensure in this process: never from one test to the next."""
    from scout import vpn
    vpn.forget()
    yield
    vpn.forget()


@pytest.fixture(autouse=True)
def _model_abilities_assumed(monkeypatch, tmp_path):
    """V2 N10: a run (and the doctor) probes a new model's abilities with a few model calls; offline tests that run
    Scout on a real client over a fake transport count their requests, so the probe makes none here: every ability
    is its fallback, said as not probed (no gate and no cache is touched). The PICK_RULES' "measured" rule reads no
    real pin: evals/strata_pin.json is a file that does not exist. Tests of the probe call
    scout.models.real_probe, and of the pin pass a path or set strata_info.PIN."""
    from scout import models, strata_info

    def assumed(llm, model, *, role="planner", fingerprint=None, force=False, only=None):
        ab = models.Abilities(model)
        for a in models.ABILITIES:
            ab.values[a.name] = a.fallback
            ab.sources[a.name] = "fallback: not probed in tests"
        return ab
    monkeypatch.setattr(models, "real_probe", models.probe, raising=False)
    monkeypatch.setattr(models, "probe", assumed)
    monkeypatch.setattr(strata_info, "PIN", tmp_path / "no-pin" / "strata_pin.json")


@pytest.fixture(autouse=True)
def _model_server_answers(monkeypatch):
    """Q1: the CLI's startup check asks the model server; offline tests assume it answers. Tests of the check
    itself call scout.startup.model_server_problem directly, or put it back with monkeypatch."""
    import scout.cli
    monkeypatch.setattr(scout.cli, "startup_check", lambda: None)


class FakeKeyring(keyring.backend.KeyringBackend):
    """An in-memory OS keyring. `scout_test_backend` is what scout.vault checks under pytest: any other backend
    (the real one) is refused there."""
    priority = 1
    scout_test_backend = True

    def __init__(self):
        super().__init__()
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service, username):
        return self.store.get((service, username))

    def set_password(self, service, username, password):
        self.store[(service, username)] = password

    def delete_password(self, service, username):
        self.store.pop((service, username), None)


@pytest.fixture(autouse=True)
def _private_scout_home(tmp_path, monkeypatch):
    """V2 S2/S1: SCOUT_HOME is a temporary folder, the vault and site-profile files are its defaults (set empty, so
    .env cannot fill them in: python-dotenv never overrides a variable that is set), no vault key comes from the
    environment, and the OS keyring is an in-memory fake. Returns the fake keyring."""
    monkeypatch.setenv("SCOUT_HOME", str(tmp_path / "scout-home"))
    for var in ("SCOUT_VAULT_FILE", "SCOUT_VAULT_KEY", "SCOUT_SITE_PROFILES_FILE"):
        monkeypatch.setenv(var, "")
    fake = FakeKeyring()
    monkeypatch.setattr(keyring.core, "_keyring_backend", fake)
    return fake


@pytest.fixture(autouse=True)
def _own_site_profile_ports(monkeypatch):
    """V2 S1: a site profile takes the first free port from site_profiles.PORT_START, and a local browser already
    listening on a profile's port is attached to (hosts.start_local). With the fixed 9400, two test runs at once on
    one machine (or a test and a real Scout) gave their site profiles the same port, and one run's task attached to
    the other run's browser: its cookies and data went into the other run's folder. Each test starts from its own
    random free block instead (below the ephemeral ranges of macOS and Linux, so outgoing connections do not take it meanwhile)."""
    import random
    import socket
    from scout import site_profiles
    rng = random.SystemRandom()
    for _ in range(50):
        base = rng.randrange(20000, 32000, 20)
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", base))
            except OSError:
                continue
        monkeypatch.setattr(site_profiles, "PORT_START", base)
        return


@pytest.fixture(autouse=True)
def _no_secrets_from_other_tests():
    """S3: scout/redact.py keeps each task's secrets in a process-wide registry (by task folder). Every test starts
    and ends with it empty, so no test's scrubbing depends on what an earlier one registered."""
    from scout import redact
    with redact._REG_LOCK:
        redact._REGISTRY.clear()
    yield
    with redact._REG_LOCK:
        redact._REGISTRY.clear()


@pytest.fixture(autouse=True)
def _browser_limits_for_a_loaded_machine(monkeypatch):
    """The time limits Scout's own code gives the local browser (module constants; never what a test checks) are
    lengthened for the tests, which share the machine with other test runs, evals and browsers: a fill or a load
    may take up to TEST_BROWSER_TIMEOUT (tests/timing.py), a browser just started twice that (a cold Chromium start
    on a loaded machine took over 30 s); the settle and navigation limits are scaled by SCOUT_TEST_SLOW. They only
    matter when something is slow: a test that passes takes no longer."""
    from timing import SLOW, TEST_BROWSER_TIMEOUT
    from scout import signin
    from scout.browser import agent_tools, hosts
    at_least = {(signin, "LOAD_TIMEOUT_MS"): TEST_BROWSER_TIMEOUT * 1000,
                (signin, "FILL_TIMEOUT_MS"): TEST_BROWSER_TIMEOUT * 1000,
                (hosts, "LAUNCH_SECONDS"): 2 * TEST_BROWSER_TIMEOUT}
    for (mod, name), floor in at_least.items():
        value = getattr(mod, name)
        monkeypatch.setattr(mod, name, type(value)(max(value * SLOW, floor)))
    for mod, name in ((signin, "SETTLE_SECONDS"), (agent_tools, "NAV_TIMEOUT_MS")):
        value = getattr(mod, name)
        monkeypatch.setattr(mod, name, type(value)(value * SLOW))


# -- the `browser` marker -------------------------------------------------------------------------------------------
# `pytest -m "not browser"` is the quick offline pass; the full suite (the default) runs everything. A test is marked
# `browser` when it starts the local Chromium: when its own code, or a helper or fixture of the tests that it calls
# (followed through the test modules' functions, to any depth), creates a BrowserRunner, calls open_browser, starts
# Playwright, or gives a Scout a browser profile. A test the rule cannot see through (a helper imported under another
# name inside the test) carries @pytest.mark.browser itself; one that only builds a runner and never starts it carries
# @pytest.mark.no_browser, and a helper of such tests sets `starts_no_browser = True` on itself, so quick safety tests
# stay in the quick pass. A test that starts a browser without the marker is named
# at the end of the run (below), so the rule stays honest.

BROWSER_SIGNS = re.compile(r"\bBrowserRunner\(|\bopen_browser\(|_playwright\(|browser_profile=(?!None)")
_TESTS = Path(__file__).resolve().parent
_uses: dict[Any, bool] = {}


def _code_objects(code: types.CodeType):
    yield code
    for c in code.co_consts:
        if isinstance(c, types.CodeType):
            yield from _code_objects(c)


def _uses_browser(fn: Any, seen: set) -> bool:
    fn = inspect.unwrap(fn)
    if not isinstance(fn, types.FunctionType) or fn in seen or getattr(fn, "starts_no_browser", False):
        return False
    if fn in _uses:
        return _uses[fn]
    if Path(fn.__code__.co_filename).resolve().parent != _TESTS:
        return False                                 # Scout's own code and libraries: the signs are in the tests
    seen.add(fn)
    try:
        hit = bool(BROWSER_SIGNS.search(inspect.getsource(fn)))
    except (OSError, TypeError):
        hit = False
    if not hit:
        names = {n for c in _code_objects(fn.__code__) for n in c.co_names}
        hit = any(_uses_browser(fn.__globals__.get(n), seen) for n in sorted(names))
    _uses[fn] = hit
    return hit


def _item_uses_browser(item: pytest.Item) -> bool:
    if _uses_browser(getattr(item, "function", None), set()):
        return True
    info = getattr(item, "_fixtureinfo", None)
    for name in getattr(item, "fixturenames", ()):
        for fd in (info.name2fixturedefs.get(name, ()) if info is not None else ()):
            if _uses_browser(fd.func, set()):
                return True
    return False


def pytest_collection_modifyitems(config, items):
    for item in items:
        if (item.get_closest_marker("browser") is None and item.get_closest_marker("no_browser") is None
                and _item_uses_browser(item)):
            item.add_marker(pytest.mark.browser)


_unmarked_browser_tests: list[str] = []
_current: dict[str, pytest.Item] = {}


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    _current["item"] = item
    yield
    _current.pop("item", None)


def _note_browser_start() -> None:
    item = _current.get("item")
    if item is not None and item.get_closest_marker("browser") is None and item.nodeid not in _unmarked_browser_tests:
        _unmarked_browser_tests.append(item.nodeid)


def _watch_playwright_starts() -> None:
    """Every local Chromium in the tests is started through Playwright (scout.browser.session, or a test's own)."""
    import playwright.async_api._context_manager as async_cm
    import playwright.sync_api._context_manager as sync_cm
    for cls, names in ((async_cm.PlaywrightContextManager, ("__aenter__", "start")),
                       (sync_cm.PlaywrightContextManager, ("__enter__", "start"))):
        for name in names:
            original = getattr(cls, name)

            def watched(self, *a, _original=original, **kw):
                _note_browser_start()
                return _original(self, *a, **kw)
            setattr(cls, name, watched)


_watch_playwright_starts()


def pytest_terminal_summary(terminalreporter):
    if _unmarked_browser_tests:
        terminalreporter.write_sep("-", "tests that started the local browser without the `browser` marker")
        for nodeid in _unmarked_browser_tests:
            terminalreporter.write_line(f"{nodeid}  (add @pytest.mark.browser, or a sign to BROWSER_SIGNS in "
                                        "tests/conftest.py)")
    left = _left_outside_a_test()
    if left:
        terminalreporter.write_sep("-", "written outside any test (would have gone into the checkout's tasks/ or "
                                        "library-inbox/): the run fails")
        for path in left:
            terminalreporter.write_line(path)


# -- no browser outlives the test run -------------------------------------------------------------------------------
# A test that fails while its browser hangs (a close that times out on a stalled machine) leaves that local Chromium
# running in its own session. Every local browser the tests start is noted here, and any still running when the run
# ends is stopped (by its process group, and only when the process is still that browser: its data folder).

_started_browsers: list[tuple[int, str]] = []


def _note_local_browsers() -> None:
    from scout.browser import hosts
    original = hosts.start_local

    async def start_local(*a, **kw):
        ep = await original(*a, **kw)
        pid, folder = ep.info.get("pid"), ep.info.get("data_dir")
        if pid and folder:
            _started_browsers.append((int(pid), str(folder)))
        return ep
    hosts.start_local = start_local


_note_local_browsers()


def pytest_sessionfinish(session, exitstatus):
    import os
    import shutil
    if _left_outside_a_test() or _unmarked_browser_tests:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    elif _OUTSIDE:
        shutil.rmtree(next(iter(_OUTSIDE.values())).parent, ignore_errors=True)
    import signal
    import subprocess
    for pid, folder in _started_browsers:
        try:
            command = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True,
                                     timeout=10).stdout
            if folder in command and os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGTERM)
        except (OSError, subprocess.SubprocessError):
            pass
