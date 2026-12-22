"""V2 S1/S2: which site a page belongs to, for credentials (the vault) and site profiles. One rule for both.

A *stored domain* is the host a person typed, normalised (`normalize_domain`): lower case, no trailing dot, IDNA
ASCII (münchen.de is kept as xn--mnchen-3ya.de), no scheme, port, path or user name. It is never widened to a
"registrable domain": a guess at where a site starts (independence.registrable_domain) collapses an unknown public
suffix, so mybank.com.uy and evil.com.uy would both be com.uy, the unsafe direction for credentials. Refused as
stored domains: a single label (except `localhost`), a public suffix by itself (PUBLIC_SUFFIXES), an IP literal other
than a loopback one, a host ending in a number that is not an IP address, and anything malformed.

A URL *matches* a stored domain (`url_matches`) when its scheme is http or https, its authority holds no backslash and
no user name (`@`), and its host (IDNA ASCII) is the stored domain or ends with "." + the stored domain. An IP
address matches only itself. Anything else (javascript:, mailto:, file:, data:, no host) matches nothing.

`owners` ranks the owners of stored domains (vault entries, site profiles) by how specifically they match a URL:
www.bank.example matches an owner of bank.example; an owner of www.bank.example comes first.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Iterable, Mapping, TypeVar
from urllib.parse import urlsplit

from .independence import MULTI_LABEL_SUFFIXES

K = TypeVar("K")

SCHEMES = ("http", "https")                   # what a page a credential or a site profile is for is served over
SINGLE_LABEL_OK = frozenset({"localhost"})
# Public suffixes refused as stored domains: every multi-label suffix independence knows (country second levels,
# hosting suffixes such as github.io), plus any single label (a TLD). A suffix missing here is still refused when
# it has one label. A site under a missing two-label suffix (mybank.com.uy) fails safe: it is never widened to the
# suffix, so it matches only itself and its subdomains, never a sibling (evil.com.uy). The suffix itself typed as a
# stored domain (com.uy) would match every site under it: that is the one case this list must catch.
PUBLIC_SUFFIXES: frozenset[str] = MULTI_LABEL_SUFFIXES
_LABEL_RE = re.compile(r"(?!-)[a-z0-9_-]{1,63}(?<!-)")          # used with fullmatch
_NUMBER_RE = re.compile(r"(0x[0-9a-f]*|[0-9]+)")      # (fullmatch) a last label a browser reads as part of IPv4
# IDNA deviation characters: Python's idna codec (IDNA 2003) maps them away (straße.de -> strasse.de, another
# registered domain), while browsers (IDNA 2008 / UTS 46) keep them (xn--strae-oqa.de). Refused in a typed domain:
# the person gives the xn-- form the browser shows instead.
DEVIATIONS = frozenset("\u00df\u03c2\u200c\u200d")    # ß, final sigma, zero-width non-joiner and joiner


class SiteError(ValueError):
    """Not usable as a stored domain; the message names the value and why."""


def _ip(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        return ipaddress.ip_address(text)
    except ValueError:
        return None


def _ascii_host(host: str) -> str | None:
    """A host name as IDNA ASCII, lower case, at most one trailing dot removed; None when it cannot be encoded, holds
    an IDNA deviation character, or any label is not letters, digits, '-' and '_' (after encoding: a fullwidth
    backslash or a percent sign never survives as part of a host)."""
    host = host.strip().lower()
    if host.endswith("."):
        host = host[:-1]
    if not host:
        return None
    ip = _ip(host)
    if ip is not None:
        return ip.compressed
    if any(ch in DEVIATIONS for ch in host):
        return None
    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    return host if all(_LABEL_RE.fullmatch(label) for label in host.split(".")) else None


def host_of(url: str) -> str | None:
    """The host of an http(s) URL as stored domains are written, or None when the URL matches nothing: another
    scheme, a backslash or a user name in the authority, no host, a bad port."""
    try:
        parts = urlsplit(str(url or "").strip())
        if parts.scheme.lower() not in SCHEMES or "\\" in parts.netloc or "@" in parts.netloc:
            return None
        parts.port                                    # raises ValueError for a port that is not one
        return _ascii_host(parts.hostname or "")
    except ValueError:
        return None


def normalize_domain(value: str) -> str:
    """A domain as the vault and the site profiles keep it (see the module text). A URL is taken for its host;
    raises SiteError for anything that cannot be a stored domain."""
    text = str(value or "").strip()

    def bad(why: str) -> SiteError:
        return SiteError(f"{value!r} is not a domain for a site ({why}); for example: example.com or "
                         "login.example.com")
    if not text:
        raise bad("it is empty")
    if "\\" in text or "@" in text:
        raise bad("it holds a backslash or a user name")
    if any(ch in DEVIATIONS for ch in text):
        raise bad("it holds a character browsers and Python's IDNA read differently (such as \u00df); give the "
                  "xn-- form the browser's address bar shows")
    ip = _ip(text)
    if ip is None:
        if "://" in text:
            if urlsplit(text).scheme.lower() not in SCHEMES:
                raise bad("only http and https pages are matched")
            host = host_of(text)
        else:
            try:
                parts = urlsplit("//" + text)
                parts.port
                host = _ascii_host(parts.hostname or "")
            except ValueError:
                host = None
        if host is None:
            raise bad("it has no host name")
        ip = _ip(host)
    if ip is not None:
        if not ip.is_loopback:
            raise bad("an IP address other than a loopback one")
        return ip.compressed
    labels = host.split(".")
    if not all(_LABEL_RE.fullmatch(label) for label in labels):
        raise bad("a host name is labels of letters, digits and '-' separated by dots")
    if len(labels) == 1 and host not in SINGLE_LABEL_OK:
        raise bad("a single label is a top-level domain, not a site")
    if host in PUBLIC_SUFFIXES:
        raise bad("a public suffix: every site under it belongs to someone else")
    if _NUMBER_RE.fullmatch(labels[-1]):
        raise bad("it ends in a number but is not an IP address")
    return host


def host_matches(host: str | None, domain: str) -> bool:
    """A host (as host_of gives it) belongs to a stored domain: the same, or a subdomain of it. IPs: the same."""
    if not host or not domain:
        return False
    if host == domain:
        return True
    return _ip(domain) is None and _ip(host) is None and host.endswith("." + domain)


def url_matches(url: str, domain: str) -> bool:
    return host_matches(host_of(url), domain)


def overlap(a: str, b: str) -> bool:
    """Two stored domains share pages: one is the other or a subdomain of it."""
    return host_matches(a, b) or host_matches(b, a)


def owners(url: str, table: Mapping[K, Iterable[str]]) -> list[tuple[K, str]]:
    """The owners whose stored domains match the URL, each with its matching domain, most specific first (the
    longest domain); ties keep the table's order."""
    host = host_of(url)
    found: list[tuple[K, str]] = []
    for key, domains in table.items():
        best = max((d for d in domains if host_matches(host, d)), key=len, default=None)
        if best is not None:
            found.append((key, best))
    return sorted(found, key=lambda kd: -len(kd[1]))
