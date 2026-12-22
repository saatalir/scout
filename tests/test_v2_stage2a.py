"""Version 2, Stage 2, group A (docs/V2.md §4): S2 the vault, S1 site profiles. Offline: no network, no model
server, no VM; the OS keyring is the in-memory fake of tests/conftest.py and SCOUT_HOME a temporary folder."""

from __future__ import annotations

import base64
import os
import stat
import threading
from pathlib import Path

import pytest

import scout.cli
from scout import vault as v
from scout.config import ROOT, HomeError, scout_home
from scout.task import TaskRecord

PASSWORD = "Pa55-w0rd-ZQX"
SEED = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"          # base32 of "12345678901234567890" (RFC 6238 appendix B)
USER = "someone-unique@mail.test"
NOTES = "recovery-code-qqq"
SECRETS = (PASSWORD, SEED, USER, NOTES)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("SCOUT_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("SCOUT_WHERE", "vm")              # the default profiles are the VM pair, whatever .env says


@pytest.fixture
def keyring_store(_private_scout_home):
    return _private_scout_home.store


def entry(site="bank", domains=("example.com",), **kw):
    base = dict(domains=list(domains), username=USER, password=PASSWORD, otp_seed=SEED, notes=NOTES)
    return v.make_entry(site, **{**base, **kw})


def no_secret_in(text: str) -> None:
    for s in SECRETS:
        assert s not in text, f"a secret ({s[:3]}…) leaked"


# -- S2: SCOUT_HOME and the test guard ------------------------------------------------------------------------

def test_scout_home_is_private_and_outside_the_repository(tmp_path, monkeypatch):
    home = scout_home()
    assert home == (tmp_path / "scout-home").resolve()
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    monkeypatch.setenv("SCOUT_HOME", str(ROOT / "personal"))
    with pytest.raises(HomeError, match="inside the repository"):
        scout_home()
    assert not (ROOT / "personal").exists()


def test_a_test_cannot_reach_the_real_home_or_keyring(monkeypatch):
    monkeypatch.setenv("SCOUT_HOME", "")
    with pytest.raises(HomeError, match="tests must never reach"):
        scout_home()
    import keyring.backends.fail
    import keyring.core
    monkeypatch.setattr(keyring.core, "_keyring_backend", keyring.backends.fail.Keyring())
    with pytest.raises(HomeError, match="real OS keyring"):
        v.find_key()


# -- S2: round trip, the file and the key ---------------------------------------------------------------------

def test_round_trip(keyring_store):
    vault = v.Vault()
    assert vault.path == scout_home() / "vault"
    assert vault.add(entry()) is False
    got = v.Vault().get("bank")
    assert (got.domains, got.username, got.password, got.otp_seed, got.notes) == (
        ("example.com",), USER, PASSWORD, SEED, NOTES)
    assert stat.S_IMODE(vault.path.stat().st_mode) == 0o600
    data = vault.path.read_bytes()
    assert data.startswith(v.MAGIC + bytes([v.VERSION]))
    for s in (*SECRETS, "example.com", "bank"):
        assert s.encode() not in data                       # the whole entry is encrypted, names too
    key = base64.urlsafe_b64decode(keyring_store[(v.KEY_SERVICE, v.KEY_ACCOUNT)])
    assert len(key) == 32                                   # the first add made the key, in the keyring


def test_every_write_has_a_fresh_nonce():
    vault = v.Vault()
    vault.add(entry())
    first = vault.path.read_bytes()
    vault.add(entry(), replace=True)
    second = vault.path.read_bytes()
    head = len(v.MAGIC) + 1
    assert first[head:head + 12] != second[head:head + 12]


def test_a_wrong_key_fails_closed(keyring_store):
    vault = v.Vault()
    vault.add(entry())
    before = vault.path.read_bytes()
    keyring_store[(v.KEY_SERVICE, v.KEY_ACCOUNT)] = v.encode_key(os.urandom(32))
    for action in (vault.entries, lambda: vault.add(entry("other", ["other.test"])), lambda: vault.remove("bank"),
                   lambda: vault.entry_for_url("https://example.com/")):
        with pytest.raises(v.VaultError, match="key does not match") as e:
            action()
        no_secret_in(str(e.value))
    assert vault.path.read_bytes() == before                # nothing written


@pytest.mark.parametrize("where", ["magic", "version", "nonce", "ciphertext", "tag", "truncated"])
def test_a_tampered_file_fails_closed(where):
    vault = v.Vault()
    vault.add(entry())
    data = bytearray(vault.path.read_bytes())
    at = {"magic": 0, "version": len(v.MAGIC), "nonce": len(v.MAGIC) + 3, "ciphertext": len(v.MAGIC) + 20,
          "tag": len(data) - 1}.get(where)
    if where == "truncated":
        data = data[:len(v.MAGIC) + 1 + 12 + 10]
    else:
        data[at] ^= 0x01
    vault.path.write_bytes(bytes(data))
    with pytest.raises(v.VaultError, match="Nothing was read or written"):
        vault.entries()
    with pytest.raises(v.VaultError):
        vault.add(entry("other", ["other.test"]))
    assert vault.path.read_bytes() == bytes(data)


def test_a_missing_key_with_an_existing_file_fails_without_writing(keyring_store):
    vault = v.Vault()
    vault.add(entry())
    before = vault.path.read_bytes()
    keyring_store.clear()                                   # the key is gone: never make a new one
    with pytest.raises(v.VaultError, match="no key was found") as e:
        vault.add(entry("other", ["other.test"]))
    assert "SCOUT_VAULT_KEY" in str(e.value)
    assert vault.path.read_bytes() == before
    assert keyring_store == {}                              # and no new key was stored


def test_the_key_can_come_from_scout_vault_key(monkeypatch, keyring_store):
    key = os.urandom(32)
    monkeypatch.setenv("SCOUT_VAULT_KEY", v.encode_key(key))
    v.Vault().add(entry())
    assert keyring_store == {}                              # an existing key is used; nothing is stored
    assert v.Vault().get("bank").password == PASSWORD
    monkeypatch.setenv("SCOUT_VAULT_KEY", "not-a-key")
    with pytest.raises(v.VaultError, match="SCOUT_VAULT_KEY is not a vault key") as e:
        v.Vault().entries()
    assert "not-a-key" not in str(e.value)


def test_no_keyring_and_no_key_says_how_to_supply_one(monkeypatch):
    import keyring.core
    from keyring.errors import NoKeyringError

    class NoKeyring(type(keyring.core._keyring_backend)):
        def get_password(self, service, username):
            raise NoKeyringError("none")

        def set_password(self, service, username, password):
            raise NoKeyringError("none")
    monkeypatch.setattr(keyring.core, "_keyring_backend", NoKeyring())
    vault = v.Vault()
    with pytest.raises(v.VaultError, match="SCOUT_VAULT_KEY") as e:
        vault.add(entry())
    assert "NoKeyringError" in str(e.value) and "urlsafe_b64encode" in str(e.value)
    assert not vault.path.exists()


def test_two_writers_at_once_lose_no_entry():
    v.Vault().add(entry("seed-site", ["seed.test"]))        # the key exists before the writers start
    errors = []

    def writer(n):
        try:
            for i in range(8):
                v.Vault().add(entry(f"s{n}-{i}", [f"s{n}-{i}.test"]))
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(v.Vault().entries()) == 1 + 4 * 8


def test_an_older_vault_loads_and_keeps_fields_it_does_not_know():
    vault = v.Vault()
    vault.add(entry())
    key, _ = v.find_key()
    old = {"bank": {"domains": ["example.com"], "username": USER, "password": PASSWORD, "future_field": "kept"}}
    entries = {s: v.Entry.from_dict(s, e) for s, e in old.items()}
    vault.path.write_bytes(v._seal(key, entries))           # written before otp_seed and notes existed
    got = vault.get("bank")
    assert got.otp_seed is None and got.notes == "" and got.extra == {"future_field": "kept"}
    vault.add(entry("other", ["other.test"]))
    assert vault.get("bank").extra == {"future_field": "kept"}


# -- S2: entries, domains and codes ---------------------------------------------------------------------------

def test_an_entry_never_shows_a_secret():
    e = entry()
    for text in (repr(e), str(e), f"{e}", repr([e]), str({"e": e})):
        no_secret_in(text)
        assert "bank" in text and "example.com" in text


def test_entry_checks_name_no_secret():
    with pytest.raises(v.VaultError, match="domain"):
        entry(domains=())
    with pytest.raises(v.VaultError, match="not a domain"):
        entry(domains=["com"])
    with pytest.raises(v.VaultError, match="bad site name"):
        entry(site="../x")
    with pytest.raises(v.VaultError, match="not base32") as e:
        entry(otp_seed="this is not base32 !!1")
    assert "this is not" not in str(e.value)
    assert entry(domains=["https://accounts.Example.com/login", "example.com", "EXAMPLE.com."]).domains == (
        "accounts.example.com", "example.com")                  # as typed, normalised: never widened


@pytest.mark.parametrize("url", ["https://example.com.evil.net/login", "https://examp1e.com/", "https://evil-example.com",
                                 "https://example.co/", "https://evil.net/?next=example.com", "https://example.com@evil.net/",
                                 "https://xn--exmple-cua.com/", "not a url", ""])
def test_look_alike_domains_do_not_match(url):
    vault = v.Vault()
    vault.add(entry())
    assert vault.entry_for_url(url) is None


@pytest.mark.parametrize("url", ["https://example.com/", "https://accounts.example.com/login?x=1", "http://EXAMPLE.com./"])
def test_the_entry_domain_and_its_subdomains_match(url):
    v.Vault().add(entry())
    assert v.entry_for_url(url).site == "bank"


def test_a_domain_belongs_to_one_entry_and_the_most_specific_entry_wins():
    vault = v.Vault()
    vault.add(entry())
    with pytest.raises(v.VaultError, match="already belongs to the entry 'bank'"):
        vault.add(entry("bank2", ["Example.com"]))
    with pytest.raises(v.VaultError, match="--replace"):
        vault.add(entry())
    vault.add(entry("work", ["login.example.com"]))           # a subdomain may have its own entry
    assert vault.entry_for_url("https://login.example.com/").site == "work"
    assert vault.entry_for_url("https://a.login.example.com/").site == "work"
    assert vault.entry_for_url("https://www.example.com/").site == "bank"


# RFC 6238 appendix B: the seeds are ASCII digits, 20/32/64 bytes for SHA-1/256/512; codes have 8 digits.
RFC_SEEDS = {"sha1": b"12345678901234567890", "sha256": b"12345678901234567890123456789012",
             "sha512": b"1234567890123456789012345678901234567890123456789012345678901234"}
RFC_VECTORS = [(59, "94287082", "46119246", "90693936"), (1111111109, "07081804", "68084774", "25091201"),
               (1111111111, "14050471", "67062674", "99943326"), (1234567890, "89005924", "91819424", "93441116"),
               (2000000000, "69279037", "90698825", "38618901"), (20000000000, "65353130", "77737706", "47863826")]


@pytest.mark.parametrize("at,sha1,sha256,sha512", RFC_VECTORS)
def test_totp_matches_the_rfc_6238_vectors(at, sha1, sha256, sha512):
    for algo, want in (("sha1", sha1), ("sha256", sha256), ("sha512", sha512)):
        assert v.totp(RFC_SEEDS[algo], at, digits=8, algorithm=algo) == want


def test_otp_now_reads_the_seed_from_the_entry():
    e = entry(otp_seed=SEED.lower()[:8] + " " + SEED.lower()[8:])     # as a site shows it: spaces, any case
    assert v.otp_now(e, at=59) == "287082"                  # the RFC's SHA-1 code, 6 digits
    assert v.otp_now(e, at=1111111109) == "081804"
    with pytest.raises(v.VaultError, match="no one-time-code seed"):
        v.otp_now(entry(otp_seed=None))


# -- S2: the commands -----------------------------------------------------------------------------------------

@pytest.fixture
def typed(monkeypatch):
    """What the person types at getpass prompts, in order."""
    answers: list[str] = []
    prompts: list[str] = []

    def getpass(prompt=""):
        prompts.append(prompt)
        return answers.pop(0)
    import getpass as gp
    monkeypatch.setattr(gp, "getpass", getpass)
    return answers


def vault_cli(*args: str) -> int:
    return scout.cli.main(["vault", *args])


def test_vault_add_list_remove(typed, capsys):
    typed += [PASSWORD, PASSWORD, SEED]
    assert vault_cli("add", "bank", "--domain", "www.example.com", "--domain", "example.org", "--user", USER,
                     "--notes", NOTES, "--otp") == 0
    out = capsys.readouterr().out
    assert "added bank" in out and "www.example.com, example.org (and their subdomains)" in out
    assert "registrable" not in out
    assert v.Vault().get("bank").otp_seed == SEED
    assert vault_cli("list") == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "bank  www.example.com, example.org"
    assert vault_cli("remove", "bank") == 0
    assert v.Vault().entries() == {}
    assert vault_cli("remove", "bank") == 1


def test_vault_add_asks_before_replacing(typed, capsys):
    typed += [PASSWORD, PASSWORD]
    assert vault_cli("add", "bank", "--domain", "example.com", "--user", USER) == 0
    assert vault_cli("add", "bank", "--domain", "example.com", "--user", "other") == 1     # no terminal: not asked
    assert "--replace" in capsys.readouterr().err
    assert v.Vault().get("bank").username == USER
    typed += ["new-pass", "new-pass"]
    assert vault_cli("add", "bank", "--domain", "example.com", "--user", "other", "--replace") == 0
    assert v.Vault().get("bank").password == "new-pass"


def test_vault_add_refuses_differing_passwords(typed, capsys):
    typed += [PASSWORD, PASSWORD + "x"]
    assert vault_cli("add", "bank", "--domain", "example.com", "--user", USER) == 1
    assert "differ" in capsys.readouterr().err
    assert not v.Vault().path.exists()


def test_no_secret_is_accepted_as_an_argument():
    with pytest.raises(SystemExit):
        vault_cli("add", "bank", "--domain", "example.com", "--user", USER, "--password", PASSWORD)


def test_no_secret_in_any_output_record_or_event(typed, capsys, monkeypatch):
    """add, list, remove and a lookup inside a task: no secret in stdout, stderr, the record, events.jsonl or an
    exception message."""
    from scout.tools import web
    from test_phase1 import FakeLLM, call, mock_client
    from scout.agent import Scout
    typed += [PASSWORD, PASSWORD, SEED]
    assert vault_cli("add", "bank", "--domain", "example.com", "--user", USER, "--notes", NOTES, "--otp") == 0
    assert vault_cli("list") == 0
    errors = []

    def fetch_page(client, url):                  # stands in for S3: a tool that looks the page's entry up
        e = v.entry_for_url(url)
        code = v.otp_now(e)
        try:
            v.Vault().add(e)                       # an error that names the entry
        except v.VaultError as err:
            errors.append(str(err))
        return web.Page(url=url, title="Sign in", markdown=f"entry {e!r}; code ready: {len(code) == 6}",
                        truncated=False, content_type="text/html", chars=40)
    monkeypatch.setattr(web, "fetch_page", fetch_page)
    rec = TaskRecord.create("Sign in to the bank.", tor=False)
    Scout(rec, llm=FakeLLM([[call("fetch_page", url="https://login.example.com/")],
                            [call("finish", report="done")]]), client_factory=mock_client, verify=False).run()
    assert rec.steps[0].ok and "Entry(site='bank'" in rec.steps[0].summary
    assert vault_cli("remove", "bank") == 0
    assert vault_cli("remove", "bank") == 1
    out, err = capsys.readouterr()
    no_secret_in(out + err)
    no_secret_in((rec.dir / "task.json").read_text())
    no_secret_in((rec.dir / "events.jsonl").read_text())
    assert errors
    no_secret_in("\n".join(errors))


# -- S1: site profiles ----------------------------------------------------------------------------------------

import http.server  # noqa: E402
import json  # noqa: E402
from contextlib import contextmanager  # noqa: E402

import scout.agent  # noqa: E402
from scout import site_profiles as sp  # noqa: E402
from scout.browser.config import ConfigError, load_browser_config, parse_browser_config  # noqa: E402

RAW = {"hosts": {"vm": {"kind": "ssh", "address": "vm.invalid"}, "local": {"kind": "local"}},
       "profiles": {"research": {"host": "vm", "port": 9301},
                    "research-tor": {"host": "vm", "port": 9302, "proxy": "socks5://127.0.0.1:9050"},
                    "local-research": {"host": "local", "port": 9311},
                    "local-research-tor": {"host": "local", "port": 9312, "proxy": "socks5://127.0.0.1:9050"}},
       "search": {"profile": "research", "tor_profile": "research-tor", "tor": "ask",
                  "local_profile": "local-research", "local_tor_profile": "local-research-tor"}}


def cfg_with(**site) -> object:
    profiles = {n: sp.SiteProfile(name=n, sites=tuple(s), base=b, port=p) for n, (s, b, p) in site.items()}
    return sp.merge(parse_browser_config(RAW), profiles=profiles, source=Path("site-profiles.yaml"))


def test_a_site_profile_is_a_copy_of_its_base_with_its_own_port_and_data():
    cfg = cfg_with(bank=(["bank.test"], "research", 9400), lbank=(["l.test"], "local-research", 9401),
                   tbank=(["t.test"], "research-tor", 9401))
    bank, tbank, lbank = cfg.profile("bank"), cfg.profile("tbank"), cfg.profile("lbank")
    assert (bank.host.name, bank.port, bank.base, bank.sites, bank.data_dir) == ("vm", 9400, "research",
                                                                                  ("bank.test",), None)
    assert tbank.proxy == "socks5://127.0.0.1:9050" and tbank.flags == cfg.profile("research-tor").flags
    assert Path(lbank.data_dir) == scout_home(create=False) / "site-profiles" / "lbank"
    assert not sp.routes_through_tor(cfg, "bank") and sp.routes_through_tor(cfg, "tbank")
    assert sp.routes_through_tor(cfg, "research-tor") and sp.routes_through_tor(cfg, "local-research-tor")


@pytest.mark.parametrize("site,error", [
    ({"research": (["a.test"], "research", 9400)}, "already has a profile"),
    ({"x": (["a.test"], "nope", 9400)}, "unknown base"),
    ({"x": (["a.test"], "research", 9301)}, "port 9301 is also used by research"),
    ({"x": (["a.test"], "research", 9400), "y": (["a.test"], "research", 9401)}, "also belongs to x"),
])
def test_a_bad_site_profile_names_the_file(site, error):
    with pytest.raises(ConfigError, match=error) as e:
        cfg_with(**site)
    assert "site-profiles.yaml" in str(e.value)


def test_the_files_live_under_scout_home_never_in_the_repository(monkeypatch):
    made = sp.add("alpha", ["alpha.test"], base="local-test")
    assert sp.profiles_file() == scout_home() / "site-profiles.yaml"
    d = scout_home() / "site-profiles" / "alpha"
    assert d.is_dir() and stat.S_IMODE(d.stat().st_mode) == 0o700
    assert stat.S_IMODE(d.parent.stat().st_mode) == 0o700
    assert Path(load_browser_config().profile("alpha").data_dir) == d
    assert ROOT.resolve() not in d.resolve().parents
    assert made.port >= sp.PORT_START
    monkeypatch.setenv("SCOUT_SITE_PROFILES_FILE", str(ROOT / "site-profiles.yaml"))
    with pytest.raises(HomeError, match="inside the repository"):
        sp.profiles_file()


def test_profile_add_list_remove(capsys):
    assert scout.cli.main(["profile", "add", "bank", "--site", "Bank.test", "--site", "bank-login.test",
                           "--base", "research"]) == 0
    assert "for bank.test, bank-login.test: a copy of research" in capsys.readouterr().out
    assert scout.cli.main(["profile", "add", "bank2", "--site", "bank.test", "--base", "research"]) == 1
    assert "already belongs to the site profile bank" in capsys.readouterr().err
    assert scout.cli.main(["profile", "add", "tbank", "--site", "t.test", "--base", "research-tor"]) == 0
    assert "going through Tor" in capsys.readouterr().out
    assert scout.cli.main(["profile", "add", "Bad Name", "--site", "x.test"]) == 1
    assert scout.cli.main(["profile", "add", "again", "--site", "x.test", "--base", "bank"]) == 1
    assert "itself a site profile" in capsys.readouterr().err
    assert scout.cli.main(["profile", "list"]) == 0
    out = capsys.readouterr().out
    assert "bank  bank.test, bank-login.test  (base research, direct" in out and "tbank  t.test  (base research-tor, Tor" in out
    ports = {load_browser_config().profile(n).port for n in ("bank", "tbank", "research", "research-tor")}
    assert len(ports) == 4                                  # unique on the host
    assert scout.cli.main(["profile", "add", "lb", "--site", "lb.test", "--base", "local-test"]) == 0
    capsys.readouterr()
    assert scout.cli.main(["profile", "remove", "lb"]) == 0
    out = capsys.readouterr().out
    data = scout_home() / "site-profiles" / "lb"
    assert "not deleted" in out and str(data) in out and data.is_dir()     # the data stays
    assert "lb" not in load_browser_config().profiles
    assert scout.cli.main(["profile", "remove", "lb"]) == 1


def test_the_move_rule():
    cfg = cfg_with(bank=(["bank.test"], "research", 9400), tbank=(["t.test"], "research-tor", 9401),
                   lbank=(["l.test"], "local-research", 9401))
    assert sp.move_for(cfg, "https://www.bank.test/login", current="research", tor=False) == sp.Move("bank.test", "bank")
    assert sp.move_for(cfg, "https://bank.test/", current="bank", tor=False) is None          # already there
    assert sp.move_for(cfg, "https://other.test/", current="research", tor=False) is None
    assert sp.move_for(cfg, "https://bank.test.evil.net/", current="research", tor=False) is None   # look-alike
    stay = sp.move_for(cfg, "https://bank.test/", current="research-tor", tor=True)       # Tor on: never direct
    assert stay.to is None and stay.gate == "site-profile-tor" and "Tor choice is on" in stay.why
    assert sp.move_for(cfg, "https://t.test/", current="research-tor", tor=True).to == "tbank"
    assert sp.move_for(cfg, "https://t.test/", current="research", tor=False).to is None    # Tor off: never Tor
    other_host = sp.move_for(cfg, "https://l.test/", current="research", tor=False)
    assert other_host.to is None and other_host.gate is None and "runs on local" in other_host.why


def test_slot_problems():
    cfg = cfg_with(bank=(["bank.test"], "research", 9400), tbank=(["t.test"], "research-tor", 9401))
    assert sp.slot_problem(cfg, "bank", False) is None and sp.slot_problem(cfg, "tbank", True) is None
    assert "Tor choice is on" in sp.slot_problem(cfg, "bank", True)
    assert "Tor choice is off" in sp.slot_problem(cfg, "tbank", False)
    assert "no site profile 'research'" in sp.slot_problem(cfg, "research", False)   # only site profiles


# -- S1: --slot, fixed per task --------------------------------------------------------------------------------

from test_v2_stage1 import StubScout  # noqa: E402


@pytest.fixture
def stub(monkeypatch):
    StubScout.made = []
    monkeypatch.setattr(scout.agent, "Scout", StubScout)
    sp.add("alpha", ["alpha.test"], base="local-test")
    sp.add("beta", ["beta.test"], base="local-test")
    return StubScout


def test_run_stores_the_slot_and_resume_keeps_it(stub, capsys):
    assert scout.cli.main(["run", "--no-tor", "--slot", "alpha", "q"]) == 0
    rec = TaskRecord.load(TaskRecord.list_ids()[-1])
    assert rec.slot == "alpha"
    rec.status = "paused"
    rec.save()
    assert scout.cli.main(["resume", rec.id, "--slot", "alpha"]) == 0
    assert "--slot alpha ignored" in capsys.readouterr().out
    before = (rec.dir / "task.json").read_bytes()
    assert scout.cli.main(["resume", rec.id, "--slot", "beta"]) == 2
    err = capsys.readouterr().err
    assert "--slot beta conflicts" in err and "the site profile alpha" in err
    assert (rec.dir / "task.json").read_bytes() == before and len(stub.made) == 2


def test_a_slot_that_contradicts_the_tor_choice_is_refused_at_start(stub, capsys):
    assert scout.cli.main(["run", "--tor", "--slot", "alpha", "q"]) == 2
    assert "Tor choice is on" in capsys.readouterr().err
    assert scout.cli.main(["run", "--no-tor", "--slot", "nosuch", "q"]) == 2
    assert "no site profile 'nosuch'" in capsys.readouterr().err
    assert TaskRecord.list_ids() == [] and stub.made == []


def test_an_older_record_takes_the_slot_and_a_removed_slot_is_refused(stub, capsys):
    rec = TaskRecord.create("q", tor=False)
    rec.status = "paused"
    rec.save()
    raw = json.loads((rec.dir / "task.json").read_text())
    raw.pop("slot")
    (rec.dir / "task.json").write_text(json.dumps(raw))      # written before the field existed
    assert TaskRecord.load(rec.id).slot is None
    assert scout.cli.main(["resume", rec.id, "--slot", "beta"]) == 0
    assert TaskRecord.load(rec.id).slot == "beta"
    sp.remove("beta")
    before = (rec.dir / "task.json").read_bytes()
    assert scout.cli.main(["resume", rec.id]) == 2
    assert "no site profile 'beta'" in capsys.readouterr().err
    assert (rec.dir / "task.json").read_bytes() == before


def test_the_agent_refuses_a_slot_against_the_tor_choice():
    sp.add("alpha", ["alpha.test"], base="local-test")
    rec = TaskRecord.create("q", tor=True)
    rec.slot = "alpha"
    s = scout.agent.Scout(rec, llm=object())
    with pytest.raises(ValueError, match="Tor choice is on"):
        s.browser


# -- S1: with the local headless browser -----------------------------------------------------------------------

class CookieSite(http.server.BaseHTTPRequestHandler):
    seen: list[tuple[str, str | None]] = []

    def do_GET(self):  # noqa: N802
        CookieSite.seen.append((self.path, self.headers.get("Cookie")))
        body = f"<html><head><title>{self.path}</title></head><body><main><p>cookie: " \
               f"{self.headers.get('Cookie') or 'none'}</p></main></body></html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        if self.path.startswith("/set"):
            self.send_header("Set-Cookie", "sid=signed-in; Max-Age=86400; Path=/; HttpOnly")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def site():
    CookieSite.seen = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CookieSite)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def browser_task(url: str, *, tor: bool = False, slot: str | None = None, objective: str = "Sign in.") -> TaskRecord:
    from test_browser_tools import Fake
    from test_phase1 import call, mock_client
    from scout.approvals import ApprovalPolicy
    from scout.resilience import RetryPolicy
    rec = TaskRecord.create(objective, tor=tor)
    rec.slot = slot
    return scout.agent.Scout(
        rec, llm=Fake([[call("browser_open", url=url)], [call("finish", report="[done] opened")]]),
        client_factory=mock_client, browser_profile="local-test", approvals=ApprovalPolicy("ask"),
        model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None), verify=False).run()


