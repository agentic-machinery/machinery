"""The host-side Gemini API relay of one read-only OpenCode run (#3162).

A read-only run holds no Gemini key. Its OpenCode sends plain-HTTP requests for :data:`BASE_URL`, a name that never
resolves, to the sandbox's egress proxy. This host process admits exactly one method, model and path, adds the
account's key, sends the request to Google over TLS and streams the answer back. It also reads the served model
version from Google's own answer, outside the sandbox, where the run cannot forge it.

The evidence holds counts, HTTP statuses and model versions: never a request, an answer or the key.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import io
import re
import ssl
from collections.abc import AsyncIterator
from pathlib import Path

from lu_machinery.common import json_depth
from lu_machinery.dispatcher.agy_sandbox import MonitorReadEgress, _HeaderReplay
from lu_machinery.dispatcher.providers.opencode import GEMINI_MODEL_ID as MODEL_ID

UPSTREAM_HOST = "generativelanguage.googleapis.com"
RELAY_HOST = "gemini-api.invalid"  # RFC 6761: never resolves, so a request that misses the relay goes nowhere
BASE_URL = f"http://{RELAY_HOST}/v1beta"
PLACEHOLDER_KEY = "host-relay"
_TARGET = f"/v1beta/models/{MODEL_ID}:streamGenerateContent?alt=sse"
_REQUEST_LINE = f"POST http://{RELAY_HOST}{_TARGET} HTTP/1.1"
# Google names the model itself or its numbered stable revision ("gemini-2.5-flash-002").
_SERVED_MODEL = re.compile(rf"{re.escape(MODEL_ID)}(?:-[0-9]{{3}})?")
_VERSION_TEXT = re.compile(r"[A-Za-z0-9._-]{1,80}")
_MAX_REQUEST_BYTES = 32 * 1024 * 1024  # not-a-parameter: a memory bound far above a full model context
_MAX_EVENT_BYTES = 32 * 1024 * 1024  # not-a-parameter: a memory bound far above one answer event
_MAX_ERROR_BYTES = 64 * 1024  # not-a-parameter: a memory bound far above an API error
_MAX_VERSIONS = 8  # not-a-parameter: a receipt bound; a second version already fails the run
# The in-namespace forwarder drops a connection that is silent for 60 seconds.
_KEEPALIVE_SECONDS = 20.0  # not-a-parameter: a third of the forwarder's own limit
_UPSTREAM_SILENCE_SECONDS = 600.0  # not-a-parameter: ends a dead connection, far above a model's think
_MAX_TRAILERS = 64  # not-a-parameter: Google sends none; ends a trailer section that never closes
_CHUNK_SIZE = re.compile(rb"([0-9A-Fa-f]{1,8})[ \t]*(?:;[^\r\n]*)?\r\n")
_EVENT_END = re.compile(rb"\r?\n\r?\n")


class _RelayRefused(ValueError):
    """A request the relay does not send; the message is fixed text."""


def _content_length(header: bytes) -> int:
    """The body length of the one admitted request, or a refusal."""
    lines = header.decode("latin-1").split("\r\n")
    if lines[0] != _REQUEST_LINE:
        raise _RelayRefused(f"only streaming {MODEL_ID} requests are relayed")
    fields = [(name.strip().lower(), value.strip()) for name, _, value in (line.partition(":") for line in lines[1:-2])]
    lengths = [value for name, value in fields if name == "content-length"]
    if any(name == "transfer-encoding" for name, _ in fields) or len(lengths) != 1 \
            or not re.fullmatch(r"[0-9]{1,9}", lengths[0]):
        raise _RelayRefused("the request needs one Content-Length")
    if int(lengths[0]) > _MAX_REQUEST_BYTES:
        raise _RelayRefused(f"the request exceeds {_MAX_REQUEST_BYTES} bytes")
    return int(lengths[0])


def _chunk_size(line: bytes) -> int:
    match = _CHUNK_SIZE.fullmatch(line)
    if match is None:
        raise ValueError("malformed chunk size")
    return int(match[1], 16)  # not-a-parameter: chunk sizes are hexadecimal


async def _body(reader: asyncio.StreamReader, headers: http.client.HTTPMessage) -> AsyncIterator[bytes]:
    """The decoded body of an HTTP/1.1 answer; one that is not proved complete raises after its last data."""
    if (headers.get("Transfer-Encoding") or "").strip().lower() == "chunked":
        while size := _chunk_size(await reader.readuntil(b"\r\n")):
            while size:
                data = await reader.read(min(size, 65536))  # not-a-parameter: one read's buffer
                if not data:
                    raise asyncio.IncompleteReadError(b"", size)
                size -= len(data)
                yield data
            if await reader.readexactly(2) != b"\r\n":
                raise ValueError("malformed chunk")
        for _ in range(_MAX_TRAILERS):  # the body ends at the empty line, not at the zero-size chunk
            if await reader.readuntil(b"\r\n") == b"\r\n":
                return
        raise ValueError("too many trailers")
    left = int(headers["Content-Length"]) if headers.get("Content-Length") else None
    while left is None or left > 0:
        data = await reader.read(65536 if left is None else min(left, 65536))
        if not data:
            raise asyncio.IncompleteReadError(b"", left)  # without a length, a cut and an end look the same
        left = None if left is None else left - len(data)
        yield data


class GeminiApiEgress(MonitorReadEgress):
    """The run's egress proxy, which also relays its Gemini API requests; everything else goes to the base class."""

    def __init__(self, endpoint: Path, *, api_key: str, **kwargs):
        self._api_key = api_key.encode("ascii")
        self._counts = {"requests": 0, "refused": 0, "answered": 0, "attested": 0, "interrupted": 0}
        self._statuses: dict[str, int] = {}
        self._versions: set[str] = set()
        super().__init__(endpoint, **kwargs)

    def gemini_evidence(self) -> dict:
        """The receipt's ``gemini_api``: ``answered`` streams held model output, ``attested`` ones named its model.

        ``interrupted`` ones named it and broke off, on either side: the run got no end, so they prove no answer.
        """
        return {"model": MODEL_ID, **self._counts, "statuses": dict(self._statuses),
                "model_versions": sorted(self._versions)}

    async def _serve(self, reader, writer):
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), self.limits.header_seconds)
        except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            header = b""
        if f"http://{RELAY_HOST}".encode() not in header.partition(b"\r\n")[0].lower():
            await super()._serve(_HeaderReplay(header, reader), writer)
            return
        try:
            await self._relay(header, reader, writer)
        except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass  # the client sees its answer cut before the final chunk and retries it as a transport error
        finally:
            writer.close()
            with contextlib.suppress(OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), 1)

    async def _relay(self, header: bytes, reader, writer) -> None:
        try:
            length = _content_length(header)
        except _RelayRefused as exc:
            self._counts["refused"] += 1
            await self._answer(writer, 403, f"gemini api relay: {exc}\n".encode())
            return
        body = await asyncio.wait_for(reader.readexactly(length), self.limits.idle_seconds)
        self._counts["requests"] += 1
        upstream = None
        try:
            try:
                remote, upstream = await self._upstream()
                upstream.write(
                    f"POST {_TARGET} HTTP/1.1\r\nHost: {UPSTREAM_HOST}\r\nContent-Type: application/json\r\n"
                    f"Accept-Encoding: identity\r\nConnection: close\r\nContent-Length: {length}\r\n"
                    "x-goog-api-key: ".encode("ascii") + self._api_key + b"\r\n\r\n" + body)
                await asyncio.wait_for(upstream.drain(), _UPSTREAM_SILENCE_SECONDS)
                # An interim answer keeps the forwarder's connection open while the model thinks.
                head = await self._waiting(remote.readuntil(b"\r\n\r\n"), writer, b"HTTP/1.1 102 Processing\r\n\r\n")
                status_line, _, raw_headers = head.partition(b"\r\n")
                match = re.fullmatch(rb"HTTP/1\.[01] ([2-5][0-9]{2})(?: .*)?", status_line)
                if match is None:
                    raise ValueError("malformed answer")
            except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                self._count_status("unreachable")
                await self._answer(writer, 502, b"gemini api relay: the Gemini API did not answer\n")
                return
            status = int(match[1])
            self._count_status(str(status))
            headers = http.client.parse_headers(io.BytesIO(raw_headers))
            if status == 200:
                await self._stream(_body(remote, headers), writer)
                return
            error = b""
            with contextlib.suppress(asyncio.IncompleteReadError):  # the status counts, however much text came with it
                async with asyncio.timeout(self.limits.idle_seconds):
                    async for data in _body(remote, headers):
                        error += data
                        if len(error) >= _MAX_ERROR_BYTES:
                            break
            await self._answer(writer, status, error[:_MAX_ERROR_BYTES], headers)
        finally:
            if upstream is not None:
                upstream.close()
                with contextlib.suppress(OSError, TimeoutError):
                    await asyncio.wait_for(upstream.wait_closed(), 1)

    async def _upstream(self):
        """A verified TLS connection to Google, over the base proxy's own resolution and address checks."""
        from lu_machinery.agent_runtime.attempt_network import validate_answers

        answers = await asyncio.wait_for(self._resolve(UPSTREAM_HOST), self.limits.resolve_seconds)
        addresses = validate_answers(answers, self.local_addresses)
        reader, writer = await asyncio.wait_for(self._connect(addresses), self.limits.connect_seconds)
        try:
            await asyncio.wait_for(writer.start_tls(ssl.create_default_context(), server_hostname=UPSTREAM_HOST),
                                   self.limits.connect_seconds)
        except BaseException:
            writer.close()
            raise
        return reader, writer

    async def _waiting(self, awaitable, writer, keepalive: bytes):
        """``awaitable``'s result, sending ``keepalive`` to the client while it is pending."""
        pending = asyncio.ensure_future(awaitable)
        try:
            async with asyncio.timeout(_UPSTREAM_SILENCE_SECONDS):
                while not (await asyncio.wait({pending}, timeout=_KEEPALIVE_SECONDS))[0]:
                    writer.write(keepalive)
                    await asyncio.wait_for(writer.drain(), self.limits.idle_seconds)
            return pending.result()
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async def _stream(self, body: AsyncIterator[bytes], writer) -> None:
        """Relay whole server-sent events, so a keep-alive comment never lands inside one."""

        async def send(data: bytes) -> None:
            data = self._redacted(data)
            writer.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            await asyncio.wait_for(writer.drain(), self.limits.idle_seconds)

        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n"
                     b"Cache-Control: no-store\r\nConnection: close\r\n\r\n")
        comment = b": waiting\r\n\r\n"
        keepalive = f"{len(comment):x}\r\n".encode() + comment + b"\r\n"
        buffer, searched = bytearray(), 0
        answered = named = complete = False
        try:
            while data := await self._waiting(anext(body, b""), writer, keepalive):
                buffer += data
                while match := _EVENT_END.search(buffer, searched):
                    event = bytes(buffer[:match.end()])
                    del buffer[:match.end()]
                    searched = 0
                    output, version = self._inspect(event)
                    answered, named = answered or output, named or version
                    await send(event)
                searched = max(0, len(buffer) - 3)
                if len(buffer) > _MAX_EVENT_BYTES:
                    raise ValueError("event too large")
            if buffer:
                output, version = self._inspect(bytes(buffer))
                answered, named = answered or output, named or version
                await send(bytes(buffer))
            writer.write(b"0\r\n\r\n")
            await asyncio.wait_for(writer.drain(), self.limits.idle_seconds)
            complete = True
        finally:
            if answered and named and not complete:
                self._counts["interrupted"] += 1
            else:
                self._counts["answered"] += answered
                self._counts["attested"] += answered and named

    def _inspect(self, event: bytes) -> tuple[bool, bool]:
        """Whether one event holds model output and whether it names the served model, which is recorded."""
        data = b"\n".join(line[5:].strip() for line in event.splitlines() if line.startswith(b"data:"))
        try:
            answer = json_depth.loads(data, max_depth=512) if data else None  # not-a-parameter: every guard's JSON bound
        except (ValueError, RecursionError):
            return True, False  # unreadable output is output whose model is unknown
        if not isinstance(answer, dict):
            return bool(data), False
        version = answer.get("modelVersion")
        if version is not None:
            text = version if isinstance(version, str) and _VERSION_TEXT.fullmatch(version) else "malformed"
            if len(self._versions) < _MAX_VERSIONS:
                self._versions.add(text)
        return bool(answer.get("candidates")), version is not None

    def _count_status(self, status: str) -> None:
        self._statuses[status] = self._statuses.get(status, 0) + 1

    def _redacted(self, data: bytes) -> bytes:
        return data.replace(self._api_key, b"[redacted]")

    async def _answer(self, writer, status: int, body: bytes, headers: http.client.HTTPMessage | None = None) -> None:
        body = self._redacted(body)
        lines = [f"HTTP/1.1 {status} {http.client.responses.get(status, 'Status')}"]
        for name, default in (("Content-Type", "text/plain; charset=utf-8"), ("Retry-After", None)):
            value = (headers.get(name) if headers is not None else None) or default
            if value is not None and value.isascii() and value.isprintable():
                lines.append(f"{name}: {value}")
        lines += [f"Content-Length: {len(body)}", "Cache-Control: no-store", "Connection: close", "", ""]
        writer.write("\r\n".join(lines).encode("ascii") + body)
        await asyncio.wait_for(writer.drain(), self.limits.idle_seconds)


def refusal(evidence: object) -> str | None:
    """Why the receipt's ``gemini_api`` does not prove that this run's every answer came from the model, or None."""
    if not isinstance(evidence, dict) or evidence.get("model") != MODEL_ID:
        return "gemini_api_unattested: the receipt has no Gemini API evidence"
    answered, attested, versions = (evidence.get(name) for name in ("answered", "attested", "model_versions"))
    if type(answered) is not int or type(attested) is not int or not isinstance(versions, list):
        return "gemini_api_unattested: the receipt's Gemini API evidence is malformed"
    if answered < 1:
        statuses = evidence.get("statuses")
        seen = ", ".join(f"{name}: {count}" for name, count in statuses.items()) if isinstance(statuses, dict) else ""
        return f"gemini_api_unattested: the Gemini API gave no complete answer (HTTP {seen or 'no request'})"
    if attested != answered or not versions:
        return f"gemini_api_unattested: {answered - attested} of {answered} answers named no model version"
    wrong = [str(version)[:80] for version in versions
             if not isinstance(version, str) or not _SERVED_MODEL.fullmatch(version)]
    if wrong:
        return f"gemini_api_model_mismatch: Google served {', '.join(wrong)}, not {MODEL_ID}"
    return None
