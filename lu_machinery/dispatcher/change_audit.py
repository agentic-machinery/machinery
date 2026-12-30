"""Reconcile independent observations with a provider declaration before terminal publication."""

import os
import re
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from lu_machinery import secret_redactor
from lu_machinery.common import json_depth
from lu_machinery.dispatcher import change_capture, change_report, git, ownership, placement_base, store

_SENDER = "dispatcher"  # not-a-parameter: this component's own name on its messages
_IMMEDIATE = frozenset({"agent.claude", "agent.codex", "agent.gemini", "agent.mcp", "checkout.primary", "checkout.product", "units.system"})


def _alert(key: str, message: str, *, digest: bool = False) -> str:
    """Tell the CTO: alone, or in the notice digest when nothing is due within the hour."""
    from lu_machinery.fleet_comms.authority import DURABLE_CTO_RECIPIENT, open_authority_service

    with open_authority_service() as service:
        if digest:
            return service.publish_notice(
                sender=_SENDER, recipient=DURABLE_CTO_RECIPIENT, body=message, idempotency_key="change-audit-" + key,
            ).message_id
        receipt = service.publish_message(
            sender=_SENDER, body=message, recipients=[DURABLE_CTO_RECIPIENT],
            idempotency_key="change-audit-" + key,
            provenance={"Source": "dispatcher", "Agent": "dispatcher", "Via": "fleet-comms"},
        )
    return receipt.message_id


