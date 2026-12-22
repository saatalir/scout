"""Shared test setup: tests never depend on the developer's own .env choices for approvals or Tor, and never reach
the user's own Scout folder, vault or OS keyring."""

import keyring.backend
import keyring.core
import pytest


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


@pytest.fixture(autouse=True)
def _no_known_ceilings():
    """scout/budgets.py caches each server's ceiling for the process: every test starts from nothing known."""
    from scout import budgets
    budgets.forget()
    yield
    budgets.forget()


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
