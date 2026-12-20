"""SSRF-safe HTTPS fetcher, XXE-safe pure-Python XML parser, and validated subprocess runner."""

from __future__ import annotations

import http.client
import ipaddress
import os
import re
import shutil
import socket
import ssl
import subprocess
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit

DEFAULT_TIMEOUT_S = 15.0
MAX_TIMEOUT_S = 30.0
DEFAULT_MAX_BYTES = 2 * 1024 * 1024
HARD_MAX_BYTES = 10 * 1024 * 1024
MAX_REDIRECTS = 3
_USER_AGENT = "lu-machinery-daily-intake/1"

DEFAULT_ALLOWED_HOSTS: frozenset[str] = frozenset(
    {
        "feeds.feedburner.com",
        "thehackernews.com",
        "ubuntu.com",
        "api.github.com",
        "raw.githubusercontent.com",
        "antigravity-cli-auto-updater-974169037036.us-central1.run.app",
        "registry.npmjs.org",
        "api.osv.dev",
        "www.cisa.gov",
        "dl.k8s.io",
        "cdn.dl.k8s.io",
        "kubernetes.io",
        "www.cncf.io",
        "training.linuxfoundation.org",
        "docs.linuxfoundation.org",
    }
)

_DISALLOWED_XML_TOKENS_RE = re.compile(
    rb"<!\s*(?:DOCTYPE|ENTITY|ELEMENT|ATTLIST|NOTATION)\b|<\?\s*xml-stylesheet\b",
    re.IGNORECASE,
)
_XML_TAG_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9._:-]*")
_XML_ATTR_RE = re.compile(r"([A-Za-z_][A-Za-z0-9._:-]*)\s*=\s*(?:\"([^\"]*)\"|'([^']*)')")
_XML_ENTITY_RE = re.compile(r"&(lt|gt|amp|quot|apos|#(\d+)|#x([0-9A-Fa-f]+));")
_PREDEFINED_ENTITIES: dict[str, str] = {
    "lt": "<",
    "gt": ">",
    "amp": "&",
    "quot": '"',
    "apos": "'",
}

DnsResolver = Callable[[str, int], list[str]]
HttpBytesFetcher = Callable[[str, Mapping[str, str] | None, float, int], bytes]


class UnsafeFetchError(RuntimeError):
    """Raised when a URL, redirect, resolved address, or HTTP response violates security bounds."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class UnsafeXmlError(ValueError):
    """Raised when XML input contains DTD/entity declarations or malformed structure."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _is_public_ip(raw_ip: str) -> bool:
    """Return True only when raw_ip is a globally routable public IP address."""
    try:
        addr = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if not bool(getattr(addr, "is_global", False)):
        return False
    disallowed_flags = (
        "is_private",
        "is_loopback",
        "is_link_local",
        "is_multicast",
        "is_reserved",
        "is_unspecified",
    )
    return not any(bool(getattr(addr, flag, False)) for flag in disallowed_flags)