def cookies_on(path: str) -> list[str | None]:
    return [c for p, c in CookieSite.seen if p == path]


def test_a_sign_in_cookie_persists_across_tasks_in_a_site_profile_and_profiles_do_not_share(site):
    sp.add("alpha", ["127.0.0.1"], base="local-test")      # local-test stops its browser at the end of a task
    sp.add("beta", ["beta.test"], base="local-test")
    first = browser_task(f"{site}/set")
    assert first.steps[0].ok and "Moved to the site profile alpha" in first.steps[0].summary
    moves = first.state["profile_moves"]
    assert [(m["from"], m["to"], m["site"]) for m in moves] == [("local-test", "alpha", "127.0.0.1")]
    events = [json.loads(line) for line in (first.dir / "events.jsonl").read_text().splitlines()]
    assert any(e["kind"] == "profile_move" and e["to"] == "alpha" for e in events)
    assert cookies_on("/set") == [None]

    second = browser_task(f"{site}/show")                  # the next task, a new browser on the same profile
    assert second.state["profile_moves"][0]["to"] == "alpha"
    assert cookies_on("/show") == ["sid=signed-in"]

    third = browser_task(f"{site}/show", slot="beta")      # another site profile: its own cookies
    assert "profile_moves" not in third.state
    assert cookies_on("/show") == ["sid=signed-in", None]

    data = scout_home() / "site-profiles"
    assert (data / "alpha").is_dir() and any((data / "alpha").iterdir())
    assert (data / "beta").is_dir() and any((data / "beta").iterdir())
    assert ROOT.resolve() not in data.resolve().parents


