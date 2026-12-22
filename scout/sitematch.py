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
# it has one label; a missing two-label one (com.uy) is accepted as typed and matches only itself and its
# subdomains, never a sibling, so it fails safe.
PUBLIC_SUFFIXES: frozenset[str] = MULTI_LABEL_SUFFIXES
_LABEL_RE = re.compile(r"^(?!-)[a-z0-9_-]{1,63}(?<!-)$")
_NUMBER_RE = re.compile(r"^(0x[0-9a-f]*|[0-9]+)$")      # a last label a browser reads as part of an IPv4 address


class SiteError(ValueError):
    """Not usable as a stored domain; the message names the value and why."""


def _ip(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(text.strip("[]"))
    except ValueError:
        return None


def _ascii_host(host: str) -> str | None:
    """A host name as IDNA ASCII, lower case, no trailing dot; None when it cannot be encoded."""
    host = host.strip().lower().rstrip(".")
    if not host:
        return None
    ip = _ip(host)
    if ip is not None:
        return ip.compressed
    try:
        return host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None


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
    if not all(_LABEL_RE.match(label) for label in labels):
        raise bad("a host name is labels of letters, digits and '-' separated by dots")
    if len(labels) == 1 and host not in SINGLE_LABEL_OK:
        raise bad("a single label is a top-level domain, not a site")
    if host in PUBLIC_SUFFIXES:
        raise bad("a public suffix: every site under it belongs to someone else")
    if _NUMBER_RE.match(labels[-1]):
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