def _notify_drift(resource: str, key: str, info: dict | None, record: dict) -> str:
    span, raw = (info.get("span"), info.get("files")) if isinstance(info, dict) else (None, None)
    times = (sorted(f"{t:%Y-%m-%d %H:%M}" for v in (span if isinstance(span, list) else []) if (t := (datetime.fromtimestamp(v, UTC) if type(v) is int and 0 < v < 2**35 else store.parse_utc_timestamp(v))))
             or sorted(f"{t:%Y-%m-%d %H:%M}" for v in (record.get("started_at"), record.get("finished_at")) if (t := store.parse_utc_timestamp(v))))
    win = "unknown window" if not times else f"{times[0]} UTC" if times[0] == times[-1] else f"{times[0]}..{times[-1][11:] if times[0][:10] == times[-1][:10] else times[-1]} UTC"
    names = [secret_redactor.redact_text(re.sub(r"[\r\n\t]+", " ", Path(n).name).encode("utf-8", "replace").decode()) or "" for n in (raw[:10] if isinstance(raw, list) else []) if isinstance(n, str) and n]
    total = info["total"] if isinstance(info, dict) and type(info.get("total")) is int else len(names)
    files = f": {', '.join(names)}{f' (+{total - len(names)} more)' if total > len(names) else ''}" if names else ""
    message, digest = f"Protected resource drift ({resource}, {win}){files}. Writer unknown. Check Monitor.", resource not in _IMMEDIATE
    alert_key, note = change_capture.digest([key, message]), store.tasks_dir().parent / "change-audit" / "drift-notices.json"
    try:
        with git._file_lock(note.with_suffix(".lock"), busy_message="drift notice lock busy", timeout=git.WORKTREE_LOCK_TIMEOUT, create_parent=True):
            try:
                dir_fd = os.open(note.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    with os.fdopen(store.safe_open_below(dir_fd, note.name, os.O_RDONLY), "rb") as stream:
                        s = json_depth.loads(stream.read().decode("utf-8"), max_depth=store._JSON_MAX_DEPTH)
                finally:
                    os.close(dir_fd)
                seen: dict[str, str] | None = dict(s) if isinstance(s, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in s.items()) else {}
            except (OSError, ValueError, RecursionError) as exc:
                seen = {} if isinstance(exc, (FileNotFoundError, ValueError, RecursionError)) else None
            if seen and key in seen:
                return seen[key]
            receipt = _alert(alert_key, message, digest=digest)
            if seen is not None:
                with suppress(OSError):
                    placement_base._write_json(note, dict(list((seen | {key: receipt if isinstance(receipt, str) else ""}).items())[-256:]), root=note.parent)
            return receipt
    except (OSError, TimeoutError):
        return _alert(alert_key, message, digest=digest)


def _notify(record: dict, audit: dict, drift: dict | None = None) -> None:
    receipts = audit.setdefault("notifications", {})
    if audit["unreported"] or audit["out_of_scope"] or audit["inventory_incomplete"]:
        key = change_capture.digest([record["task_id"], record["run_nonce"]])
        message = (f"Change audit alert for task {record['task_id']}. "
                   "Inspect change discrepancies and inventory gaps in Monitor task detail.")
        if key not in receipts:
            receipts[key] = _alert(key, message, digest=True)  # the task has ended; the Monitor keeps the discrepancy
    for resource in audit["actual"]["protected"]:
        key = change_capture.digest([resource, *audit["fingerprints"][resource]])
        if key not in receipts:
            receipts[key] = _notify_drift(resource, key, drift.get(resource) if isinstance(drift, dict) else None, record)


def _paths(data: dict, key: str, gaps: set[str], *, outside: bool = False) -> set[str]:
    values = data.get(key, [])
    valid = set()
    for entry in values if isinstance(values, list) else [None]:
        if isinstance(entry, str) and (change_report.OUTSIDE.fullmatch(entry) if outside else change_report.filename(entry)):
            valid.add(entry)
        else:
            gaps.add("invalid_" + key)
    return valid


def _compare(record: dict, audit: dict, files: set[str], drift: dict | None = None) -> None:
    actual = audit["actual"]
    report = audit["reported"] or {}
    outside = set(actual["outside"])
    unreported = (files - set(report.get("files", []))) | (outside - set(report.get("outside", [])))
    try:
        owned = ownership.effective_scope(record)
        forbidden = set(ownership.outside_owned(files, owned)) if owned else set()
    except (ValueError, TypeError):
        forbidden = files.copy()
        audit["gaps"].append("invalid_scope")
    if record.get("mode") == "read-only" or "orchestrator" in record:
        forbidden = files.copy()
    # Checkout grants never grant permission to mutate a host resource.
    forbidden.update(outside)
    forbidden.update(report.get("outside", []))
    actual["files"] = sorted(files)
    incomplete = bool(set(audit["gaps"]) & {"invalid_files", "invalid_dirty", "checkout_inventory_incomplete",
                                           "peer_capture_too_large", "invalid_outside", "invalid_outside_writes"})
    audit.update(unreported=sorted(unreported), out_of_scope=sorted(forbidden), inventory_incomplete=incomplete,
                 alert=bool(unreported or forbidden or actual["protected"] or incomplete))
    record["change_audit_alert"] = audit["alert"]
    if audit["alert"]:
        try:
            _notify(record, audit, drift)
        except Exception as exc:
            audit["notification_error"] = type(exc).__name__
            audit["gaps"].append("alert_delivery_failed")
    for field, obj, key in (("files", actual, "files"), ("unreported", audit, "unreported"),
                            ("out_of_scope", audit, "out_of_scope")):
        obj[key] = store.compact_file_rows(store.record_path(record["task_id"]), "audit_" + field, obj[key])


def merged(record: dict, paths: list[str]) -> None:
    """Include the forge evidence if the task reset its branch or merged after exit."""
    paths = [path for path in paths if path]
    audit = record.get("change_audit")
    if audit is None:
        record["audit_committed"] = paths
        return
    try:
        path = store.record_path(record["task_id"])
        if "unverified_range" in audit["gaps"]:
            files = store.read_file_rows(path, "audit_working", audit["working"])
            audit["gaps"].remove("unverified_range")
            del audit["working"]
        else:
            files = store.read_file_rows(path, "audit_files", audit["actual"]["files"])
        _compare(record, audit, set(files).union(paths))
    except (OSError, ValueError):
        audit["gaps"].append("merge_evidence_unavailable")


def settle(record: dict, tree: Path, *, placed: bool, drafts: list[str] | None = None) -> None:
    """Never let an unavailable probe lose the terminal record or manufacture a clean observation."""
    reported = record.pop("changes_report", None)
    before = record.pop("audit_before", {})
    peer = record.pop("audit_peer", None)
    gaps: set[str] = set()
    audit = {"reported": reported, "actual": {"files": [], "outside": [], "protected": []},
             "unreported": [], "out_of_scope": [], "alert": False, "gaps": []}
    record["change_audit"] = audit
    committed = record.pop("audit_committed", None)
    try:
        if placed:
            observed: dict = peer if isinstance(peer, dict) else {"gaps": ["peer_capture_missing"]}
        elif not before and not record.get("provider_started_at") and record.get("status") in {"failed", "rate_limited"}:
            # Admission refused before the baseline. Do not start a Git probe or attribute setup files.
            observed = {"gaps": ["provider_not_started"]}
        else:
            observed = change_capture.observe(tree, before, record.get("worktree_start_sha") or
                                              record.get("worktree_base_sha"),
                                              committed=committed)
        gaps.update(s for s in observed.get("gaps", []) if isinstance(s, str) and change_report.OUTSIDE.fullmatch(s))
        working = _paths(observed, "dirty", gaps).union(drafts or [], record.pop("audit_hidden", []))
        files = _paths(observed, "files", gaps)
        if committed is None and files - working and record.get("mode") == "workspace-write":
            # A failed landing can still have a published head. Use the same trusted upstream as delivery.
            try:
                _, start = ownership.task_base_and_start(record)
                head = observed["head"]
                with git.ownership_git(dict(record, head_sha=head)) as run:
                    upstream = run("rev-parse", "--verify", "refs/heads/upstream^{commit}")
                    committed = ownership.delivered_paths(run, head, upstream, start, commits_expected=True,
                                                          record=record)
            except Exception:
                # A subsequent forge receipt replaces the provisional commit range, never the dirty edits.
                gaps.add("unverified_range")
                audit["working"] = store.compact_file_rows(store.record_path(record["task_id"]),
                                                           "audit_working", sorted(working))
        if committed is not None:
            files = {path for path in committed if path}
        files.update(working)
        boundary = record.get("write_boundary") or record.get("read_only_boundary") or {}
        receipt_writes = _paths(boundary, "outside_writes", gaps, outside=True)
        tool_writes = _paths(observed, "outside", gaps, outside=True)
        tool_writes.update(record.pop("audit_tool_writes", []))
        outside = receipt_writes | tool_writes
        canary = boundary.get("canary")
        passed = boundary.get("canary_passed") is True or (isinstance(canary, dict) and canary.get("passed") is True)
        contained = passed and boundary.get("status") == "ran"
        audit["write_boundary"] = {
            "contained": contained, "receipt_writes": sorted(receipt_writes), "tool_writes": sorted(tool_writes),
        }
        if not contained:
            gaps.add("outside_coverage_partial")
        fingerprints = {}
        for key, pair in observed.get("fingerprints", {}).items():
            if (change_report.OUTSIDE.fullmatch(key) and isinstance(pair, list) and len(pair) == 2
                    and all(v is None or (isinstance(v, str) and re.fullmatch("absent|[0-9a-f]{64}", v)) for v in pair)):
                fingerprints[key] = pair
            else:
                gaps.add("invalid_fingerprint")
        audit["fingerprints"] = fingerprints
        audit["actual"]["outside"] = sorted(outside)
        forwarded = _paths(observed, "fast_forwarded", gaps, outside=True)
        audit["actual"]["protected"] = sorted(k for k, (a, b) in fingerprints.items()
                                              if a and b and a != b and k not in forwarded)
        audit["gaps"] = sorted(gaps)
        _compare(record, audit, files, observed.get("drift") if isinstance(observed.get("drift"), dict) else None)
    except Exception:
        audit["gaps"].append("capture_failed")
    change_report.enforce(record)
