"""V2 S2: the vault. Site credentials in one encrypted file on the workstation, for `sign_in` (S3) to use.

    python -m scout vault add <site> --domain example.com --user me [--notes "…"] [--otp] [--replace]
    python -m scout vault list            # site names and their domains, nothing else
    python -m scout vault remove <site>

The file (`SCOUT_VAULT_FILE`, default `$SCOUT_HOME/vault`) is a small header and one AES-256-GCM ciphertext:

    b"SCOUTVLT" | version (1 byte) | nonce (12 bytes) | ciphertext and tag

The header is the associated data, so a change to any byte of the file fails the tag. A fresh nonce is drawn on every
write; writes are atomic (temporary file, fsync, rename) with mode 0600, and every read-modify-write holds an
exclusive lock on `<vault>.lock`, so two processes adding at once never lose an entry.

The key is 32 random bytes. It is looked up in KEY_SOURCES, in order: `SCOUT_VAULT_KEY` (URL-safe base64, for a host
with no keyring), then the OS keyring (service KEY_SERVICE, account KEY_ACCOUNT). The first `vault add` with no vault
file makes the key and stores it in the first source that can store one. It fails closed: a vault file with no key
anywhere is an error (a new key would orphan the file), and a wrong key or a damaged file reads nothing and writes
nothing.

An entry's `domains` are the hosts the person typed, normalised (scout/sitematch.py): a page matches an entry when its
host is one of them or a subdomain of one, over http or https, with no user name or backslash in its address. They
are never widened to a "registrable domain" guess. When several entries match, the most specific domain wins.

Secrets never leave this module in text: an Entry's repr and str mask everything but the site and its domains, and
no error message carries a value from an entry or the key. S3 reads `entry.password` itself and types it; the model
never sees it.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import dataclasses
import fcntl
import hashlib
import hmac
import json
import os
import re
import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, ClassVar, Iterator

from . import sitematch
from .config import ROOT, HomeError, outside_repository, scout_home

MAGIC = b"SCOUTVLT"
VERSION = 1
NONCE_BYTES = 12
KEY_BYTES = 32
TAG_BYTES = 16
KEY_SERVICE = "online-scout"          # the OS keyring entry that holds the vault key
KEY_ACCOUNT = "vault-key"
SITE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
KEY_TEXT_RE = re.compile(r"^[A-Za-z0-9_-]{43}=?$")     # 32 bytes as URL-safe base64, with or without its padding
NEW_KEY_HINT = ('python -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"')


class VaultError(RuntimeError):
    """A vault problem, with its cause and the fix. Never carries a secret."""


class KeySourceError(RuntimeError):
    """One key source could not be read or written (the reason, never a key)."""


# -- the key ----------------------------------------------------------------------------------------------------

def _decode_key(text: str, where: str) -> bytes:
    """A key exactly as encode_key writes it (the padding optional): anything else (quotes, spaces, other
    characters, text around it, a form that decodes but does not round-trip) is an error naming no part of it."""
    raw = text.strip()
    key = b""
    if KEY_TEXT_RE.fullmatch(raw):
        try:
            key = base64.urlsafe_b64decode(raw.rstrip("=") + "=")
        except (binascii.Error, ValueError):
            key = b""
        if encode_key(key).rstrip("=") != raw.rstrip("="):
            key = b""
    if len(key) != KEY_BYTES:
        raise VaultError(f"{where} is not a vault key (it must be {KEY_BYTES} bytes as URL-safe base64). "
                         f"Make one with: {NEW_KEY_HINT}")
    return key


def encode_key(key: bytes) -> str:
    return base64.urlsafe_b64encode(key).decode()


def _env_key() -> bytes | None:
    if not os.environ.get("PYTEST_CURRENT_TEST"):          # never under pytest: a developer's .env must not reach a test
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env", override=False)
    raw = os.environ.get("SCOUT_VAULT_KEY", "").strip()
    return _decode_key(raw, "SCOUT_VAULT_KEY") if raw else None


def _keyring():
    import keyring
    backend = keyring.get_keyring()
    if os.environ.get("PYTEST_CURRENT_TEST") and not getattr(backend, "scout_test_backend", False):
        raise HomeError("a test reached the real OS keyring: tests/conftest.py must install the fake backend")
    return backend


def _keyring_key() -> bytes | None:
    from keyring.errors import KeyringError
    try:
        stored = _keyring().get_password(KEY_SERVICE, KEY_ACCOUNT)
    except KeyringError as e:
        raise KeySourceError(f"the OS keyring could not be read ({type(e).__name__})") from None
    return _decode_key(stored, "the key in the OS keyring") if stored else None


def _keyring_store(key: bytes) -> None:
    from keyring.errors import KeyringError
    try:
        _keyring().set_password(KEY_SERVICE, KEY_ACCOUNT, encode_key(key))
    except KeyringError as e:
        raise KeySourceError(f"the OS keyring could not store the key ({type(e).__name__})") from None


@dataclass(frozen=True)
class KeySource:
    """Where the vault key can come from. `get` returns the key or None (raises KeySourceError when the source
    cannot be read); `put` stores a new key (None: this source is only read). A new source, a password manager
    for example, is one function or two and one entry in KEY_SOURCES. `present` (V2 N9, for `scout doctor`) says
    whether the source can be used, without reading any key: (usable, what was seen); None: it cannot be told."""
    name: str
    get: Callable[[], bytes | None]
    put: Callable[[bytes], None] | None = None
    present: Callable[[], tuple[bool, str]] | None = None


def _env_key_present() -> tuple[bool, str]:
    """Is SCOUT_VAULT_KEY set? Its value is neither decoded nor shown."""
    return (True, "set") if os.environ.get("SCOUT_VAULT_KEY", "").strip() else (False, "not set")


def _keyring_present() -> tuple[bool, str]:
    """Is an OS keyring backend usable? Nothing is read from it (no password prompt either)."""
    try:
        backend = _keyring()
    except HomeError:
        raise
    except Exception as e:  # noqa: BLE001 - a broken keyring install is reported, not raised
        return False, f"no keyring backend ({type(e).__name__})"
    from keyring.backends import fail
    if isinstance(backend, fail.Keyring) or getattr(backend, "priority", 1) <= 0:
        return False, f"no usable keyring backend ({type(backend).__name__})"
    return True, f"available ({type(backend).__module__.rsplit('.', 1)[-1]} {type(backend).__name__})"


KEY_SOURCES: tuple[KeySource, ...] = (
    KeySource("SCOUT_VAULT_KEY", lambda: _env_key(), present=lambda: _env_key_present()),
    KeySource("the OS keyring", lambda: _keyring_key(), lambda k: _keyring_store(k), present=lambda: _keyring_present()),
)


def _find_key() -> tuple[bytes | None, list[str], dict[str, str]]:
    """The key from the first source that has one, why the sources before it had none, and the sources that could
    not be read (name: why)."""
    problems, unreadable = [], {}
    for src in KEY_SOURCES:
        try:
            key = src.get()
        except KeySourceError as e:
            problems.append(f"{src.name}: {e}")
            unreadable[src.name] = str(e)
            continue
        if key is not None:
            return key, problems, unreadable
        problems.append(f"{src.name}: no key")
    return None, problems, unreadable


def find_key() -> tuple[bytes | None, list[str]]:
    """The key from the first source that has one, and why the sources before it had none."""
    key, problems, _ = _find_key()
    return key, problems


def _new_key(unreadable: dict[str, str] | None = None) -> bytes:
    """A new key, stored in the first source that can store one. A source that could not be read just now
    (`unreadable`) is never written: a passing read error must not replace a key that is there. Nothing stored: an
    error with the fix."""
    key = os.urandom(KEY_BYTES)
    unreadable = unreadable or {}
    problems = []
    for src in KEY_SOURCES:
        if src.put is None:
            continue
        if src.name in unreadable:
            problems.append(f"{src.name}: {unreadable[src.name]}; not written, since it may hold a key already")
            continue
        try:
            src.put(key)
            if src.get() == key:
                return key
            problems.append(f"{src.name}: the key did not read back")
        except KeySourceError as e:
            problems.append(f"{src.name}: {e}")
    raise VaultError("no place to keep a new vault key (" + "; ".join(problems) + "). On a host with no OS keyring, "
                     f"make a key with {NEW_KEY_HINT} and set it as SCOUT_VAULT_KEY (in .env, which is git-ignored), "
                     "then add the site again. Keep a copy of the key: without it the vault cannot be opened.")


# -- entries ----------------------------------------------------------------------------------------------------

def normalize_domain(value: str) -> str:
    """A domain as the vault keeps it: the host as typed, normalised (sitematch.normalize_domain); never widened."""
    try:
        return sitematch.normalize_domain(value)
    except sitematch.SiteError as e:
        raise VaultError(str(e)) from None


def normalize_seed(seed: str) -> str:
    """A one-time-code seed as base32 (spaces and case ignored); an error names no part of it."""
    s = re.sub(r"[\s-]", "", str(seed or "")).upper().rstrip("=")
    try:
        if not s or not base64.b32decode(s + "=" * (-len(s) % 8)):
            raise ValueError
    except (binascii.Error, ValueError):
        raise VaultError("the one-time-code seed is not base32 (the letters A-Z and digits 2-7 a site shows "
                         "under 'enter the key by hand')") from None
    return s


@dataclass
class Entry:
    """One site's credentials. The fields after `password` have defaults, so a vault written before a field
    existed still loads; a field written by a newer Scout is kept in `extra` and written back as it was.
    `repr` and `str` show the site and its domains only."""
    site: str
    domains: tuple[str, ...]
    username: str
    password: str
    otp_seed: str | None = None          # base32
    notes: str = ""
    signup: str = ""                     # S5: "pending" (made by sign_up, not confirmed yet), "failed" (the site
                                         # turned it down), "" (an ordinary entry, or a confirmed sign-up)
    mail: dict = field(default_factory=dict)   # S5: an account sign_up made: the mailbox it used (provider,
                                         # address and that provider's credentials); the user's own mailbox: its
                                         # IMAP server ("imap": host[:port]) and address. Every value is hidden.
    extra: dict = field(default_factory=dict)

    REQUIRED: ClassVar[tuple[str, ...]] = ("domains", "username", "password")

    def __repr__(self) -> str:
        return (f"Entry(site={self.site!r}, domains={self.domains!r}, username=<hidden>, password=<hidden>, "
                f"otp_seed={'<hidden>' if self.otp_seed else None}, notes=<hidden>"
                + (f", signup={self.signup!r}" if self.signup else "")
                + (f", mail=<{len(self.mail)} hidden>" if self.mail else "") + ")")

    @property
    def is_mailbox(self) -> bool:
        """S5: the user marked this entry as their own mailbox (`vault add --mailbox-imap`)."""
        return bool(self.mail.get("imap"))

    __str__ = __repr__

    def to_dict(self) -> dict:
        out = {k: v for k, v in self.extra.items()}
        for f in dataclasses.fields(self):
            if f.name not in ("site", "extra"):
                v = getattr(self, f.name)
                out[f.name] = list(v) if isinstance(v, tuple) else v
        return out

    @classmethod
    def from_dict(cls, site: str, raw: dict) -> "Entry":
        missing = [k for k in cls.REQUIRED if not raw.get(k)]
        if missing:
            raise VaultError(f"the vault entry {site!r} has no {', '.join(missing)}: remove it and add it again")
        def bad(field: str) -> VaultError:
            return VaultError(f"the vault entry {site!r} has a malformed {field}: remove it and add it again")
        doms = raw["domains"]
        if not isinstance(doms, list) or not doms or not all(isinstance(d, str) and d for d in doms):
            raise bad("domains (a list of domains)")
        for f in ("username", "password"):
            if not isinstance(raw[f], str):
                raise bad(f)
        if not isinstance(raw.get("otp_seed"), (str, type(None))):
            raise bad("one-time-code seed")
        if not isinstance(raw.get("notes", ""), str):
            raise bad("notes")
        if not isinstance(raw.get("signup", ""), str):
            raise bad("sign-up mark")
        mail = raw.get("mail", {})
        if not isinstance(mail, dict) or not all(isinstance(k, str) and isinstance(x, (str, int, type(None)))
                                                 for k, x in mail.items()):
            raise bad("mailbox details")
        known = {f.name for f in dataclasses.fields(cls)} - {"site", "extra"}
        kw = {k: raw[k] for k in known if k in raw}
        kw["domains"] = tuple(kw["domains"])
        return cls(site=site, extra={k: v for k, v in raw.items() if k not in known}, **kw)


IMAP_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?$")


def make_entry(site: str, *, domains: list[str], username: str, password: str, otp_seed: str | None = None,
               notes: str = "", mail: dict | None = None) -> Entry:
    """A checked entry: a site name, at least one domain (each normalised, never widened), a user name and a
    password; the seed, when given (an empty answer is an error, not "no seed"), base32. `mail` (S5) marks the
    user's own mailbox: {"imap": "host[:port]", "address": "..."} (the address defaults to the user name)."""
    if not SITE_RE.fullmatch(site or ""):
        raise VaultError(f"bad site name {site!r}: use letters, digits, '.', '-' and '_' (up to 64)")
    doms = tuple(dict.fromkeys(normalize_domain(d) for d in domains or []))
    if not doms:
        raise VaultError("an entry needs at least one domain (--domain example.com)")
    if not username:
        raise VaultError("an entry needs a user name (--user)")
    if not password:
        raise VaultError("an entry needs a password")
    box: dict = {}
    if mail:
        imap = str(mail.get("imap") or "").strip()
        if not IMAP_RE.fullmatch(imap):
            raise VaultError(f"bad IMAP server {imap!r}: give host or host:port (TLS, port 993 by default)")
        address = str(mail.get("address") or username).strip()
        if "@" not in address:
            raise VaultError("the mailbox needs its e-mail address (--mailbox-address you@example.org) when the "
                             "user name is not the address")
        box = {"imap": imap, "address": address}
    return Entry(site=site, domains=doms, username=username, password=password,
                 otp_seed=normalize_seed(otp_seed) if otp_seed is not None else None, notes=notes or "", mail=box)


