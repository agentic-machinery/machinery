"""Route-wide OPSEC sanitizer for leaked absolute filesystem paths.

The scanner in ``opsec_scan`` is the detector of record.  This module is the
rewriter: it replaces filesystem-root tokens the scanner would report with an
opaque placeholder so Monitor JSON and textual API responses cannot echo host paths.

It is intentionally narrower than the scanner.  Host ids, loopback dashboard
URLs, and other non-path findings stay the emitters' responsibility.  The
rewriter exists so a pass-through or a still-open field-shape burn-down cannot
re-emit an absolute path that the scanner already knows how to name.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Iterable, Mapping
from functools import partial
from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from lu_machinery.api.opsec_scan import BOUNDED_FILESYSTEM_ROOTS, scan_text
from lu_machinery.common import json_depth

REDACTED_ABSOLUTE_PATH = "[redacted-path]"
# Bound the copy made by middleware, including streams without Content-Length.
MAX_SANITIZED_RESPONSE_BYTES = 16 * 1024 * 1024
_BOUNDED_ROOT_BYTES: tuple[bytes, ...] = tuple(root.encode("utf-8") for root in BOUNDED_FILESYSTEM_ROOTS)


def _raw_may_contain_root(raw: bytes) -> bool:
    """Fast exact pre-screen: False proves no JSON string in ``raw`` can trigger ``sanitize_text``.

    ``sanitize_text`` only rewrites when ``%`` or a token from ``BOUNDED_FILESYSTEM_ROOTS``
    (all POSIX ``/...`` roots, no backslashes) appears in the decoded string. In UTF-8 JSON
    bytes, none of those ASCII tokens can appear after decoding unless the raw bytes contain
    ``%``, a JSON escape that can emit ``/`` or an arbitrary codepoint (``\\u``, ``\\/``),
    or a literal root byte sequence.
    """
    if b"%" in raw or b"\\u" in raw or b"\\/" in raw:
        return True
    return any(root in raw for root in _BOUNDED_ROOT_BYTES)


def _may_hold_root(text: str) -> bool:
    # A URI component can percent-encode the slash or any letter in a root.
    return "%" in text or any(root in text for root in BOUNDED_FILESYSTEM_ROOTS)


def _root_spans(text: str) -> list[tuple[int, int]]:
    """The ordered places of ``text`` that must go."""
    spans: list[tuple[int, int]] = []
    position = 0
    for finding in scan_text(text):
        if finding.kind == "filesystem-root":
            # Selected findings are disjoint; an overlap would be covered whole.
            if finding.start >= position:
                spans.append((finding.start, finding.end))
            elif finding.end > position:
                spans[-1] = (spans[-1][0], finding.end)
            position = max(position, finding.end)
    return spans


def _without(text: str, spans: Iterable[tuple[int, int]]) -> str:
    # One pass over the ordered spans: k findings copy the text once, not k times.
    parts: list[str] = []
    position = 0
    for start, end in spans:
        parts += (text[position:start], REDACTED_ABSOLUTE_PATH)
        position = end
    return "".join((*parts, text[position:]))


def sanitize_text(text: str) -> str:
    """Replace leaked absolute filesystem-root tokens in one string."""
    if not _may_hold_root(text):
        return text
    spans = _root_spans(text)
    return _without(text, spans) if spans else text


KnownSpans = dict[bytes, tuple[tuple[int, int], ...]]
_MAX_KNOWN = 65_536  # not-a-parameter: fingerprints kept in memory, some 100 bytes each


def _sanitize_known(text: str, *, known: KnownSpans) -> str:
    """:func:`sanitize_text`, scanning a text once. The rules are code, so its answer holds while the process lives."""
    if not _may_hold_root(text):
        return text
    key = hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest()
    spans = known.get(key)
    if spans is None:
        spans = tuple(_root_spans(text))
        if len(known) >= _MAX_KNOWN:
            known.clear()
        known[key] = spans
    return _without(text, spans) if spans else text


def sanitize_document(value: Any, *, known: KnownSpans | None = None) -> Any:
    """Redact paths, scanning each distinct string once per response.

    Projection items and attention rows repeat the same metadata thousands of
    times. Keep this memo local: no public/private data or scanner result can
    survive into another request.

    A collector that builds the same large document again and again can pass
    ``known``. It keeps fingerprints of texts and the places to redact, never a text.
    """
    return _sanitize_document(value, {}, sanitize_text if known is None else partial(_sanitize_known, known=known))


def _sanitize_document(value: Any, scanned: dict[str, str], sanitize: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        if value not in scanned:
            scanned[value] = sanitize(value)
        sanitized = scanned[value]
        # Preserve unchanged object identity, including equal distinct strings.
        return value if sanitized == value else sanitized
    if isinstance(value, Mapping):
        changed = False
        rewritten: dict[Any, Any] = {}
        for key, child in value.items():
            sanitized = _sanitize_document(child, scanned, sanitize)
            rewritten[key] = sanitized
            if sanitized is not child:
                changed = True
        return rewritten if changed else value
    if isinstance(value, list):
        rewritten_list = [_sanitize_document(child, scanned, sanitize) for child in value]
        if any(left is not right for left, right in zip(rewritten_list, value, strict=True)):
            return rewritten_list
        return value
    if isinstance(value, tuple):
        rewritten_tuple = tuple(_sanitize_document(child, scanned, sanitize) for child in value)
        if any(left is not right for left, right in zip(rewritten_tuple, value, strict=True)):
            return rewritten_tuple
        return value
    return value


async def _read_response_body(response: Response) -> bytes | None:
    raw = getattr(response, "body", None)
    if raw is not None:
        return bytes(raw) if len(raw) <= MAX_SANITIZED_RESPONSE_BYTES else None
    iterator = getattr(response, "body_iterator", None)
    if iterator is None:
        return b""
    body = bytearray()
    async for chunk in iterator:
        if isinstance(chunk, str):
            chunk = chunk.encode(response.charset)
        if len(body) + len(chunk) > MAX_SANITIZED_RESPONSE_BYTES:
            return None
        body.extend(chunk)
    return bytes(body)


def _sanitize_body(raw: bytes, *, json_content: bool, file_bytes: bool, prevalidated_json: bool = False) -> bytes:
    if json_content:
        if prevalidated_json and not _raw_may_contain_root(raw):
            raw.decode("utf-8")
            return raw
        try:
            payload = json_depth.loads(raw, max_depth=512)
        except (json.JSONDecodeError, UnicodeDecodeError):
            if not file_bytes:
                raise
        else:
            if not _raw_may_contain_root(raw):
                return raw
            sanitized = sanitize_document(payload)
            return raw if sanitized is payload else bytes(JSONResponse(sanitized).body)

    # Malformed artifacts may contain non-UTF-8 bytes. Preserve them around
    # any text that must be redacted.
    errors = "surrogateescape" if file_bytes else "strict"
    text = raw.decode("utf-8", errors=errors)
    safe_text = sanitize_text(text)
    return raw if safe_text == text else safe_text.encode("utf-8", errors=errors)


async def opsec_path_sanitizer_middleware(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    """Bound and sanitize JSON and text, including files, before sending them."""
    api = request.url.path.startswith("/api/")
    # FileResponse must send the bytes through this middleware for inspection.
    if "http.response.pathsend" in request.scope.get("extensions", {}):
        request.scope["extensions"] = dict(request.scope["extensions"])
        del request.scope["extensions"]["http.response.pathsend"]
    if not api and request.method == "GET":
        # A slice can omit the part of a path that identifies it as sensitive.
        # Serve whole files so the sanitizer can inspect the complete body.
        request.scope["headers"] = [
            (key, value) for key, value in request.scope["headers"] if key not in {b"range", b"if-range"}
        ]

    response = await call_next(request)
    content_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    json_content = content_type == "application/json" or content_type.endswith("+json")
    inspect_body = (
        json_content
        or content_type.startswith("text/")
        or content_type.endswith("+xml")
        or content_type in {"application/xml", "application/javascript", "application/ecmascript",
                            "application/yaml", "application/x-yaml"}
    )
    if content_type == "multipart/byteranges" or (response.status_code == 206 and inspect_body):
        return JSONResponse({"detail": "unsupported representation for response sanitization"}, status_code=502)
    if not inspect_body or request.method == "HEAD" or response.status_code in (204, 304):
        return response

    if response.headers.get("content-encoding", "identity").lower() != "identity":
        return JSONResponse({"detail": "unsupported representation for response sanitization"}, status_code=502)
    raw = await _read_response_body(response)
    if raw is None:
        return JSONResponse({"detail": "response exceeds sanitization limit"}, status_code=502)
    body = raw
    if raw:
        prevalidated = json_content and api and bool(getattr(request.state, "snapshot_json_prevalidated", False))
        try:
            if prevalidated and not _raw_may_contain_root(raw):
                raw.decode("utf-8")
                body = raw
            else:
                body = await run_in_threadpool(
                    _sanitize_body,
                    raw,
                    json_content=json_content,
                    file_bytes=not api,
                    prevalidated_json=prevalidated,
                )
        except (ValueError, RecursionError):
            return JSONResponse({"detail": "invalid response for sanitization"}, status_code=502)

    rebuilt = Response(body, status_code=response.status_code, background=response.background)
    if body is raw:
        rebuilt.raw_headers = list(response.raw_headers)
    else:
        invalidated = {b"content-length", b"etag", b"digest", b"content-digest", b"content-md5", b"accept-ranges"}
        rebuilt.raw_headers.extend((key, value) for key, value in response.raw_headers if key not in invalidated)
    return rebuilt