def test_a_tor_task_does_not_move_to_a_non_tor_site_profile(site):
    sp.add("alpha", ["127.0.0.1"], base="local-test")
    rec = browser_task(f"{site}/set", tor=True)
    assert rec.steps[0].ok
    note = json.loads(next(m["content"] for m in rec.messages if m["role"] == "tool"))["profile"]
    assert "Tor choice is on" in note and "stays in local-test" in note
    assert "profile_moves" not in rec.state and rec.tor is True
    assert [h["gate"] for h in rec.denial_hints] == ["site-profile-tor"]
    assert not any((scout_home() / "site-profiles" / "alpha").iterdir())    # its data was never opened


@pytest.mark.no_browser
def test_a_sub_agent_does_not_move():
    sp.add("alpha", ["alpha.test"], base="local-test")
    s = scout.agent.Scout(TaskRecord.create("q", tor=False), llm=object(), browser_profile="local-test",
                          site_moves=False)
    assert s._site_move("https://alpha.test/") is None and s._browser is None


# -- Review fixes (F1-F13) ------------------------------------------------------------------------------------

from scout import sitematch  # noqa: E402


# F1-F3: one rule for credentials and site profiles: the domain as typed and its subdomains, never a guess at a
# registrable domain.

@pytest.mark.parametrize("url,match", [
    ("https://mybank.com.uy/", True), ("https://www.mybank.com.uy/login", True),
    ("https://evil.com.uy/", False), ("https://com.uy/", False), ("https://mybank.com.uy.evil.net/", False),
    ("https://evil.net\\@mybank.com.uy/", False), ("https://evil.net\\.mybank.com.uy/", False),
    ("https://user@mybank.com.uy/", False), ("https://mybank.com.uy@evil.net/", False),
    ("javascript:alert('mybank.com.uy')", False), ("mailto:me@mybank.com.uy", False),
    ("file://mybank.com.uy/etc/passwd", False), ("data:text/html,mybank.com.uy", False),
    ("ftp://mybank.com.uy/", False), ("//mybank.com.uy/", False), ("https://mybank.com.uy:abc/", False),
])
def test_a_url_matches_the_stored_domain_and_its_subdomains_only(url, match):
    vault = v.Vault()
    vault.add(entry(domains=["mybank.com.uy"]))
    assert (vault.entry_for_url(url) is not None) is match
    assert sitematch.url_matches(url, "mybank.com.uy") is match
    cfg = cfg_with(bank=(["mybank.com.uy"], "research", 9400))
    moved = sp.move_for(cfg, url, current="research", tor=False)
    assert (moved is not None and moved.to == "bank") is match


