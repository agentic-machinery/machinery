"""OTLP/HTTP span export of a task's trace: one trace per task, from dispatch to closeout.

Every task record carries a W3C ``trace_id`` and its own ``span_id`` (``emit.mint_trace``); a review, a CI result
and a merge-group run name the owning task's ids in their ``telemetry-event.v2`` events. This module turns a
settled record and those events into OTLP spans in that trace and posts them to the local OTLP receiver.

- ``task_spans`` builds the task span (``requested_at`` to ``finished_at``, the record's own ``span_id``, under
  the inherited ``parent_span_id``) and its stage children: ``dispatch.admission``, ``dispatch.placement``,
  ``worker.run`` and ``worker.settle``. The task span carries the seat (agent, model, effort), the research task
  family and role, the task's tool usage (``tool_usage``) and its changes (``change_attributes``): what the
  checkout shows beside what the agent's editing tools touched, and the dispatcher's change audit
  (``change_audit_attributes``: reported against actual changes, counts only), so a mismatch is visible in the trace.
- ``event_spans`` builds a ``review.verdict``, ``ci.result`` or ``merge_group.result`` span under the span the
  event names, or one span per linked owner when the event carries ``span_links``.
- ``export`` posts spans as OTLP/HTTP JSON (the protocol's stable JSON encoding, no SDK dependency).

Export is opt-in and local: it runs only when ``OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`` or
``OTEL_EXPORTER_OTLP_ENDPOINT`` names an ``http`` loopback endpoint, and ``OTEL_SDK_DISABLED=true``,
``OTEL_TRACES_EXPORTER=none`` or ``LU_TELEMETRY_DISABLED=1`` turn it off. A missing, refused, slow or failing
receiver is a silent no-op: nothing here raises, a POST takes at most ``TIMEOUT_S`` in total, and a redirect is a
failure, never followed. Span ids are derived
from the trace, so a re-exported settlement sends the same span ids again instead of new spans. Attributes are record
identifiers, counts, tool names and test runner names, never a command's arguments (``tool_usage``).
"""
from __future__ import annotations

import contextlib
import hashlib
import http.client
import ipaddress
import json
import logging
import os
import re
import socket
import threading
import urllib.parse
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery.telemetry import tool_usage

TRACES_ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"
ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_ENDPOINT"
SDK_DISABLED_ENV = "OTEL_SDK_DISABLED"
TRACES_EXPORTER_ENV = "OTEL_TRACES_EXPORTER"
LU_DISABLED_ENV = "LU_TELEMETRY_DISABLED"
TIMEOUT_S = 1.0
SERVICE_NAME = "lu-machinery"
SCOPE_NAME = "lu_machinery.telemetry.otlp"
MAX_SPANS = 64
_TRACE_ID = re.compile(r"[0-9a-f]{32}\Z")
_SPAN_ID = re.compile(r"[0-9a-f]{16}\Z")
_LOOPBACK_NETWORKS = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
_KIND_INTERNAL = 1
_STATUS_OK = 1
_STATUS_ERROR = 2
_OK_STATUSES = frozenset({"done"})
_FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "cancelled", "action_required"})
_RECORD_ATTRIBUTES = (
    ("task_id", "lu.task_id"), ("run_nonce", "lu.run_nonce"), ("status", "lu.status"), ("agent", "lu.agent"),
    ("model", "lu.model"), ("effort", "lu.effort"), ("mode", "lu.mode"), ("repo", "lu.repo"),
    ("ticket", "lu.ticket"), ("page", "lu.page"), ("pr", "lu.pr"), ("research_task_family", "lu.research.task_family"),
    ("research_role", "lu.research.role"), ("research_track", "lu.research.track"),
    ("parent_task_id", "lu.parent_task_id"), ("head_sha", "lu.head_sha"), ("delivery_merge_sha", "lu.merge_sha"),
    ("returncode", "lu.returncode"), ("settle_cause", "lu.settle_cause"), ("never_started_reason",
                                                                         "lu.never_started_reason"),
)
# What a malformed record, an unreadable log or a failing receiver can raise: export turns each into ``failed``.
_EXPORT_ERRORS = (OSError, ValueError, TypeError, LookupError, AttributeError, ArithmeticError, RuntimeError,
                  http.client.HTTPException)
