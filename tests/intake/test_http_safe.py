"""Tests for SSRF-safe HTTPS validation/fetching and XXE-safe XML parsing in lu_machinery.intake."""

from __future__ import annotations

import pytest

from lu_machinery.intake import http_safe


def _public_dns(_host: str, _port: int) -> list[str]:
    return ["93.184.216.34"]


@pytest.mark.parametrize(
    ("url", "expected_reason"),
    [
        ("http://feeds.feedburner.com/TheHackersNews", "non_https_scheme"),
        ("file:///etc/passwd", "non_https_scheme"),
        ("ftp://feeds.feedburner.com/file", "non_https_scheme"),
        ("https://" + "acct" + ":" + "pw" + "@feeds.feedburner.com/TheHackersNews", "credentials_in_url"),
        ("https://evil.example.com/feed.xml", "host_not_allowlisted"),
        ("https://169.254.169.254/latest/meta-data/", "ip_literal_disallowed"),
        ("https://127.0.0.1/api/orient", "ip_literal_disallowed"),
        ("https://[::1]/secret", "ip_literal_disallowed"),
        ("https://feeds.feedburner.com:8443/TheHackersNews", "non_standard_https_port"),
        ("https://feeds.feedburner.com/a\r\nInjected: 1", "invalid_url_chars"),
    ],
)
def test_validate_fetch_url_blocks_ssrf_and_unsafe_schemes(url: str, expected_reason: str) -> None:
    """Defect class: SSRF via non-HTTPS schemes, URL credentials, IP literals, non-443 ports, or off-allowlist hosts."""
    with pytest.raises(http_safe.UnsafeFetchError) as exc_info:
        http_safe.validate_fetch_url(url, dns_resolver=_public_dns)
    assert exc_info.value.reason == expected_reason


@pytest.mark.parametrize(
    "bad_ip",
    [
        "127.0.0.1",
        "10.0.0.5",
        "172.16.0.1",
        "192.168.1.10",
        "169.254.169.254",
        "0.0.0.0",
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:169.254.169.254",
    ],
)
def test_validate_fetch_url_blocks_dns_rebinding_to_non_public_ips(bad_ip: str) -> None:
    """Defect class: DNS rebinding from an allowlisted hostname to private, loopback, link-local, or metadata IPs."""
    with pytest.raises(http_safe.UnsafeFetchError) as exc_info:
        http_safe.validate_fetch_url(
            "https://feeds.feedburner.com/TheHackersNews",
            dns_resolver=lambda _h, _p: [bad_ip],
        )
    assert exc_info.value.reason == "non_public_ip_resolved"


def test_validate_fetch_url_accepts_allowlisted_public_https_host() -> None:
    """Defect class: false-positive rejection of valid allowlisted HTTPS feed URLs."""
    url, host, port, target, ips = http_safe.validate_fetch_url(
        "https://ubuntu.com/security/notices/rss.xml?page=1",
        dns_resolver=_public_dns,
    )
    assert url.startswith("https://ubuntu.com/")
    assert host == "ubuntu.com"
    assert port == 443
    assert target == "/security/notices/rss.xml?page=1"
    assert ips == ["93.184.216.34"]