@pytest.mark.parametrize("url", ["https://evil.net\\@example.com/", "https://user@example.com/",
                                 "javascript:alert(1)", "mailto:a@example.com", "file:///example.com",
                                 "data:text/html,example.com"])
def test_these_addresses_match_nothing(url):
    v.Vault().add(entry(domains=["example.com"]))
    assert v.entry_for_url(url) is None
    assert sp.move_for(cfg_with(bank=(["example.com"], "research", 9400)), url, current="research",
                       tor=False) is None


def test_an_idn_domain_is_stored_as_ascii_and_matches_both_spellings():
    vault = v.Vault()
    vault.add(entry(domains=["München.de"]))
    assert vault.get("bank").domains == ("xn--mnchen-3ya.de",)
    for url in ("https://münchen.de/", "https://www.MÜNCHEN.de/x", "https://xn--mnchen-3ya.de/"):
        assert vault.entry_for_url(url).site == "bank"
    with pytest.raises(v.VaultError, match="already belongs"):
        vault.add(entry("other", ["xn--mnchen-3ya.de"]))
    assert sp.site_of("münchen.de") == "xn--mnchen-3ya.de"


@pytest.mark.parametrize("domain", ["co.uk", "github.io", "com", "a:b", ":::", "10.0.0.1", "192.168.1.1",
                                    "10.1", "a..b", "ftp://example.com", "user@example.com", "", "com.br"])
