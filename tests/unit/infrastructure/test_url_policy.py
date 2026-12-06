"""SEC-2 (D-72): which URLs the document fetchers may open.

https only; the host must resolve to public addresses only (no private,
loopback, link-local, reserved or multicast); with
``DOCUMENT_FETCH_ALLOWED_HOSTS`` set, only sec.gov and those hosts (and
their subdomains). ``is_sec_url`` parses the host instead of a substring test.
"""

from __future__ import annotations

import socket

import pytest

from gotham.infrastructure.documents import url_policy as up


def _resolver(table):
    def resolve(host, port, *a, **k):
        if host not in table:
            raise socket.gaierror("no such host")
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, 1, 6, "", (ip, port))
            for ip in table[host]
        ]

    return resolve


PUBLIC = {
    "www.sec.gov": ["23.33.96.92"],
    "investor.acme.com": ["93.184.216.34"],
    "cdn.acme.com": ["2606:4700::6810:84e5"],
    "mixed.example": ["93.184.216.34", "10.0.0.5"],
    "internal.example": ["192.168.1.10"],
    "meta.example": ["169.254.169.254"],
    "loop.example": ["127.0.0.1"],
    "v6loop.example": ["::1"],
    "cgnat.example": ["100.64.0.1"],
    "mapped.example": ["::ffff:10.0.0.1"],
}


@pytest.fixture
def policy():
    return up.UrlPolicy(allowed_hosts=(), resolver=_resolver(PUBLIC))


@pytest.mark.parametrize(
    "url",
    [
        "https://www.sec.gov/Archives/edgar/data/1/0001/ex99.htm",
        "https://investor.acme.com/q1.pdf",
        "https://cdn.acme.com:8443/q1.pdf",
        "HTTPS://Investor.Acme.com/q1.pdf",
    ],
)
def test_public_https_is_allowed(policy, url):
    pinned = policy.check(url)
    assert pinned.host == url.split("/")[2].split(":")[0].lower()
    assert pinned.addresses


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("http://investor.acme.com/q1.pdf", "scheme"),
        ("file:///etc/passwd", "scheme"),
        ("ftp://investor.acme.com/x", "scheme"),
        ("gopher://investor.acme.com/x", "scheme"),
        ("https:///nohost", "host"),
        ("https://user:pw@investor.acme.com/x", "credentials"),
        ("https://internal.example/x", "not public"),
        ("https://mixed.example/x", "not public"),
        ("https://meta.example/latest/meta-data", "not public"),
        ("https://loop.example/x", "not public"),
        ("https://v6loop.example/x", "not public"),
        ("https://cgnat.example/x", "not public"),
        ("https://mapped.example/x", "not public"),
        ("https://127.0.0.1/x", "not public"),
        ("https://[::1]/x", "not public"),
        ("https://10.1.2.3/x", "not public"),
        ("https://unknown.example/x", "resolve"),
        (" https://investor.acme.com/x", "scheme"),
        ("-K/etc/passwd", "scheme"),
    ],
)
def test_blocked(policy, url, reason):
    with pytest.raises(up.BlockedUrlError, match=reason):
        policy.check(url)


def test_allowlist_limits_hosts_but_always_keeps_sec():
    p = up.UrlPolicy(
        allowed_hosts=("acme.com",),
        resolver=_resolver({**PUBLIC, "evil.example": ["93.184.216.35"]}),
    )
    assert p.check("https://investor.acme.com/x").host == "investor.acme.com"
    assert p.check("https://www.sec.gov/x").host == "www.sec.gov"
    with pytest.raises(up.BlockedUrlError, match="allow"):
        p.check("https://evil.example/x")
    with pytest.raises(up.BlockedUrlError, match="allow"):
        p.check("https://notacme.com.evil.example/x")


@pytest.mark.parametrize(
    ("url", "is_sec"),
    [
        ("https://www.sec.gov/x", True),
        ("https://sec.gov/x", True),
        ("https://efts.sec.gov/x", True),
        ("https://evil.example/?sec.gov", False),
        ("https://sec.gov.evil.example/x", False),
        ("https://notsec.gov/x", False),
        ("", False),
    ],
)
def test_is_sec_url_parses_the_host(url, is_sec):
    assert up.is_sec_url(url) is is_sec


def test_pinned_curl_resolve_args(policy):
    pinned = policy.check("https://investor.acme.com/q1.pdf")
    assert pinned.curl_resolve() == ["--resolve", "investor.acme.com:443:93.184.216.34"]
    v6 = policy.check("https://cdn.acme.com:8443/q1.pdf")
    assert v6.curl_resolve() == [
        "--resolve",
        "cdn.acme.com:8443:[2606:4700::6810:84e5]",
    ]


def test_default_policy_reads_settings(monkeypatch):
    from gotham.infrastructure.config import earnings as cfg

    monkeypatch.setattr(cfg, "DOCUMENT_FETCH_ALLOWED_HOSTS", ("acme.com",))
    assert up.default_policy().allowed_hosts == ("acme.com",)