_logger = logging.getLogger(__name__)


def endpoint(environ: Mapping[str, str] | None = None) -> str | None:
    """The OTLP/HTTP traces URL export may use, or None when export is off or the endpoint is not loopback."""
    env = os.environ if environ is None else environ
    if (env.get(SDK_DISABLED_ENV, "").strip().lower() == "true" or env.get(LU_DISABLED_ENV) == "1"
            or env.get(TRACES_EXPORTER_ENV, "").strip().lower() == "none"):
        return None
    url = env.get(TRACES_ENDPOINT_ENV, "").strip()
    if not url and (base := env.get(ENDPOINT_ENV, "").strip()):
        url = base.rstrip("/") + "/v1/traces"
    if not url:
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname
        _ = parsed.port  # a malformed port raises ValueError here, not at send time
    except ValueError:
        return None
    if parsed.scheme != "http" or host is None or not _loopback(host) or parsed.username or parsed.password:
        _logger.debug("otlp export off: endpoint is not an http loopback URL")
        return None
    return url


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(address in network for network in _LOOPBACK_NETWORKS)


def _ns(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=UTC)
    return int(parsed.timestamp() * 1_000_000) * 1000


def _child_id(trace_id: str, *parts: object) -> str:
    """A span id derived from the trace and the span's identity, so a re-export names the same span."""
    digest = hashlib.sha256(":".join((trace_id, *map(str, parts))).encode()).hexdigest()
    span_id = digest[:16]
    return span_id if span_id != "0" * 16 else digest[16:32]


def _value(value: object) -> dict[str, Any] | None:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, str):
        return {"stringValue": value}
    if isinstance(value, Sequence) and all(isinstance(item, str) for item in value):
        return {"arrayValue": {"values": [{"stringValue": item} for item in value]}}
    return None


def _attributes(values: Mapping[str, object]) -> list[dict[str, Any]]:
    out = []
    for key, value in values.items():
        if value is None or (encoded := _value(value)) is None:
            continue
        out.append({"key": key, "value": encoded})
    return out


def _span(trace_id: str, span_id: str, name: str, start: int, end: int, *, parent: str | None = None,
          attributes: Mapping[str, object] | None = None, error: str | None = None, ok: bool = False,
          links: Sequence[Mapping[str, str]] = ()) -> dict[str, Any]:
    span: dict[str, Any] = {
        "traceId": trace_id, "spanId": span_id, "name": name, "kind": _KIND_INTERNAL,
        "startTimeUnixNano": str(start), "endTimeUnixNano": str(max(start, end)),
        "attributes": _attributes(attributes or {}),
    }
    if parent is not None:
        span["parentSpanId"] = parent
    if links:
        span["links"] = [{"traceId": link["trace_id"], "spanId": link["span_id"]} for link in links]
    if error is not None:
        span["status"] = {"code": _STATUS_ERROR, "message": error}
    elif ok:
        span["status"] = {"code": _STATUS_OK}
    return span


def _ids(record: Mapping[str, Any]) -> tuple[str, str, str | None] | None:
    trace_id, span_id, parent = record.get("trace_id"), record.get("span_id"), record.get("parent_span_id")
    if not (isinstance(trace_id, str) and _TRACE_ID.match(trace_id) and trace_id != "0" * 32
            and isinstance(span_id, str) and _SPAN_ID.match(span_id) and span_id != "0" * 16):
        return None
    valid_parent = isinstance(parent, str) and _SPAN_ID.match(parent) and parent != "0" * 16
    return trace_id, span_id, parent if valid_parent else None