def _default_dns_resolver(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UnsafeFetchError("dns_resolution_failed", type(exc).__name__) from None
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and isinstance(sockaddr[0], str) and sockaddr[0] not in ips:
            ips.append(sockaddr[0])
    if not ips:
        raise UnsafeFetchError("dns_resolution_empty")
    return ips


def validate_fetch_url(
    url: str,
    *,
    allowed_hosts: Collection[str] = DEFAULT_ALLOWED_HOSTS,
    dns_resolver: DnsResolver | None = None,
) -> tuple[str, str, int, str, list[str]]:
    """Validate an external feed URL against HTTPS-only, allowlist, and public-IP rules.

    Returns ``(normalized_url, host, port, request_target, resolved_public_ips)``.
    """
    if not isinstance(url, str) or not url or url != url.strip() or len(url) > 2048:
        raise UnsafeFetchError("invalid_url")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in url):
        raise UnsafeFetchError("invalid_url_chars")
    try:
        parsed = urlsplit(url)
        port = parsed.port or 443
    except ValueError:
        raise UnsafeFetchError("invalid_url_parse") from None
    if parsed.scheme.lower() != "https":
        raise UnsafeFetchError("non_https_scheme", parsed.scheme.lower() or "missing")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeFetchError("credentials_in_url")
    if not parsed.hostname:
        raise UnsafeFetchError("missing_hostname")
    if port != 443:
        raise UnsafeFetchError("non_standard_https_port", str(port))

    host = parsed.hostname.lower().rstrip(".")
    # Reject raw IP literals unconditionally (feeds must use allowlisted public DNS hosts).
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise UnsafeFetchError("ip_literal_disallowed", host)

    allowed_set = {h.lower().rstrip(".") for h in allowed_hosts}
    if host not in allowed_set:
        raise UnsafeFetchError("host_not_allowlisted", host)

    resolver = dns_resolver or _default_dns_resolver
    resolved_ips = resolver(host, port)
    if not resolved_ips:
        raise UnsafeFetchError("dns_resolution_empty", host)
    for ip_str in resolved_ips:
        if not _is_public_ip(ip_str):
            raise UnsafeFetchError("non_public_ip_resolved", ip_str)

    path = parsed.path or "/"
    target = f"{path}?{parsed.query}" if parsed.query else path
    return url, host, port, target, resolved_ips


def _connect_pinned_https(
    host: str,
    port: int,
    resolved_ip: str,
    *,
    timeout: float,
) -> http.client.HTTPSConnection:
    """Open an HTTPSConnection pinned to a validated public IP with TLS SNI/cert verification for host."""
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2

    class _PinnedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self) -> None:
            raw_sock = socket.create_connection((resolved_ip, self.port), self.timeout)
            try:
                self.sock = ssl_ctx.wrap_socket(raw_sock, server_hostname=host)
            except Exception:
                raw_sock.close()
                raise

    return _PinnedHTTPSConnection(host, port, timeout=timeout, context=ssl_ctx)


def fetch_https_bytes(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    max_bytes: int = DEFAULT_MAX_BYTES,
    allowed_hosts: Collection[str] = DEFAULT_ALLOWED_HOSTS,
    dns_resolver: DnsResolver | None = None,
    max_redirects: int = MAX_REDIRECTS,
) -> bytes:
    """Fetch HTTPS bytes from an allowlisted public host with redirect, timeout, and size bounds."""
    if not (0.5 <= timeout <= MAX_TIMEOUT_S):
        raise UnsafeFetchError("invalid_timeout")
    if not (1 <= max_bytes <= HARD_MAX_BYTES):
        raise UnsafeFetchError("invalid_max_bytes")

    req_headers: dict[str, str] = {"User-Agent": _USER_AGENT, "Accept": "*/*"}
    if headers:
        for k, v in headers.items():
            if any(ch in k or ch in v for ch in ("\r", "\n", "\x00")):
                raise UnsafeFetchError("invalid_header")
            req_headers[k] = v

    current_url = url
    for _ in range(max_redirects + 1):
        _, host, port, target, resolved_ips = validate_fetch_url(
            current_url,
            allowed_hosts=allowed_hosts,
            dns_resolver=dns_resolver,
        )
        conn = _connect_pinned_https(host, port, resolved_ips[0], timeout=timeout)
        try:
            conn.request("GET", target, headers=req_headers)
            resp = conn.getresponse()
            status = resp.status
            if status in (301, 302, 303, 307, 308):
                location = resp.getheader("Location")
                resp.read(1024)
                if not location:
                    raise UnsafeFetchError("redirect_missing_location")
                next_url = urljoin(current_url, location.strip())
                _, next_host, *_ = validate_fetch_url(next_url, allowed_hosts=allowed_hosts, dns_resolver=dns_resolver)
                if next_host != host:
                    req_headers = {k: v for k, v in req_headers.items() if k.lower() != "authorization"}
                current_url = next_url
                continue
            if status != 200:
                raise UnsafeFetchError(f"http_{status}")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(min(65536, max_bytes - total + 1))
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise UnsafeFetchError("response_too_large")
                chunks.append(chunk)
            return b"".join(chunks)
        except UnsafeFetchError:
            raise
        except TimeoutError:
            raise UnsafeFetchError("timeout") from None
        except (http.client.HTTPException, ssl.SSLError, OSError) as exc:
            raise UnsafeFetchError("network_error", type(exc).__name__) from None
        finally:
            conn.close()

    raise UnsafeFetchError("too_many_redirects")


