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
    assert entry(domains=["https://accounts.Example.com/login", "example.com"]).domains == ("example.com",)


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


def test_a_domain_belongs_to_one_entry():
    vault = v.Vault()
    vault.add(entry())
    with pytest.raises(v.VaultError, match="already belongs to the entry 'bank'"):
        vault.add(entry("bank2", ["login.example.com"]))
    with pytest.raises(v.VaultError, match="--replace"):
        vault.add(entry())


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
    assert "added bank" in out and "example.com, example.org" in out and "registrable" in out
    assert v.Vault().get("bank").otp_seed == SEED
    assert vault_cli("list") == 0
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "bank  example.com, example.org"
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