def test_these_are_refused_as_stored_domains(domain):
    with pytest.raises(v.VaultError, match="not a domain"):
        entry(domains=[domain])
    with pytest.raises(sp.SiteProfileError, match="not a domain"):
        sp.site_of(domain)


@pytest.mark.parametrize("domain,stored", [("localhost", "localhost"), ("127.0.0.1", "127.0.0.1"),
                                           ("[::1]", "::1"), ("x.github.io", "x.github.io"),
                                           ("https://Login.Example.com:8443/a?b", "login.example.com")])
def test_these_are_stored_as_typed(domain, stored):
    assert entry(domains=[domain]).domains == (stored,)


def test_a_github_pages_site_does_not_match_its_neighbour():
    vault = v.Vault()
    vault.add(entry(domains=["x.github.io"]))
    assert vault.entry_for_url("https://x.github.io/") is not None
    assert vault.entry_for_url("https://y.github.io/") is None
    assert vault.entry_for_url("https://github.io/") is None


def test_an_ip_address_matches_only_itself():
    assert sitematch.url_matches("http://127.0.0.1:8080/", "127.0.0.1")
    assert sitematch.url_matches("http://[::1]/", "::1")
    assert not sitematch.url_matches("http://1.127.0.0.1/", "127.0.0.1")


# F4: the key is exactly the URL-safe base64 of 32 bytes.

@pytest.mark.parametrize("make", [
    lambda k: f'"{k}"', lambda k: f"'{k}'", lambda k: f"x{k}", lambda k: f"{k}x", lambda k: f"{k[:20]} {k[20:]}",
    lambda k: f"{k} trailing", lambda k: k.replace("-", "+").replace("_", "/") if ("-" in k or "_" in k) else k + "+",
    lambda k: k[:-2] + ("B" if k[-2] != "B" else "C") + "=",          # decodes, but not canonical (low bits set)
    lambda k: k[:-1] + "==", lambda k: k[:40],
])
def test_a_malformed_key_is_refused(monkeypatch, make):
    key = bytes(32)                                          # encodes as 43 'A' and '=': the last char is canonical
    text = make(v.encode_key(key))
    monkeypatch.setenv("SCOUT_VAULT_KEY", text)
    with pytest.raises(v.VaultError, match="not a vault key") as e:
        v.find_key()
    assert text.strip() not in str(e.value) or not text.strip()