def resolve_safe_executable(raw: str | None) -> str | None:
    """Resolve an executable name or path safely without allowing control characters."""
    if not raw or not raw.strip() or raw != raw.strip():
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return None
    resolved = shutil.which(raw)
    if not resolved:
        return None
    candidate = Path(resolved)
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        return None
    return str(candidate)


def run_checked_command(
    executable: str,
    args: Sequence[str],
    *,
    input_text: str | None = None,
    timeout: float = 15.0,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one validated executable with shell=False and explicit argument list."""
    resolved = resolve_safe_executable(executable)
    if resolved is None:
        raise FileNotFoundError(f"unresolvable executable: {executable!r}")
    argv = [resolved]
    for item in args:
        if not isinstance(item, str) or "\x00" in item:
            raise ValueError("subprocess argument contains null byte or non-string")
        argv.append(item)
    env_dict: dict[str, str] | None = None
    if env is not None:
        env_dict = {}
        for key, value in env.items():
            if not isinstance(key, str) or not isinstance(value, str) or "\x00" in key or "\x00" in value:
                raise ValueError("subprocess env contains null byte or non-string")
            env_dict[key] = value
    # Validated executable resolved via resolve_safe_executable; shell=False; bounded timeout.
    return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        argv,
        input=input_text,
        stdin=None if input_text is not None else subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=str(cwd) if cwd is not None else None,
        env=env_dict,
        check=False,
    )


def _unescape_xml_entities(text: str) -> str:
    """Decode only the 5 predefined XML entities and numeric character references (no custom entities)."""

    def _replace(match: re.Match[str]) -> str:
        full = match.group(1)
        if full in _PREDEFINED_ENTITIES:
            return _PREDEFINED_ENTITIES[full]
        dec = match.group(2)
        hex_val = match.group(3)
        try:
            code = int(dec, 10) if dec is not None else int(hex_val, 16)
            if 0x20 <= code <= 0x10FFFF or code in (0x09, 0x0A, 0x0D):
                return chr(code)
        except ValueError:
            pass
        return ""

    return _XML_ENTITY_RE.sub(_replace, text)


@dataclass
class XmlNode:
    """Lightweight XXE-safe XML node constructed by the strict pure-Python parser."""

    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    text_parts: list[str] = field(default_factory=list)
    children: list[XmlNode] = field(default_factory=list)

    @property
    def local_name(self) -> str:
        return self.tag.rsplit("}", 1)[-1].rsplit(":", 1)[-1]

    @property
    def text(self) -> str:
        return "".join(self.text_parts).strip()

    def find_child(self, local_name: str) -> XmlNode | None:
        target = local_name.lower()
        for child in self.children:
            if child.local_name.lower() == target:
                return child
        return None

    def find_all(self, local_name: str) -> list[XmlNode]:
        target = local_name.lower()
        found: list[XmlNode] = []

        def _walk(node: XmlNode) -> None:
            for child in node.children:
                if child.local_name.lower() == target:
                    found.append(child)
                _walk(child)

        _walk(self)
        return found


def parse_xml_safe(raw: bytes, *, max_bytes: int = DEFAULT_MAX_BYTES, max_depth: int = 32) -> XmlNode:
    """Parse RSS/Atom XML safely without DTD/entity expansion or external entity loaders."""
    if not isinstance(raw, (bytes, bytearray)):
        raise UnsafeXmlError("xml_must_be_bytes")
    if not raw:
        raise UnsafeXmlError("empty_xml")
    if len(raw) > max_bytes:
        raise UnsafeXmlError("xml_too_large")
    if b"\x00" in raw:
        raise UnsafeXmlError("xml_null_byte")
    if _DISALLOWED_XML_TOKENS_RE.search(raw):
        raise UnsafeXmlError("dtd_or_entity_disallowed")

    try:
        text = bytes(raw).decode("utf-8")
    except UnicodeDecodeError:
        try:
            text = bytes(raw).decode("latin-1")
        except UnicodeDecodeError:
            raise UnsafeXmlError("invalid_encoding") from None
    if text.startswith("\ufeff"):
        text = text[1:]

    stack: list[XmlNode] = []
    roots: list[XmlNode] = []
    pos = 0
    length = len(text)

    while pos < length:
        if text[pos] != "<":
            next_lt = text.find("<", pos)
            end_pos = length if next_lt == -1 else next_lt
            chunk = text[pos:end_pos]
            pos = end_pos
            if stack:
                stack[-1].text_parts.append(_unescape_xml_entities(chunk))
            elif chunk.strip():
                raise UnsafeXmlError("unexpected_text_outside_root")
            continue

        if text.startswith("<![CDATA[", pos):
            end_cd = text.find("]]>", pos + 9)
            if end_cd == -1:
                raise UnsafeXmlError("unclosed_cdata")
            if stack:
                stack[-1].text_parts.append(text[pos + 9 : end_cd])
            pos = end_cd + 3
            continue

        if text.startswith("<!--", pos):
            end_cm = text.find("-->", pos + 4)
            if end_cm == -1:
                raise UnsafeXmlError("unclosed_comment")
            pos = end_cm + 3
            continue

        if text.startswith("<?", pos):
            end_pi = text.find("?>", pos + 2)
            if end_pi == -1:
                raise UnsafeXmlError("unclosed_pi")
            pos = end_pi + 2
            continue

        # Linear-time scan for closing '>' outside single/double quotes (ReDoS-free).
        quote_ch = ""
        cursor = pos + 1
        while cursor < length:
            ch = text[cursor]
            if quote_ch:
                if ch == quote_ch:
                    quote_ch = ""
            elif ch in ('"', "'"):
                quote_ch = ch
            elif ch == ">":
                break
            elif ch == "<":
                raise UnsafeXmlError("malformed_xml")
            cursor += 1
        if cursor >= length or text[cursor] != ">":
            raise UnsafeXmlError("malformed_xml")

        inner = text[pos + 1 : cursor].strip()
        pos = cursor + 1
        if not inner:
            raise UnsafeXmlError("malformed_xml")

        is_closing = inner.startswith("/")
        if is_closing:
            tag = inner[1:].strip()
            if not _XML_TAG_NAME_RE.fullmatch(tag):
                raise UnsafeXmlError("malformed_xml")
            if not stack or stack[-1].tag != tag:
                raise UnsafeXmlError("mismatched_closing_tag")
            stack.pop()
            continue

        is_selfclose = inner.endswith("/")
        if is_selfclose:
            inner = inner[:-1].rstrip()

        tag_match = _XML_TAG_NAME_RE.match(inner)
        if tag_match is None:
            raise UnsafeXmlError("malformed_xml")
        tag = tag_match.group(0)
        attr_text = inner[tag_match.end() :]

        if len(stack) >= max_depth:
            raise UnsafeXmlError("xml_depth_exceeded")

        attrs: dict[str, str] = {}
        for attr_match in _XML_ATTR_RE.finditer(attr_text):
            k = attr_match.group(1)
            v = attr_match.group(2) if attr_match.group(2) is not None else (attr_match.group(3) or "")
            attrs[k] = _unescape_xml_entities(v)

        node = XmlNode(tag=tag, attrs=attrs)
        if stack:
            stack[-1].children.append(node)
        else:
            if roots:
                raise UnsafeXmlError("multiple_root_elements")
            roots.append(node)
        if not is_selfclose:
            stack.append(node)

    if stack:
        raise UnsafeXmlError("unclosed_xml_tag")
    if not roots:
        raise UnsafeXmlError("missing_root_element")
    return roots[0]
