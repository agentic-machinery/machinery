"""Stdlib-only client for the remote Monitor epic lifecycle API."""

from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from typing import Any, Literal
from urllib.parse import urlencode, urlparse

from lu_machinery.common import json_depth
from lu_machinery.session_streams.model import (
    Entry,
    EntryRef,
    EntryType,
    HolderKind,
    Lease,
    LeaseHolder,
    StreamDigest,
)

DEFAULT_MONITOR = "http://127.0.0.1:8765"
REMOTE_TIMEOUT_SECONDS = 10


class RemoteSupervisorError(RuntimeError):
    """Base error for a refused or unavailable Monitor API operation."""


class RemoteUnavailableError(RemoteSupervisorError):
    """A transport outage or temporary server failure can be retried."""


class RemoteUnreachableError(RemoteUnavailableError):
    """The Monitor API could not be reached; no claim is inferred."""

    def __init__(
        self, message: str, *, reason_code: Literal["timeout", "connection_failure", "unknown"] = "unknown"
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code


class RemoteLeaseLostError(RemoteSupervisorError):
    """The server fenced this client; renewal must stop."""


class RemoteClaimConflictError(RemoteSupervisorError):
    """Monitor refused a claim with 409; ``detail`` is the route's text ("" when it sent none readable).

    A 409 alone is not occupancy: invariant failures share the status, so callers read the detail.
    """

    def __init__(self, message: str, *, detail: str) -> None:
        super().__init__(message)
        self.detail = detail


def monitor_url(raw: str | None = None) -> str:
    """Validate the configured Monitor URL without exposing it in responses."""
    value = (raw if raw is not None else os.environ.get("LU_MONITOR_LOOPBACK", DEFAULT_MONITOR)).strip()
    try:
        parsed = urlparse(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise RemoteSupervisorError("monitor URL must be an HTTP loopback URL") from exc
    if parsed.scheme != "http" or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise RemoteSupervisorError("monitor URL must be an HTTP loopback URL")
    if host not in {"localhost", "127.0.0.1"}:
        raise RemoteSupervisorError("monitor URL must be an HTTP loopback URL")
    return f"http://127.0.0.1:{port or 8765}"


def _entry_from_payload(payload: Mapping[str, Any]) -> Entry:
    refs = tuple(
        EntryRef(
            kind=str(ref["kind"]),
            uri=str(ref["uri"]) if ref.get("uri") is not None else None,
            target_entry_id=int(ref["target_entry_id"]) if ref.get("target_entry_id") is not None else None,
        )
        for ref in payload.get("refs", ())
    )
    return Entry(
        entry_id=int(payload["entry_id"]),
        stream_id=str(payload.get("stream", payload.get("stream_id"))),
        session_id=str(payload["session_id"]),
        agent=str(payload["agent"]),
        harness=str(payload["harness"]),
        ts=str(payload["ts"]),
        type=EntryType(str(payload["type"])),
        body=str(payload["body"]),
        body_sha256=str(payload["body_sha256"]),
        idempotency_key=str(payload["idempotency_key"]),
        refs=refs,
    )


def _digest_from_payload(payload: Mapping[str, Any]) -> StreamDigest:
    return StreamDigest(
        stream_id=str(payload["stream_id"]),
        limit=int(payload["limit"]),
        pinned=tuple(_entry_from_payload(entry) for entry in payload.get("pinned", ())),
        recent=tuple(_entry_from_payload(entry) for entry in payload.get("recent", ())),
        high_water_entry_id=int(payload.get("high_water_entry_id", 0)),
    )


class RemoteEpicClient:
    """One narrow, retry-free HTTP client; callers own lifecycle retry policy."""

    def __init__(self, *, base: str | None = None, opener: Callable[..., Any] | None = None) -> None:
        self.base = monitor_url(base)
        self.opener = urllib.request.urlopen if opener is None else opener

    def _request(self, method: str, path: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        body = (
            None if payload is None else json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        request = urllib.request.Request(
            f"{self.base}{path}",
            data=body,
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            method=method,
        )
        try:
            with self.opener(request, timeout=REMOTE_TIMEOUT_SECONDS) as response:
                raw = response.read().decode("utf-8")
                status = int(getattr(response, "status", 200))
        except urllib.error.HTTPError as exc:
            if exc.code >= 500:
                raise RemoteUnavailableError(f"Monitor API temporarily unavailable ({exc.code})") from None
            try:
                raw = exc.read().decode("utf-8")
                parsed = json_depth.loads(raw, max_depth=512)
                detail = parsed.get("detail", "request refused") if isinstance(parsed, dict) else "request refused"
            except (ValueError, json.JSONDecodeError, OSError):
                detail = "request refused"
            if exc.code == 409 and not path.endswith("/claim"):
                if detail == "LEASE LOST":
                    raise RemoteLeaseLostError("LEASE LOST: Monitor fenced the exact lease") from None
                raise RemoteSupervisorError(f"Monitor API refused request (409): {detail}") from None
            if exc.code == 409:
                raise RemoteClaimConflictError(
                    f"Monitor API refused request (409): {detail}", detail=detail if isinstance(detail, str) else ""
                ) from None
            if exc.code == 404:
                raise RemoteSupervisorError(
                    f"Monitor API refused request (404): missing route {path}; "
                    "deploy a Monitor build that includes /api/epics/v1"
                ) from None
            raise RemoteSupervisorError(f"Monitor API refused request ({exc.code}): {detail}") from None
        except OSError as exc:
            cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            raise RemoteUnreachableError(
                "Monitor API unreachable; no remote claim was made",
                reason_code="timeout" if isinstance(cause, TimeoutError) else "connection_failure",
            ) from exc
        if status >= 500:
            raise RemoteUnavailableError(f"Monitor API temporarily unavailable ({status})")
        if status >= 400:
            if status == 404:
                raise RemoteSupervisorError(
                    f"Monitor API refused request (404): missing route {path}; "
                    "deploy a Monitor build that includes /api/epics/v1"
                )
            try:
                parsed = json_depth.loads(raw, max_depth=512)
                detail = parsed.get("detail", "request refused") if isinstance(parsed, dict) else "request refused"
            except (ValueError, json.JSONDecodeError, OSError):
                detail = "request refused"
            if status == 409 and not path.endswith("/claim"):
                if detail == "LEASE LOST":
                    raise RemoteLeaseLostError("LEASE LOST: Monitor fenced the exact lease")
                raise RemoteSupervisorError(f"Monitor API returned an error ({status}): {detail}")
            if status == 409:
                raise RemoteClaimConflictError(
                    f"Monitor API returned an error ({status}): {detail}", detail=detail if isinstance(detail, str) else ""
                )
            raise RemoteSupervisorError(f"Monitor API returned an error ({status}): {detail}")
        try:
            data = json_depth.loads(raw, max_depth=512)
        except json.JSONDecodeError as exc:
            raise RemoteSupervisorError("Monitor API returned non-JSON data") from exc
        if not isinstance(data, dict):
            raise RemoteSupervisorError("Monitor API returned a non-object JSON document")
        return data

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/api/epics/v1/health")

    @staticmethod
    def _lease_payload(lease: Lease) -> dict[str, Any]:
        return {
            "stream_id": lease.stream_id,
            "session_id": lease.session_id,
            "lease_id": lease.lease_id,
            "generation": lease.generation,
            "fencing_token": lease.fencing_token,
            "holder": {
                "agent": lease.holder.agent,
                "harness": lease.holder.harness,
                "instance_id": lease.holder.instance_id,
                "task_id": lease.holder.task_id,
                "process_id": lease.holder.process_id,
                "holder_kind": lease.holder.holder_kind.value,
                "host_id": lease.holder.host_id,
            },
        }

    @staticmethod
    def _lease_from_response(payload: Mapping[str, Any], fallback: LeaseHolder) -> Lease:
        holder_payload = payload.get("holder") or {}
        holder = LeaseHolder(
            agent=str(holder_payload.get("agent", fallback.agent)),
            harness=str(holder_payload.get("harness", fallback.harness)),
            instance_id=str(holder_payload.get("instance_id", fallback.instance_id)),
            process_id=(
                int(holder_payload["process_id"])
                if holder_payload.get("process_id") is not None
                else fallback.process_id
            ),
            task_id=holder_payload.get("task_id", fallback.task_id),
            holder_kind=HolderKind(holder_payload.get("holder_kind", fallback.holder_kind.value)),
            host_id=holder_payload.get("host_id", fallback.host_id),
        )
        holder.validate()
        return Lease(
            stream_id=str(payload["stream_id"]),
            session_id=str(payload["session_id"]),
            lease_id=str(payload["lease_id"]),
            generation=int(payload["generation"]),
            fencing_token=int(payload["fencing_token"]),
            holder=holder,
            heartbeat_at=str(payload["heartbeat_at"]),
            expires_at=str(payload["expires_at"]),
            ttl_seconds=int(payload["ttl_seconds"]),
            version=int(payload["version"]),
        )

    def claim(
        self,
        *,
        stream_id: str,
        holder: LeaseHolder,
        lineage_id: str,
        ttl_seconds: int = 900,
        session_id: str | None = None,
        lease_id: str | None = None,
        digest_limit: int = 20,
    ) -> tuple[Lease, dict[str, Any]]:
        # A health read is deliberate: a failed preflight cannot have mutated a lease.
        health = self.health()
        if health.get("ok") is not True:
            raise RemoteSupervisorError("Monitor API health check failed; no remote claim was made")
        session_id = session_id or f"session-{uuid.uuid4().hex}"
        lease_id = lease_id or f"lease-{uuid.uuid4().hex}"
        holder_payload = {
            "agent": holder.agent,
            "harness": holder.harness,
            "instance_id": holder.instance_id,
            "task_id": holder.task_id,
            "process_id": holder.process_id,
            "holder_kind": holder.holder_kind.value,
            "host_id": holder.host_id,
        }
        response = self._request(
            "POST",
            f"/api/epics/v1/{stream_id}/claim",
            {
                "session_id": session_id,
                "lease_id": lease_id,
                "lineage_id": lineage_id,
                "ttl_seconds": ttl_seconds,
                "digest_limit": digest_limit,
                **holder_payload,
            },
        )
        lease_payload = response.get("lease")
        if not isinstance(lease_payload, dict):
            raise RemoteSupervisorError("Monitor claim response omitted its lease")
        return self._lease_from_response(lease_payload, holder), response

    def heartbeat(self, lease: Lease) -> Lease:
        response = self._request(
            "POST",
            f"/api/epics/v1/{lease.stream_id}/heartbeat",
            self._lease_payload(lease),
        )
        payload = response.get("lease")
        if not isinstance(payload, dict):
            raise RemoteSupervisorError("Monitor heartbeat response omitted its lease")
        return self._lease_from_response(payload, lease.holder)

    def handoff(
        self,
        lease: Lease,
        *,
        entry_type: EntryType | str,
        body: str,
        idempotency_key: str,
        refs: list[dict[str, Any]] | None = None,
        digest_limit: int = 20,
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/epics/v1/{lease.stream_id}/handoff",
            {
                **self._lease_payload(lease),
                "type": EntryType(entry_type).value,
                "body": body,
                "idempotency_key": idempotency_key,
                "refs": refs or [],
                "digest_limit": digest_limit,
            },
        )

    def release(self, lease: Lease) -> dict[str, Any]:
        """Release the exact lease envelope; force release is never an HTTP operation (see session_supervisor)."""
        return self._request("POST", f"/api/epics/v1/{lease.stream_id}/release", self._lease_payload(lease))

    def stream(self, stream_id: str, *, digest_limit: int = 20) -> dict[str, Any]:
        query = urlencode({"limit": digest_limit})
        return self._request("GET", f"/api/epics/v1/{stream_id}?{query}")

    def streams(self) -> dict[str, Any]:
        """List all epic stream lease projections from Monitor."""
        return self._request("GET", "/api/epics/v1")

    @staticmethod
    def digest_from_response(response: Mapping[str, Any]) -> StreamDigest:
        digest = response.get("digest")
        if not isinstance(digest, dict):
            raise RemoteSupervisorError("Monitor response omitted its digest")
        return _digest_from_payload(digest)


# The exact envelope Monitor's holder operations match (store.release_remote_session, _require_current_lease).
LEASE_ENVELOPE_FIELDS = ("stream_id", "session_id", "lease_id", "generation", "fencing_token")
LEASE_HOLDER_FIELDS = ("agent", "harness", "instance_id", "task_id", "process_id", "holder_kind", "host_id")
_LEASE_DIGEST_DOMAIN = b"remote-epic-lease-digest.v1\0"


def envelope_digest(envelope: Mapping[str, Any]) -> str:
    """SHA-256 of an exact lease envelope, in the shape ``RemoteEpicClient._lease_payload`` writes.

    Monitor's status, listing and conflict answers publish this ``lease_digest`` instead of the envelope, so a
    holder can prove "this is my lease" while no reader can rebuild the envelope and act as that holder.
    Canonical JSON keeps int, bool and null distinct. KeyError or TypeError when a field is missing or the
    holder is not a mapping; ValueError when a value cannot be encoded.
    """
    holder = envelope["holder"]
    if not isinstance(holder, Mapping):
        raise TypeError("lease holder is not an object")
    canonical = {name: envelope[name] for name in LEASE_ENVELOPE_FIELDS}
    canonical["holder"] = {name: holder[name] for name in LEASE_HOLDER_FIELDS}
    text = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(_LEASE_DIGEST_DOMAIN + text.encode("utf-8")).hexdigest()


def lease_digest(lease: Lease) -> str:
    """The ``lease_digest`` Monitor publishes for ``lease``."""
    return envelope_digest(RemoteEpicClient._lease_payload(lease))