def test_a_well_formed_key_is_accepted_with_or_without_padding(monkeypatch):
    key = os.urandom(32)
    for text in (v.encode_key(key), v.encode_key(key).rstrip("="), f"  {v.encode_key(key)}\n"):
        monkeypatch.setenv("SCOUT_VAULT_KEY", text)
        assert v.find_key()[0] == key


# F5: the same site in two site profiles, one per route; each task moves to the one of its route.

def test_one_site_two_routes_each_task_moves_to_its_own(capsys):
    assert scout.cli.main(["profile", "add", "bank", "--site", "bank.test", "--base", "research"]) == 0
    assert scout.cli.main(["profile", "add", "bank-tor", "--site", "bank.test", "--base", "research-tor"]) == 0
    assert scout.cli.main(["profile", "add", "bank-again", "--site", "www.bank.test", "--site", "bank.test",
                           "--base", "research"]) == 1
    assert "same way" in capsys.readouterr().err
    cfg = load_browser_config()
    assert sp.move_for(cfg, "https://www.bank.test/", current="research-tor", tor=True).to == "bank-tor"
    assert sp.move_for(cfg, "https://www.bank.test/", current="research", tor=False).to == "bank"
    for tor, want in ((True, "bank-tor"), (False, "bank")):
        rec = TaskRecord.create("q", tor=tor)
        s = scout.agent.Scout(rec, llm=object())
        try:
            note = s._site_move("https://login.bank.test/")
            assert f"Moved to the site profile {want}" in note and s.browser.profile == want
            assert rec.denial_hints == [] and rec.state["browser_profile"] == want
        finally:
            s.browser.close()


def test_a_tor_task_is_refused_only_when_every_profile_for_the_site_goes_directly():
    cfg = cfg_with(bank=(["bank.test"], "research", 9400))
    stay = sp.move_for(cfg, "https://bank.test/", current="research-tor", tor=True)
    assert stay.to is None and stay.gate == "site-profile-tor"
    assert "adds a site profile for bank.test based on the Tor profile" in stay.why
    cfg = cfg_with(bank=(["bank.test"], "research", 9400), tbank=(["bank.test"], "research-tor", 9401))
    assert sp.move_for(cfg, "https://bank.test/", current="research-tor", tor=True).to == "tbank"
    with pytest.raises(ConfigError, match="also belongs to a, which goes the same way"):
        cfg_with(a=(["bank.test"], "research", 9400), b=(["bank.test"], "research", 9401))


# F6: every entry of the site-profiles file is checked when it is read.

@pytest.mark.parametrize("body,error", [
    ("profiles: [1, 2]", "'profiles' must be a mapping"),
    ("- a\n- b", "expected a mapping"),
    ("profiles: {bank: {sites: [bank.test], base: research, port: 9400", "not a site-profiles file"),
    ("profiles: {Bad Name: {sites: [bank.test], base: research, port: 9400}}", "site profile Bad Name: bad name"),
    ("profiles: {'../x': {sites: [bank.test], base: research, port: 9400}}", "bad name"),
    ("profiles: {bank: [1]}", "site profile bank: an entry is a mapping"),
    ("profiles: {bank: {sites: [], base: research, port: 9400}}", "site profile bank: sites must be"),
    ("profiles: {bank: {sites: bank.test, base: research, port: 9400}}", "sites must be"),
    ("profiles: {bank: {sites: [1], base: research, port: 9400}}", "sites must be"),
    ("profiles: {bank: {sites: [co.uk], base: research, port: 9400}}", "site profile bank: 'co.uk' is not a domain"),
    ("profiles: {bank: {sites: [bank.test], base: [research], port: 9400}}", "base must be"),
    ("profiles: {bank: {sites: [bank.test], base: research, port: '9400'}}", "port must be"),
    ("profiles: {bank: {sites: [bank.test], base: research, port: 80}}", "port must be"),
    ("profiles: {bank: {sites: [bank.test], base: research, port: 70000}}", "port must be"),
    ("profiles: {bank: {sites: [bank.test], base: research, port: true}}", "port must be"),
])
def test_a_bad_site_profiles_file_is_a_config_error_naming_the_file_and_profile(body, error):
    path = sp.profiles_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    for action in (sp.read, load_browser_config):
        with pytest.raises(ConfigError, match=error) as e:
            action()
        assert str(path) in str(e.value)


def test_sites_in_the_file_are_normalised_when_read():
    path = sp.profiles_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("profiles: {bank: {sites: [WWW.Bank.Test., bank.test], base: research, port: 9400}}")
    assert sp.read()["bank"].sites == ("www.bank.test", "bank.test")


def test_a_broken_site_profiles_file_stops_a_slot_with_an_error(stub, capsys):
    path = sp.profiles_file()
    path.write_text("profiles: {bank: {sites: [bank.test], base: research, port: 1}}")
    assert scout.cli.main(["run", "--no-tor", "--slot", "bank", "q"]) == 2
    assert "port must be" in capsys.readouterr().err
    assert stub.made == [] and TaskRecord.list_ids() == []
    assert scout.cli.main(["profile", "list"]) == 1


# F7: a sub-agent gets the parent's slot even before the parent opened its browser.

def test_a_sub_agent_inherits_the_slot_before_the_parent_opens_a_browser(monkeypatch):
    from scout.subtasks import Part
    sp.add("alpha", ["alpha.test"], base="local-test")
    rec = TaskRecord.create("Survey.", tor=False)
    rec.slot = "alpha"
    parent = scout.agent.Scout(rec, llm=object(), verify=False)
    seen = []

    class Spy(scout.agent.Scout):
        def __init__(self, *a, **kw):
            seen.append((kw.get("browser_profile"), kw.get("site_moves")))
            super().__init__(*a, **kw)

        def run(self):
            self.rec.status, self.rec.report = "done", "nothing"
            self.rec.save()
            return self.rec
    monkeypatch.setattr(scout.agent, "Scout", Spy)
    assert parent._browser is None
    child = parent._run_sub(Part(1, "one part of it"))
    assert child.status == "done" and seen == [("alpha", False)]


# F8: a move closes Scout's tabs in the old profile and leaves the user's tabs alone (rule 9).