def tool_usage_attributes(usage: tool_usage.ToolUsage | None) -> dict[str, object]:
    """The ``lu.tools.*`` span attributes of a task's tool usage; ``lu.tools.available`` is false without a log."""
    if usage is None:
        return {"lu.tools.available": False}
    data = usage.as_dict()
    return {
        "lu.tools.available": True,
        "lu.tools.calls": data["calls"],
        "lu.tools.commands_skipped": data["commands_skipped"],
        "lu.tools.sources_mcp.calls": data["sources_mcp_calls"],
        "lu.tools.sources_mcp.tools": [f"{name}={count}" for name, count in data["sources_mcp_tools"].items()],
        "lu.tools.tests.runs": data["test_runs"],
        "lu.tools.tests.passed": data["tests_passed"],
        "lu.tools.tests.failed": data["tests_failed"],
        "lu.tools.tests.unparsed_runs": data["test_runs_unparsed"],
        "lu.tools.tests.runners": [f"{name}={count}" for name, count in sorted(data["test_runners"].items())],
        "lu.tools.github_reads": data["github_reads"],
        "lu.tools.browser_runs": data["browser_runs"],
        "lu.tools.web_fetches": data["web_fetches"],
        "lu.tools.web_searches": data["web_searches"],
        "lu.tools.log_truncated": data["truncated"],
    }


MAX_EDITED_PATH_ATTRIBUTES = 20


def _resolve_checkout(checkout: object) -> Path | None:
    """Resolve an existing absolute checkout directory, or None when it cannot be verified on disk."""
    if not isinstance(checkout, str) or not checkout or "\x00" in checkout or not os.path.isabs(checkout):
        return None
    try:
        resolved = Path(os.path.realpath(checkout, strict=True))
    except (OSError, ValueError):
        return None
    return resolved if resolved.is_dir() else None


def _inside_checkout(raw: str, resolved_root: Path) -> str | None:
    """Relative POSIX path for ``raw`` only when proven strictly inside ``resolved_root``, else None."""
    if not raw or "\x00" in raw:
        return None
    candidate = Path(raw) if os.path.isabs(raw) else resolved_root / raw
    try:
        resolved = Path(os.path.realpath(candidate, strict=os.path.ALLOW_MISSING))
    except (OSError, ValueError):
        return None
    if resolved == resolved_root or not resolved.is_relative_to(resolved_root):
        return None
    return resolved.relative_to(resolved_root).as_posix()


def change_attributes(record: Mapping[str, Any], usage: tool_usage.ToolUsage | None) -> dict[str, object]:
    """The ``lu.changes.*`` attributes: what the checkout shows changed beside what the agent's tools edited.

    From the record: commits ahead of the start, a dirty tree at exit, the push state and the credited commits. From
    the log: the files the agent's editing tools named, resolved against the live checkout so only targets proven
    inside it are named as relative paths, and any outside or ambiguous targets (including escapes through ``..`` or
    symlinks) are counted without their names. A shell write (``sed -i``, a redirect) is no editing tool call and
    shows only in the checkout facts.
    """
    credited = record.get("credited_commits")
    values: dict[str, object] = {
        "lu.changes.commits_ahead": record.get("commits_ahead"),
        "lu.changes.dirty_on_exit": record.get("worktree_dirty_on_exit"),
        "lu.changes.push_state": record.get("push_state"),
        "lu.changes.credited_commits": len(credited) if isinstance(credited, list) else None,
    }
    if usage is None:
        return values
    checkout = record.get("worktree_path")
    has_checkout = isinstance(checkout, str) and bool(checkout)
    resolved_root = _resolve_checkout(checkout)
    inside_seen: set[str] = set()
    outside = 0
    if resolved_root is None:
        outside = len(usage.edited_paths)
    else:
        for raw in sorted(usage.edited_paths):
            relative = _inside_checkout(raw, resolved_root)
            if relative is not None:
                inside_seen.add(relative)
            else:
                outside += 1
    inside = sorted(inside_seen)
    values.update({
        "lu.changes.tool_edited_files": len(usage.edited_paths),
        "lu.changes.tool_edited_outside_checkout": outside if has_checkout else None,
        "lu.changes.tool_edited_paths": inside[:MAX_EDITED_PATH_ATTRIBUTES],
        "lu.changes.tool_edited_overflow": usage.edited_paths_overflow or len(inside) > MAX_EDITED_PATH_ATTRIBUTES,
    })
    return values


