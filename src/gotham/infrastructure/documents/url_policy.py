"""Which URLs the document fetchers may open (SEC-2, D-72).

Filing and IR URLs come from queue messages, the CLI and SEC indexes, and are
fetched with ``requests``, curl and headless Chromium. Before any of them
connects, ``UrlPolicy.check`` requires:

* scheme ``https`` (nothing else, no leading spaces or option-like text);
* a host, and no credentials in the URL;
* every address the host resolves to is public (``ipaddress.is_global``):
  no private, loopback, link-local (cloud metadata), CGNAT, reserved or
  multicast ranges, IPv4-mapped IPv6 included;
* with ``DOCUMENT_FETCH_ALLOWED_HOSTS`` set, the host is sec.gov or one of
  those hosts or a subdomain of one. Unset (the default) allows any public
  host, since manual IR URLs come from many company domains.

The checked addresses are returned (``PinnedUrl``) so curl can connect to
exactly them (``--resolve``). Callers check every redirect hop again.
"""

from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from typing import Any, Callable, Sequence
from urllib.parse import urlsplit

SEC_HOSTS: tuple[str, ...] = ("sec.gov",)
ALLOWED_SCHEMES: frozenset[str] = frozenset({"https"})

__all__ = [
    "BlockedUrlError",
    "PinnedUrl",
    "UrlPolicy",
    "default_policy",
    "is_sec_url",
]


class BlockedUrlError(ValueError):
    """The URL may not be fetched; the message says why."""


def _host_matches(host: str, suffixes: Sequence[str]) -> bool:
    return any(host == s or host.endswith("." + s) for s in suffixes)


def is_sec_url(url: str) -> bool:
    """True when the URL's host is sec.gov or a subdomain (was a substring test)."""
    try:
        host = (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return False
    return bool(host) and _host_matches(host, SEC_HOSTS)


@dataclass(frozen=True)
class PinnedUrl:
    """A URL that passed the policy, with the addresses it was checked against."""

    url: str
    host: str
    port: int
    addresses: tuple[str, ...]

    def curl_resolve(self) -> list[str]:
        """``--resolve host:port:addr`` so curl cannot re-resolve elsewhere."""
        addr = self.addresses[0]
        if ":" in addr:
            addr = f"[{addr}]"
        return ["--resolve", f"{self.host}:{self.port}:{addr}"]


def _is_public(ip_text: str) -> bool:
    ip = ipaddress.ip_address(ip_text.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global) and not ip.is_multicast


@dataclass(frozen=True)
class UrlPolicy:
    allowed_hosts: tuple[str, ...] = ()
    resolver: Callable[..., Any] = socket.getaddrinfo

    def check(self, url: str) -> PinnedUrl:
        """Return the pinned URL or raise ``BlockedUrlError``."""
        try:
            parts = urlsplit(url)
            port = parts.port or 443
        except ValueError as exc:
            raise BlockedUrlError(f"unparsable URL {url!r}: {exc}") from exc
        if parts.scheme.lower() not in ALLOWED_SCHEMES or not url.lower().startswith(
            "https://"
        ):
            raise BlockedUrlError(f"scheme not allowed (https only): {url[:80]!r}")
        host = (parts.hostname or "").lower()
        if not host:
            raise BlockedUrlError(f"no host in URL {url[:80]!r}")
        if parts.username is not None or parts.password is not None:
            raise BlockedUrlError("credentials in URL are not allowed")
        if self.allowed_hosts and not _host_matches(
            host, SEC_HOSTS + tuple(self.allowed_hosts)
        ):
            raise BlockedUrlError(
                f"host {host!r} is not in DOCUMENT_FETCH_ALLOWED_HOSTS (allow list)"
            )
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:  # a literal address: check it as it is
            if not _is_public(host):
                raise BlockedUrlError(f"address {host} is not public")
            return PinnedUrl(url=url, host=host, port=port, addresses=(host,))
        try:
            infos = self.resolver(host, port, proto=socket.IPPROTO_TCP)
        except (OSError, UnicodeError) as exc:
            raise BlockedUrlError(f"cannot resolve {host!r}: {exc}") from exc
        addresses = tuple(dict.fromkeys(info[4][0] for info in infos))
        if not addresses:
            raise BlockedUrlError(f"cannot resolve {host!r}: no addresses")
        bad = [a for a in addresses if not _is_public(a)]
        if bad:
            raise BlockedUrlError(
                f"host {host!r} resolves to not public address {bad[0]}"
            )
        return PinnedUrl(url=url, host=host, port=port, addresses=addresses)


def default_policy() -> UrlPolicy:
    """The policy from settings (``DOCUMENT_FETCH_ALLOWED_HOSTS``), read per call."""
    from gotham.infrastructure.config import earnings as config

    return UrlPolicy(allowed_hosts=tuple(config.DOCUMENT_FETCH_ALLOWED_HOSTS))