class _FakeResp:
    def __init__(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._body = body
        self._offset = 0
        self._headers = headers or {}

    def getheader(self, name: str) -> str | None:
        return self._headers.get(name)

    def read(self, amt: int = -1) -> bytes:
        if self._offset >= len(self._body):
            return b""
        chunk = self._body[self._offset :] if amt < 0 else self._body[self._offset : self._offset + amt]
        self._offset += len(chunk)
        return chunk


class _FakeConn:
    def __init__(self, response: _FakeResp) -> None:
        self._response = response
        self.closed = False

    def request(self, _method: str, _target: str, headers: dict[str, str] | None = None) -> None:
        self.headers = headers or {}

    def getresponse(self) -> _FakeResp:
        return self._response

    def close(self) -> None:
        self.closed = True


def test_redirect_to_announcement_host_cannot_forward_github_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: adding trusted public RSS hosts leaks GitHub authorization on redirect."""
    first = _FakeConn(_FakeResp(302, headers={"Location": "https://www.cncf.io/announcements/feed/"}))
    second = _FakeConn(_FakeResp(200, body=b"ok"))
    connections = iter((first, second))
    monkeypatch.setattr(http_safe, "_connect_pinned_https", lambda *_a, **_kw: next(connections))
    assert http_safe.fetch_https_bytes(
        "https://api.github.com/releases", headers={"authorization": "test"}, dns_resolver=_public_dns,
    ) == b"ok"
    assert "authorization" in first.headers
    assert "authorization" not in second.headers
    with pytest.raises(http_safe.UnsafeFetchError, match="non_public_ip_resolved"):
        http_safe.validate_fetch_url("https://training.linuxfoundation.org/feed/", dns_resolver=lambda *_: ["127.0.0.1"])


def test_fetch_https_bytes_rejects_unsafe_redirect_and_oversized_response(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: SSRF via open redirect to private/off-allowlist target or memory exhaustion from oversized feeds."""
    # 1. Redirect to metadata IP must fail closed.
    redirect_conn = _FakeConn(_FakeResp(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"}))
    monkeypatch.setattr(http_safe, "_connect_pinned_https", lambda *_a, **_kw: redirect_conn)
    with pytest.raises(http_safe.UnsafeFetchError) as exc_info:
        http_safe.fetch_https_bytes(
            "https://feeds.feedburner.com/TheHackersNews",
            dns_resolver=_public_dns,
            max_bytes=1024,
        )
    assert exc_info.value.reason == "non_https_scheme"
    assert redirect_conn.closed

    # 2. Oversized payload beyond max_bytes must fail closed.
    big_conn = _FakeConn(_FakeResp(200, body=b"A" * 2048))
    monkeypatch.setattr(http_safe, "_connect_pinned_https", lambda *_a, **_kw: big_conn)
    with pytest.raises(http_safe.UnsafeFetchError) as exc_big:
        http_safe.fetch_https_bytes(
            "https://feeds.feedburner.com/TheHackersNews",
            dns_resolver=_public_dns,
            max_bytes=512,
        )
    assert exc_big.value.reason == "response_too_large"
    assert big_conn.closed


@pytest.mark.parametrize(
    "payload",
    [
        b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><rss>&xxe;</rss>',
        b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;">]><rss>&lol2;</rss>',
        b'<?xml version="1.0"?><?xml-stylesheet type="text/xsl" href="https://evil.example/x.xsl"?><rss/>',
        b"<rss>\x00</rss>",
    ],
)
def test_parse_xml_safe_rejects_xxe_dtd_and_entity_expansion(payload: bytes) -> None:
    """Defect class: XXE file disclosure or billion-laughs entity expansion when parsing untrusted RSS XML."""
    with pytest.raises(http_safe.UnsafeXmlError):
        http_safe.parse_xml_safe(payload)


def test_parse_xml_safe_parses_clean_rss_and_enforces_depth_limit() -> None:
    """Defect class: valid RSS feeds rejected or deeply nested XML causing recursion exhaustion."""
    clean = b"<rss><channel><item><title>Python flaw</title><link>https://thehackernews.com/a</link></item></channel></rss>"
    root = http_safe.parse_xml_safe(clean)
    items = root.find_all("item")
    assert len(items) == 1
    title = items[0].find_child("title")
    assert title is not None and title.text == "Python flaw"

    deep = (b"<a>" * 40) + (b"</a>" * 40)
    with pytest.raises(http_safe.UnsafeXmlError) as exc_depth:
        http_safe.parse_xml_safe(deep, max_depth=16)
    assert exc_depth.value.reason == "xml_depth_exceeded"