def test_a_move_closes_only_scouts_tabs_in_the_old_profile(site, tmp_path, monkeypatch):
    import asyncio
    import signal

    import yaml
    from playwright.async_api import async_playwright
    from scout.browser import hosts
    from test_browser_tools import Fake
    from test_phase1 import call, mock_client
    from scout.approvals import ApprovalPolicy
    from scout.browser.hosts import free_port
    from scout.resilience import RetryPolicy

    raw = yaml.safe_load((ROOT / "config" / "browsers.yaml").read_text())
    port = free_port()
    raw["profiles"]["user-local"] = {"host": "local", "browser": "chromium", "headless": True, "port": port}
    browsers = tmp_path / "browsers.yaml"
    browsers.write_text(yaml.safe_dump(raw))
    monkeypatch.setenv("SCOUT_BROWSERS_FILE", str(browsers))
    monkeypatch.setattr(hosts, "LOCAL_PROFILES", tmp_path / "local-profiles")     # never the real ~/.scout
    sp.add("alpha", ["localhost"], base="local-test")
    first, user = f"{site}/first", f"{site}/user-tab"          # 127.0.0.1: not alpha's site

    async def start_user_browser():
        async with async_playwright() as pw:
            ep = await hosts.start_local(load_browser_config().profile("user-local"),
                                         chromium_path=pw.chromium.executable_path)
            b = await pw.chromium.connect_over_cdp(ep.ws_url)
            page = await b.contexts[0].new_page()               # the user's own tab: Scout did not open it
            await page.goto(user)
            await b.close()                                     # disconnects; the browser and the tab stay
            return ep.info["pid"]

    async def urls():
        async with async_playwright() as pw:
            b = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            out = [p.url for c in b.contexts for p in c.pages]
            await b.close()
            return out

    pid = asyncio.run(start_user_browser())
    try:
        rec = TaskRecord.create("Sign in.", tor=False)
        second = f"http://localhost:{site.rsplit(':', 1)[1]}/second"
        scout.agent.Scout(
            rec, llm=Fake([[call("browser_open", url=first)], [call("browser_open", url=second)],
                           [call("finish", report="[done] opened")]]),
            client_factory=mock_client, browser_profile="user-local", approvals=ApprovalPolicy("ask"),
            model_policy=RetryPolicy(attempts=2, base=0, sleep=lambda s: None), verify=False).run()
        assert rec.steps[0].ok and rec.steps[1].ok, [s.summary for s in rec.steps]
        assert "Moved to the site profile alpha" in rec.steps[1].summary
        assert [(m["from"], m["to"]) for m in rec.state["profile_moves"]] == [("user-local", "alpha")]
        assert [p for p, _ in CookieSite.seen if p in ("/first", "/second")] == ["/first", "/second"]
        left = asyncio.run(urls())
        assert user in left                                     # the user's tab is still open
        assert first not in left                                # Scout's tab in the old profile was closed
    finally:
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


# F9: a resumed task opens its browser in the site profile it last moved to, while that still fits.

@pytest.mark.no_browser
def test_a_resumed_task_reopens_the_site_profile_it_moved_to():
    sp.add("bank", ["bank.test"], base="research")
    sp.add("bank-tor", ["bank.test"], base="research-tor")
    cases = [(False, "bank", "bank", None), (True, "bank-tor", "bank-tor", None),
             (True, "bank", "research-tor", "does not go the way"), (False, "gone", "research", "no longer exists")]
    for tor, saved, want, note in cases:
        rec = TaskRecord.create("q", tor=tor)
        rec.state["browser_profile"] = saved
        notes = []
        s = scout.agent.Scout(rec, llm=object(), notify=notes.append)
        try:
            assert s.browser.profile == want
        finally:
            s.browser.close()
        assert (note is None and notes == []) or (note and note in notes[0] and saved in notes[0])
    rec = TaskRecord.create("q", tor=False)
    rec.state["browser_profile"] = "bank"
    s = scout.agent.Scout(rec, llm=object(), browser_profile="research")        # an explicit profile wins
    try:
        assert s.browser.profile == "research"
    finally:
        s.browser.close()


# F10: reading creates nothing; SCOUT_HOME is made on the first write. .env is not read under pytest.

def test_reading_an_absent_vault_creates_nothing():
    home = scout_home(create=False)
    assert not home.exists()
    vault = v.Vault()
    assert vault.entries() == {} and vault.get("bank") is None and vault.sites() == []
    assert vault.entry_for_url("https://example.com/") is None and v.entry_for_url("https://example.com/") is None
    assert vault.remove("bank") is False
    assert not home.exists()
    vault.add(entry())
    assert stat.S_IMODE(home.stat().st_mode) == 0o700 and vault.path.exists()


def test_env_is_not_read_under_pytest(monkeypatch):
    import dotenv
    calls = []
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: calls.append(a))
    monkeypatch.setattr("scout.config.load_dotenv", lambda *a, **k: calls.append(a))
    scout_home(create=False)
    v.find_key()
    assert calls == []


# F11: an empty --otp answer is an error, not "no seed".

def test_an_empty_seed_is_an_error(typed, capsys):
    with pytest.raises(v.VaultError, match="not base32"):
        entry(otp_seed="")
    typed += [PASSWORD, PASSWORD, ""]
    assert vault_cli("add", "bank", "--domain", "example.com", "--user", USER, "--otp") == 1
    assert "not base32" in capsys.readouterr().err
    assert not v.Vault().path.exists()


# F12: a local site profile's data folders are private even when they existed with a looser mode.

def test_start_local_makes_a_site_profiles_folders_private(tmp_path, monkeypatch):
    import asyncio
    import dataclasses
    import sys
    from scout.browser import hosts
    data = tmp_path / "sp" / "alpha"
    data.mkdir(parents=True, mode=0o755)
    os.chmod(data.parent, 0o755)
    os.chmod(data, 0o755)

    class Stop(Exception):
        pass

    async def no_browser(*a, **k):
        raise Stop
    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_browser)
    profile = dataclasses.replace(load_browser_config().profile("local-test"), data_dir=str(data), port=0)
    with pytest.raises(Stop):
        asyncio.run(hosts.start_local(profile, chromium_path=sys.executable))
    assert stat.S_IMODE(data.stat().st_mode) == 0o700 and stat.S_IMODE(data.parent.stat().st_mode) == 0o700


# F13: the smaller fixes.

def test_resume_with_a_refused_slot_prints_no_take_note(stub, capsys):
    rec = TaskRecord.create("q", tor=True)
    rec.status = "paused"
    rec.save()
    before = (rec.dir / "task.json").read_bytes()
    assert scout.cli.main(["resume", rec.id, "--slot", "alpha"]) == 2          # alpha goes directly; Tor is on
    out, err = capsys.readouterr()
    assert "Tor choice is on" in err and "alpha" not in out
    assert (rec.dir / "task.json").read_bytes() == before and stub.made == []


@pytest.mark.parametrize("contents", [b'{"entries": []}', b'{"entries": {"bank": "x"}}', b'{"entries": {"bank": [1]}}',
                                      b"[]", b'{"entries": {"bank": null}}'])
def test_malformed_vault_contents_are_a_vault_error(contents):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    vault = v.Vault()
    vault.add(entry())
    key, _ = v.find_key()
    nonce = os.urandom(v.NONCE_BYTES)
    header = v.MAGIC + bytes([v.VERSION]) + nonce
    vault.path.write_bytes(header + AESGCM(key).encrypt(nonce, contents, header))
    with pytest.raises(v.VaultError, match="not readable"):
        vault.entries()