# -- the file ---------------------------------------------------------------------------------------------------

def vault_path() -> Path:
    """SCOUT_VAULT_FILE, else $SCOUT_HOME/vault; never inside the repository. Finding the path creates nothing."""
    home = scout_home(create=False)           # loads .env, and refuses an unset SCOUT_HOME under pytest
    raw = os.environ.get("SCOUT_VAULT_FILE", "").strip()
    return outside_repository(Path(raw), "SCOUT_VAULT_FILE") if raw else home / "vault"


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    dfd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _seal(key: bytes, entries: dict[str, Entry]) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(NONCE_BYTES)
    header = MAGIC + bytes([VERSION]) + nonce
    plain = json.dumps({"entries": {s: e.to_dict() for s, e in sorted(entries.items())}}).encode()
    return header + AESGCM(key).encrypt(nonce, plain, header)


def _open(key: bytes, data: bytes, path: Path) -> dict[str, Entry]:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    head = len(MAGIC) + 1 + NONCE_BYTES
    if len(data) < head + TAG_BYTES or not data.startswith(MAGIC):
        raise VaultError(f"{path} is not a Scout vault file, or it is damaged. Nothing was read or written.")
    if data[len(MAGIC)] != VERSION:
        raise VaultError(f"{path} has vault format {data[len(MAGIC)]}, which this Scout does not know (it knows "
                         f"{VERSION}), or the file is damaged. Nothing was read or written.")
    header = data[:head]
    try:
        plain = AESGCM(key).decrypt(header[-NONCE_BYTES:], data[head:], header)
    except InvalidTag:
        raise VaultError(f"the vault {path} cannot be opened: the key does not match it, or the file was changed or "
                         "damaged. Nothing was read or written. Check SCOUT_VAULT_KEY or the OS keyring entry "
                         f"({KEY_SERVICE} / {KEY_ACCOUNT}).") from None
    try:
        raw = json.loads(plain)["entries"]
        if not isinstance(raw, dict) or not all(isinstance(s, str) and isinstance(e, dict) for s, e in raw.items()):
            raise TypeError
    except (ValueError, KeyError, TypeError):
        raise VaultError(f"the vault {path} opened but its contents are not readable. Nothing was written.") from None
    return {site: Entry.from_dict(site, e) for site, e in raw.items()}