_OPAQUE_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}\Z")
_GAP = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
MAX_AUDIT_LIST = 20


def _row_count(value: object) -> int | None:
    """The number of rows in a change-audit list: inline, or published beside the record as ``{count, ...}``."""
    if isinstance(value, list):
        return len(value)
    count = value.get("count") if isinstance(value, Mapping) else None
    return count if isinstance(count, int) and not isinstance(count, bool) else None


def change_audit_attributes(record: Mapping[str, Any]) -> dict[str, object]:
    """The ``lu.change_audit.*`` attributes of the dispatcher's change audit (#3051), counts only.

    ``change_audit`` compares the task's own change report with what changed: checkout files, writes outside the
    checkout and changed protected host resources. Files and outside writes are counted, never named; protected
    resources and gaps are opaque identifiers, kept only when they match their identifier form. A record without an
    audit gets no attributes.
    """
    audit = record.get("change_audit")
    if not isinstance(audit, Mapping):
        return {}
    raw_reported, raw_actual = audit.get("reported"), audit.get("actual")
    reported: Mapping[str, Any] = raw_reported if isinstance(raw_reported, Mapping) else {}
    actual: Mapping[str, Any] = raw_actual if isinstance(raw_actual, Mapping) else {}
    raw_protected, raw_gaps = actual.get("protected"), audit.get("gaps")
    protected: list[Any] = raw_protected if isinstance(raw_protected, list) else []
    gaps: list[Any] = raw_gaps if isinstance(raw_gaps, list) else []
    boundary = audit.get("write_boundary")
    alert = audit.get("alert")
    return {
        "lu.change_audit.reported": isinstance(raw_reported, Mapping),
        "lu.change_audit.reported.files": _row_count(reported.get("files")),
        "lu.change_audit.reported.outside": _row_count(reported.get("outside")),
        "lu.change_audit.actual.files": _row_count(actual.get("files")),
        "lu.change_audit.actual.outside": _row_count(actual.get("outside")),
        "lu.change_audit.actual.protected": [item for item in protected
                                             if isinstance(item, str) and _OPAQUE_ID.match(item)][:MAX_AUDIT_LIST],
        "lu.change_audit.unreported": _row_count(audit.get("unreported")),
        "lu.change_audit.out_of_scope": _row_count(audit.get("out_of_scope")),
        "lu.change_audit.alert": alert if isinstance(alert, bool) else None,
        "lu.change_audit.gaps": [gap for gap in gaps if isinstance(gap, str) and _GAP.match(gap)][:MAX_AUDIT_LIST],
        "lu.change_audit.contained": (boundary.get("contained") if isinstance(boundary, Mapping)
                                      and isinstance(boundary.get("contained"), bool) else None),
    }


def task_spans(record: Mapping[str, Any], usage: tool_usage.ToolUsage | None = None) -> list[dict[str, Any]]:
    """The task span of a settled record and its stage children; empty when the record has no valid trace."""
    ids = _ids(record)
    finished = _ns(record.get("finished_at"))
    if ids is None or finished is None:
        return []
    trace_id, span_id, parent = ids
    requested = _ns(record.get("requested_at")) or finished
    status = record.get("status")
    error = None if status in _OK_STATUSES else f"status={status}"
    seat = {name: record.get(key) for key, name in _RECORD_ATTRIBUTES}
    raw_placement = record.get("placement")
    placement: Mapping[str, Any] = raw_placement if isinstance(raw_placement, Mapping) else {}
    spans = [_span(trace_id, span_id, "task", requested, finished, parent=parent,
                   attributes={**seat, **tool_usage_attributes(usage), **change_attributes(record, usage),
                               **change_audit_attributes(record)},
                   error=error, ok=error is None)]
    admitted = _ns(record.get("admitted_at"))
    running = _ns(record.get("running_at")) or _ns(record.get("provider_started_at"))
    exited = _ns(record.get("provider_exited_at"))
    stages = [
        ("dispatch.admission", requested, admitted, {}),
        ("dispatch.placement", admitted, running,
         {"lu.placement.server": placement.get("server"), "lu.placement.reason": placement.get("reason")}),
        ("worker.run", running, exited or finished,
         {"lu.agent": record.get("agent"), "lu.model": record.get("model"),
          "lu.first_output_latency_ms": _latency_ms(running, _ns(record.get("first_output_at")))}),
        ("worker.settle", exited, finished, {"lu.status": status}),
    ]
    for name, start, end, attributes in stages:
        if start is None or end is None:
            continue
        child_error = error if name == "worker.settle" else None
        spans.append(_span(trace_id, _child_id(trace_id, span_id, name), name, start, end, parent=span_id,
                           attributes=attributes, error=child_error))
    return spans