def test_a_keyring_that_cannot_be_read_is_never_written(monkeypatch, keyring_store):
    import keyring.core
    from keyring.errors import KeyringError
    fake = keyring.core._keyring_backend
    keyring_store[(v.KEY_SERVICE, v.KEY_ACCOUNT)] = v.encode_key(b"k" * 32)     # a key the read cannot see

    def flaky_get(service, username):
        raise KeyringError("locked for a moment")
    monkeypatch.setattr(fake, "get_password", flaky_get)
    vault = v.Vault()
    with pytest.raises(v.VaultError, match="could not be read.*not written") as e:
        vault.add(entry())
    assert "SCOUT_VAULT_KEY" in str(e.value)
    assert keyring_store[(v.KEY_SERVICE, v.KEY_ACCOUNT)] == v.encode_key(b"k" * 32)     # not overwritten
    assert not vault.path.exists()


def test_a_campaign_preflight_checks_the_host_of_the_slot(monkeypatch):
    from scout import campaign
    from scout.browser import hosts
    sp.add("bank", ["bank.test"], base="research")
    asked = []

    async def helper(profile, *args, **kw):
        asked.append((profile.name, args))
        return {"ok": True}
    monkeypatch.setattr(hosts, "run_helper", helper)
    rec = TaskRecord.create("q", tor=False)
    rec.slot = "bank"

    class Up:
        def list_models(self):
            return ["m"]
    assert campaign.preflight(rec, llm_factory=Up) is None
    assert asked == [("bank", ("status",))]
    rec.slot = None
    assert campaign.preflight(rec, llm_factory=Up) is None
    assert asked[-1][0] == load_browser_config().search.profile


def test_scout_vault_file_overrides_the_path_and_is_refused_inside_the_repository(tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere" / "my-vault"
    monkeypatch.setenv("SCOUT_VAULT_FILE", str(elsewhere))
    vault = v.Vault()
    assert vault.path == elsewhere.resolve()
    vault.add(entry())
    assert elsewhere.exists() and not (scout_home(create=False) / "vault").exists()
    assert stat.S_IMODE(elsewhere.parent.stat().st_mode) == 0o700
    monkeypatch.setenv("SCOUT_VAULT_FILE", str(ROOT / "vault"))
    with pytest.raises(HomeError, match="inside the repository"):
        v.Vault()


def test_a_custom_key_source_is_used(monkeypatch, keyring_store):
    kept = {}
    custom = v.KeySource("a password manager", lambda: kept.get("key"), lambda k: kept.__setitem__("key", k))
    monkeypatch.setattr(v, "KEY_SOURCES", (custom,))
    vault = v.Vault()
    vault.add(entry())
    assert len(kept["key"]) == 32 and keyring_store == {}
    assert vault.get("bank").password == PASSWORD
    kept.clear()
    with pytest.raises(v.VaultError, match="a password manager: no key"):
        vault.entries()


def test_a_vault_written_before_otp_seed_and_notes_existed_loads():
    import json as _json
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    vault = v.Vault()
    vault.add(entry("seed-site", ["seed.test"]))                 # makes the key
    key, _ = v.find_key()
    old = {"entries": {"bank": {"domains": ["example.com"], "username": USER, "password": PASSWORD}}}
    nonce = os.urandom(v.NONCE_BYTES)
    header = v.MAGIC + bytes([v.VERSION]) + nonce
    vault.path.write_bytes(header + AESGCM(key).encrypt(nonce, _json.dumps(old).encode(), header))
    got = vault.get("bank")
    assert (got.otp_seed, got.notes, got.extra, got.password) == (None, "", {}, PASSWORD)
    assert vault.entry_for_url("https://www.example.com/").site == "bank"


# -- second review (R1-R6) ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("typed", ["straße.de", "faß.de", "βόλος.gr", "a‍b.example"])
def test_idna_deviation_characters_are_refused_in_a_typed_domain(typed):
    # Python's idna codec (IDNA 2003) maps them to another registered domain (straße.de -> strasse.de); browsers
    # keep them (xn--strae-oqa.de). The person gives the xn-- form instead.
    with pytest.raises(sitematch.SiteError, match="xn--"):
        sitematch.normalize_domain(typed)
    assert sitematch.normalize_domain("xn--strae-oqa.de") == "xn--strae-oqa.de"
    assert not sitematch.url_matches("https://strasse.de/", "xn--strae-oqa.de")


@pytest.mark.parametrize("url", ["https://evil.net＼.example.com/", "https://evil.net%2f.example.com/",
                                 "https://evil.net%5c.example.com/", "https://evil.net%40.example.com/",
                                 "https://evil.net .example.com/", "https://evil.net\x00.example.com/",
                                 "https://example.com../"])
def test_a_host_with_a_character_no_host_has_matches_nothing(url):
    assert sitematch.host_of(url) is None
    assert not sitematch.url_matches(url, "example.com")
    assert sitematch.url_matches("https://example.com./", "example.com")       # one trailing dot is the same host


@pytest.mark.parametrize("typed", ["[[[127.0.0.1]]]", "127.0.0.1]"])
def test_brackets_are_only_an_ipv6_pair(typed):
    with pytest.raises(sitematch.SiteError):
        sitematch.normalize_domain(typed)


@pytest.mark.parametrize("raw", [{"domains": 123, "username": "u", "password": "p"},
                                 {"domains": "example.com", "username": "u", "password": "p"},
                                 {"domains": [123], "username": "u", "password": "p"},
                                 {"domains": ["example.com"], "username": 5, "password": "p"},
                                 {"domains": ["example.com"], "username": "u", "password": "p", "otp_seed": 7},
                                 {"domains": ["example.com"], "username": "u", "password": "p", "notes": []}])
def test_a_malformed_entry_in_the_vault_is_a_vault_error(raw):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    vault = v.Vault()
    vault.add(entry())
    key, _ = v.find_key()
    nonce = os.urandom(v.NONCE_BYTES)
    header = v.MAGIC + bytes([v.VERSION]) + nonce
    plain = json.dumps({"entries": {"bank": raw}}).encode()
    vault.path.write_bytes(header + AESGCM(key).encrypt(nonce, plain, header))
    with pytest.raises(v.VaultError, match="malformed"):
        vault.entries()


def test_a_trailing_newline_is_not_part_of_a_valid_name():
    with pytest.raises(v.VaultError):
        v.make_entry("bank\n", domains=["example.com"], username="u", password="p")
    with pytest.raises(sp.SiteProfileError):
        sp.add("bank\n", ["example.com"])


def test_a_vault_at_an_explicit_path_needs_no_scout_home(tmp_path, monkeypatch):
    monkeypatch.setenv("SCOUT_HOME", "")
    vault = v.Vault(tmp_path / "sub" / "vault")
    vault._make_folder()
    assert stat.S_IMODE((tmp_path / "sub").stat().st_mode) == 0o700


@pytest.mark.parametrize("body", ["profiles: []\n", "profiles: false\n", "profiles: ''\n", "profiles: 0\n"])
def test_a_falsy_profiles_value_that_is_not_a_mapping_is_refused(tmp_path, body):
    f = tmp_path / "sp.yaml"
    f.write_text(body)
    with pytest.raises(ConfigError):
        sp.read(f)