class Vault:
    """The vault file. Every method locks it: shared to read, exclusive to change."""

    def __init__(self, path: str | os.PathLike | None = None):
        self.path = Path(path) if path else vault_path()

    def _make_folder(self) -> None:
        """The vault's folder, made private (0700) when it is not there; SCOUT_HOME is made only here, on a write."""
        folder = self.path.parent
        if folder.exists():
            return
        folder.mkdir(parents=True, mode=0o700)
        os.chmod(folder, 0o700)                   # mkdir's mode is masked by the umask

    @contextlib.contextmanager
    def _locked(self, exclusive: bool) -> Iterator[None]:
        if exclusive:
            self._make_folder()
        fd = os.open(self.path.with_name(self.path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            yield
        finally:
            os.close(fd)                          # closing releases the lock

    def _key_for_existing(self) -> bytes:
        key, problems = find_key()
        if key is None:
            raise VaultError(f"the vault {self.path} exists but no key was found ({'; '.join(problems)}). Supply the "
                             "key it was made with: in the OS keyring (service "
                             f"{KEY_SERVICE}, account {KEY_ACCOUNT}) or as SCOUT_VAULT_KEY. Scout does not make a new "
                             "key, which would lock this file for good.")
        return key

    def _read(self) -> dict[str, Entry]:
        if not self.path.exists():
            return {}
        return _open(self._key_for_existing(), self.path.read_bytes(), self.path)

    def entries(self) -> dict[str, Entry]:
        """Every entry; {} without creating anything when there is no vault file."""
        if not self.path.exists():
            return {}
        with self._locked(exclusive=False):
            return self._read()

    def sites(self) -> list[tuple[str, tuple[str, ...]]]:
        """For `vault list`: each site and its domains, nothing else."""
        return [(s, e.domains) for s, e in sorted(self.entries().items())]

    def get(self, site: str) -> Entry | None:
        return self.entries().get(site)

    def add(self, entry: Entry, *, replace: bool = False) -> bool:
        """Store an entry; True when it replaced one. An existing site needs replace=True. A domain already in
        another site's entry is refused (one entry per domain; a subdomain of another entry's domain may have its own
        entry, and it is the more specific match)."""
        with self._locked(exclusive=True):
            if self.path.exists():
                key = self._key_for_existing()
                entries = _open(key, self.path.read_bytes(), self.path)
            else:
                key, _, unreadable = _find_key()
                key = key or _new_key(unreadable)
                entries = {}
            existed = entry.site in entries
            if existed and not replace:
                raise VaultError(f"the vault already has {entry.site!r}: pass --replace to replace it")
            for other in entries.values():
                shared = set(other.domains) & set(entry.domains)
                if other.site != entry.site and shared:
                    raise VaultError(f"{', '.join(sorted(shared))} already belongs to the entry {other.site!r}: "
                                     "one entry per domain")
            entries[entry.site] = entry
            _atomic_write(self.path, _seal(key, entries))
            return existed

    def remove(self, site: str) -> bool:
        if not self.path.exists():
            return False
        with self._locked(exclusive=True):
            if not self.path.exists():
                return False
            key = self._key_for_existing()
            entries = _open(key, self.path.read_bytes(), self.path)
            if site not in entries:
                return False
            del entries[site]
            _atomic_write(self.path, _seal(key, entries))
            return True

    def mailbox(self) -> Entry | None:
        """S5: the entry the user marked as their own mailbox (`vault add --mailbox-imap`); None when there is none.
        Several marked: an error (Scout does not guess which one)."""
        marked = [e for _, e in sorted(self.entries().items()) if e.is_mailbox]
        if len(marked) > 1:
            raise VaultError(f"several vault entries are marked as the mailbox ({', '.join(e.site for e in marked)}): "
                             "keep one (python -m scout vault add SITE ... --replace without --mailbox-imap)")
        return marked[0] if marked else None

    def entry_for_url(self, url: str) -> Entry | None:
        """The entry for the page at `url` (sitematch.owners: its host is one of the entry's domains or a subdomain
        of one; http or https only; no user name or backslash in the address); the most specific domain wins. A
        look-alike, a sibling under the same suffix or another scheme never matches. None, creating nothing, when
        there is no vault file."""
        if sitematch.host_of(url) is None:
            return None
        entries = self.entries()
        found = sitematch.owners(url, {s: e.domains for s, e in sorted(entries.items())})
        return entries[found[0][0]] if found else None


def entry_for_url(url: str, vault: Vault | None = None) -> Entry | None:
    """For S3: the entry for the page at `url` (Vault.entry_for_url), or None."""
    return (vault or Vault()).entry_for_url(url)


# -- one-time codes (RFC 6238) ----------------------------------------------------------------------------------

def totp(secret: bytes, at: float | None = None, *, digits: int = 6, step: int = 30,
         algorithm: str = "sha1") -> str:
    """The time-based one-time code for `secret` at time `at` (default now)."""
    counter = int((time.time() if at is None else at) // step)
    mac = hmac.new(secret, struct.pack(">Q", counter), getattr(hashlib, algorithm)).digest()
    offset = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


def otp_now(entry: Entry, at: float | None = None) -> str:
    """For S3: the entry's current one-time code, computed in code (6 digits, 30 s, SHA-1: what sites use)."""
    if not entry.otp_seed:
        raise VaultError(f"the vault entry {entry.site!r} has no one-time-code seed (add it again with --otp)")
    s = normalize_seed(entry.otp_seed)
    return totp(base64.b32decode(s + "=" * (-len(s) % 8)), at)