def _latency_ms(start: int | None, end: int | None) -> int | None:
    return None if start is None or end is None else max(0, (end - start) // 1_000_000)


def _owners(event: Mapping[str, Any]) -> list[tuple[str, str]]:
    links = event.get("span_links")
    owners = [(link["trace_id"], link["span_id"]) for link in links if isinstance(link, Mapping)
              and _ids({"trace_id": link.get("trace_id"), "span_id": link.get("span_id")})] if isinstance(
        links, list) else []
    if (ids := _ids(event)) is not None:
        owners.insert(0, ids[:2])
    return list(dict.fromkeys(owners))


def event_spans(event: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The spans of one ``review.round``, ``ci.result`` or ``merge_group.result`` event, in each owner's trace.

    An event of a content page that may name no trace still gets its span, in a trace of its own, so that the page
    finds it: a public event withholds the trace a task inherited, and the keeper holds no proof of membership.
    """
    kind = event.get("event_type")
    when = _ns(event.get("ts"))
    if when is None or kind not in {"review.round", "ci.result", "merge_group.result"}:
        return []
    if kind == "review.round":
        name = "review.verdict"
        identity: tuple[object, ...] = (event.get("task_id"), event.get("run_nonce"), event.get("review_round"))
        attributes = {"lu.task_id": event.get("task_id"), "lu.repo": event.get("repo"), "lu.pr": event.get("pr"),
                      "lu.review.round": event.get("review_round"), "lu.review.verdict": event.get("verdict"),
                      "lu.review.reviewed_sha": event.get("reviewed_sha"), "lu.ticket": event.get("ticket"),
                      "lu.page": event.get("page")}
        error = None
    else:
        name = kind
        identity = (event.get("run_id"), event.get("run_attempt"), event.get("pr_head_sha") or event.get("tested_sha"))
        raw_failed = event.get("failed_jobs")
        failed: list[Any] = raw_failed if isinstance(raw_failed, list) else []
        attributes = {"lu.repo": event.get("repo"), "lu.pr": event.get("pr") if isinstance(event.get("pr"), int)
                      else None, "lu.ci.run_id": event.get("run_id"), "lu.ci.run_attempt": event.get("run_attempt"),
                      "lu.ci.conclusion": event.get("conclusion"), "lu.ci.binding": event.get("ci_binding"),
                      "lu.ci.tested_sha": event.get("tested_sha"),
                      "lu.ci.failed_jobs": [str(job) for job in failed], "lu.ticket": event.get("ticket"),
                      "lu.page": event.get("page")}
        error = f"conclusion={event.get('conclusion')}" if event.get("conclusion") in _FAILED_CONCLUSIONS else None
    owners = _owners(event)
    if not owners and event.get("page"):
        own = hashlib.sha256(":".join(map(str, (name, event.get("repo"), *identity))).encode()).hexdigest()[:32]
        return [_span(own, _child_id(own, name), name, when, when, attributes=attributes, error=error)]
    links = [{"trace_id": trace, "span_id": span} for trace, span in owners]
    spans = []
    for trace_id, owner_span in owners[:MAX_SPANS]:
        others = [link for link in links if link["trace_id"] != trace_id or link["span_id"] != owner_span]
        spans.append(_span(trace_id, _child_id(trace_id, owner_span, name, *identity), name, when, when,
                           parent=owner_span, attributes=attributes, error=error, links=others))
    return spans


def payload(spans: Sequence[Mapping[str, Any]], *, host_id: str | None = None) -> dict[str, Any]:
    """The OTLP ``ExportTraceServiceRequest`` (JSON encoding) carrying ``spans``."""
    resource = {"service.name": SERVICE_NAME, "host.id": host_id}
    return {"resourceSpans": [{
        "resource": {"attributes": _attributes(resource)},
        "scopeSpans": [{"scope": {"name": SCOPE_NAME}, "spans": list(spans[:MAX_SPANS])}],
    }]}


def export(spans: Sequence[Mapping[str, Any]], *, host_id: str | None = None,
           environ: Mapping[str, str] | None = None) -> str:
    """POST ``spans`` to the configured receiver; returns ``sent``, ``off``, ``empty`` or ``failed``. Never raises."""
    try:
        url = endpoint(environ)
        if url is None:
            return "off"
        if not spans:
            return "empty"
        body = json.dumps(payload(spans, host_id=host_id), separators=(",", ":")).encode()
        return "sent" if 200 <= _post(url, body) < 300 else "failed"
    except _EXPORT_ERRORS as exc:
        _logger.debug("otlp export failed: %s", type(exc).__name__)
        return "failed"


def _post(url: str, body: bytes) -> int:
    """POST ``body`` to the loopback ``url`` and return the response status, within ``TIMEOUT_S`` in total.

    ``http.client`` connects directly (never through a proxy) and never follows a redirect, so a 3xx is a failed
    export, not a request to another host. A socket timeout bounds each read, not the whole exchange, so a receiver
    that keeps answering slowly could hold the settling caller past the cap: the exchange runs on a daemon thread and
    the caller shuts its socket down at the deadline, which ends any read still in progress. The socket is kept from
    the moment it connects, because a connection-closing response takes it over from ``connection.sock``.
    """
    parts = urllib.parse.urlsplit(url)
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    connection = http.client.HTTPConnection(parts.hostname or "", parts.port or 80, timeout=TIMEOUT_S)
    abandoned = threading.Event()
    live: list[socket.socket] = []
    outcome: list[int | Exception] = []

    def exchange() -> None:
        try:
            connection.connect()
            if connection.sock is not None:
                live.append(connection.sock)
            if abandoned.is_set():  # the caller gave up while this connected and saw no socket to shut down
                connection.close()
                return
            connection.request("POST", target, body=body, headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            response.read(4096)
            outcome.append(response.status)
        except _EXPORT_ERRORS as exc:  # handed to the caller, never raised on this thread
            outcome.append(exc)
        finally:
            if outcome:
                connection.close()

    worker = threading.Thread(target=exchange, name="otlp-export", daemon=True)
    worker.start()
    worker.join(TIMEOUT_S)
    if not outcome:
        abandoned.set()
        for sock in live:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        raise TimeoutError("otlp export exceeded its deadline")
    if isinstance(result := outcome[0], Exception):
        raise result
    return result


def export_task(record: Mapping[str, Any], *, host_id: str | None = None,
                environ: Mapping[str, str] | None = None) -> str:
    """Export a settled record's task trace spans, with its tool usage; reads the log only when export is on."""
    try:
        if endpoint(environ) is None:
            return "off"
        return export(task_spans(record, tool_usage.record_tool_usage(record)), host_id=host_id, environ=environ)
    except _EXPORT_ERRORS as exc:
        _logger.debug("otlp task export failed: %s", type(exc).__name__)
        return "failed"


def export_event(event: Mapping[str, Any], *, environ: Mapping[str, str] | None = None) -> str:
    """Export the spans of one v2 review, CI or merge-group event. Never raises."""
    try:
        if endpoint(environ) is None:
            return "off"
        host = event.get("host_id")
        return export(event_spans(event), host_id=host if isinstance(host, str) else None, environ=environ)
    except _EXPORT_ERRORS as exc:
        _logger.debug("otlp event export failed: %s", type(exc).__name__)
        return "failed"
