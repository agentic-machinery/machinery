"""Reconcile independent observations with a provider declaration before terminal publication."""

import re
from pathlib import Path

from lu_machinery.dispatcher import change_capture, change_report, ownership, store


def _alert(key: str, message: str) -> str:
    from lu_machinery.fleet_comms.authority import open_authority_service

    with open_authority_service() as service:
        receipt = service.publish_message(
            sender="dispatcher", body=message, recipients=["claude-cto"],
            idempotency_key="change-audit-" + key,
            provenance={"Source": "dispatcher", "Agent": "dispatcher", "Via": "fleet-comms"},
        )
    return receipt.message_id


def _notify(record: dict, audit: dict) -> None:
    receipts = audit.setdefault("notifications", {})
    if audit["unreported"] or audit["out_of_scope"]:
        key = change_capture.digest([record["task_id"], record["run_nonce"]])
        message = (f"Change audit alert for task {record['task_id']}. "
                   "Inspect unreported and out-of-scope changes in Monitor task detail.")
        if key not in receipts:
            receipts[key] = _alert(key, message)
    for resource in audit["actual"]["protected"]:
        key = change_capture.digest([resource, audit["fingerprints"][resource][1]])
        if key not in receipts:
            receipts[key] = _alert(key, f"Protected resource drift ({resource}). Writer unknown. Check Monitor.")


def _paths(data: dict, key: str, gaps: set[str], *, outside: bool = False) -> set[str]:
    values = data.get(key, [])
    if isinstance(values, list) and all(isinstance(s, str) and (
            change_report.OUTSIDE.fullmatch(s) if outside else change_report.filename(s)) for s in values):
        return set(values)
    gaps.add("invalid_" + key)
    return set()


def _compare(record: dict, audit: dict, files: set[str]) -> None:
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
    audit.update(unreported=sorted(unreported), out_of_scope=sorted(forbidden),
                 alert=bool(unreported or forbidden or actual["protected"]))
    record["change_audit_alert"] = audit["alert"]
    if audit["alert"]:
        try:
            _notify(record, audit)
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
        record["audit_merge_paths"] = paths
        return
    try:
        files = store.read_file_rows(store.record_path(record["task_id"]), "audit_files", audit["actual"]["files"])
        if set(paths).difference(files):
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
    try:
        if placed:
            observed: dict = peer if isinstance(peer, dict) else {"gaps": ["peer_capture_missing"]}
        else:
            observed = change_capture.observe(tree, before, record.get("worktree_start_sha") or
                                              record.get("worktree_base_sha"),
                                              committed=record.pop("audit_committed", None))
        gaps.update(s for s in observed.get("gaps", []) if isinstance(s, str) and change_report.OUTSIDE.fullmatch(s))
        committed = record.pop("audit_committed", None)
        if placed and committed is not None and "dirty" in observed:
            files = _paths(observed, "dirty", gaps).union(committed)
        else:
            files = _paths(observed, "files", gaps)
        files.update(path for path in record.pop("audit_merge_paths", []) if path)
        files.update(drafts or [])
        files.update(record.pop("audit_hidden", []))
        boundary = record.get("write_boundary") or record.get("read_only_boundary") or {}
        receipt_writes = _paths(boundary, "outside_writes", gaps, outside=True)
        tool_writes = _paths(observed, "outside", gaps, outside=True)
        tool_writes.update(record.pop("audit_tool_writes", []))
        outside = receipt_writes | tool_writes
        contained = boundary.get("canary_passed") is True and boundary.get("status") == "ran"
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
        audit["actual"]["protected"] = sorted(k for k, (a, b) in fingerprints.items() if a and b and a != b)
        audit["gaps"] = sorted(gaps)
        _compare(record, audit, files)
    except Exception as exc:
        audit["gaps"].append("capture_failed_" + type(exc).__name__)
    change_report.enforce(record)
