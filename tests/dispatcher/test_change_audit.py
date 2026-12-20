"""Settlement must not mistake a declaration for observation, or observation for authority."""

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from lu_machinery.dispatcher import change_audit, change_capture, change_report, worker
from tests.dispatcher.conftest import run_git
from tests.helpers.product_tree import configured_roots as configured_roots


def test_success_without_terminal_report_refused_before_reap(sandbox):
    result = sandbox.cli("dispatch", "--agent", "sol", "--model", "echo", "--mode", "read-only",
                         "--prompt", "omit change report")
    record = sandbox.settle(result.stdout.splitlines(), expected=1)
    assert record["status"] == "failed"
    assert record["error"] == change_report.MISSING
    assert record["change_audit"]["reported"] is None


@pytest.mark.parametrize("line", [
    "none", '"none"\nmore', '{"files":[]}', '{"files":[],"outside":[]}', '{"files":["../x"],"outside":[]}',
    '{"files":["a"],"outside":["/private"]}', '{"files":["a"],"outside":[],"outside":[]}',
    '"none"\nchanges: "none"',
])
def test_malformed_report_cannot_be_rescued_by_late_merge(line):
    row = {"task_id": "audit", "status": "failed", "error": "initial", "merged_delivery_recheck_until": "future"}
    change_report.extract(row, "result\nchanges: " + line)
    row["change_audit"] = {"reported": row["changes_report"]}
    worker._answer_merged_refusal(row, {"paths": []})
    assert row["status"] == "failed"
    assert row["error"] == change_report.MISSING


def test_transport_does_not_redirect_payload_references_or_change_caller_schema():
    source = {"type": "object", "$defs": {"ok": {"const": "yes"}}, "required": ["answer"],
              "properties": {"answer": {"$ref": "#/$defs/ok"}}, "additionalProperties": False}
    wire = Draft202012Validator(change_report.transport(source))
    good = {"payload": {"answer": "yes"}, "changes": "none"}
    wire.validate(good)
    assert not wire.is_valid({"payload": good["payload"]})
    assert not wire.is_valid({**good, "payload": {"answer": "no"}})
    row = {}
    text = change_report.extract(row, json.dumps(good), structured=True)
    assert text and json.loads(text) == good["payload"]
    Draft202012Validator(source).validate(json.loads(text))
    assert row["changes_report"] == {"files": [], "outside": []}


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    run_git(root, "init", "-b", "main")
    run_git(root, "config", "user.email", "test@example.invalid")
    run_git(root, "config", "user.name", "Fixture")
    (root / "old").write_text("one")
    run_git(root, "add", "old")
    run_git(root, "commit", "-m", "start")
    (root / "setup").write_text("not authored")
    protected = tmp_path / "unit"
    protected.write_text("before")
    monkeypatch.setattr(change_capture, "resources", lambda: {"product.data": protected})
    alerts = {}
    monkeypatch.setattr(change_audit, "_alert", lambda key, body: alerts.setdefault(key, body))
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    return root, protected, alerts


def task(root: Path, report="none"):
    return {"task_id": "audit", "run_nonce": "a" * 32, "mode": "workspace-write", "status": "done",
            "agent": "codex", "owned_paths": ["old", "new", "folder"], "audit_before": change_capture.snapshot(root),
            "changes_report": change_report.normalize(report)}


@pytest.mark.parametrize("declare", [True, False])
def test_committed_rename_and_untracked_edit_alert_only_when_omitted(checkout, declare):
    root, _, alerts = checkout
    names = ["folder/a\nb", "new", "old"]
    row = task(root, {"files": names, "outside": []} if declare else "none")
    run_git(root, "mv", "old", "new")
    run_git(root, "commit", "-m", "rename")
    (root / "folder").mkdir()
    (root / names[0]).write_text("added")
    change_audit.settle(row, root, placed=False)
    audit = row["change_audit"]
    assert audit["actual"]["files"] == names
    assert audit["unreported"] == ([] if declare else names)
    assert row["change_audit_alert"] is (not declare)
    assert len(alerts) == int(not declare)


def test_disclosed_out_of_scope_still_alerts_unless_granted_for_this_run(checkout):
    root, _, alerts = checkout
    row = task(root, {"files": ["sibling"], "outside": []})
    granted = dict(row, owned_path_grants=[{"task_id": "audit", "run_nonce": "a" * 32,
                                           "grant_id": "approval", "owned_paths": ["sibling"]}])
    (root / "sibling").write_text("new")
    run_git(root, "add", "sibling")
    change_audit.settle(granted, root, placed=False)
    assert not alerts
    change_audit.settle(row, root, placed=False)
    assert row["change_audit"]["out_of_scope"] == ["sibling"]
    assert len(alerts) == 1


def test_shared_drift_is_deduplicated_and_not_attributed_to_each_worker(checkout):
    root, protected, alerts = checkout
    row = task(root)
    sibling = dict(row, task_id="other")
    protected.write_text("after")
    for record in [row, sibling]:
        change_audit.settle(record, root, placed=False)
        audit = record["change_audit"]
        assert audit["actual"]["protected"] == ["product.data"]
        assert audit["unreported"] == []
        assert len(set(audit["fingerprints"]["product.data"])) == 2
    assert len(alerts) == 1
    assert str(protected) not in json.dumps([alerts, row])


def test_boundary_and_completed_outside_edit_survive_peer_projection(checkout):
    root, host_file, alerts = checkout
    row = dict(task(root), placement={})
    peer = {"files": ["left-behind"], "fingerprints": {}, "gaps": []}
    launch = {"boundary": {"outside_writes": ["service"]}, "change_capture": peer}
    worker._project_placement(row, {"status": "done", "error": None, "launches": {"1": launch}, "current_launch": 1})
    event = {"type": "item.completed", "item": {"type": "file_change", "status": "completed",
                                               "changes": [{"path": str(host_file)}]}}
    change_capture.record_tools(row, json.dumps(event), root)
    change_audit.settle(row, root, placed=True)
    actual = row["change_audit"]["actual"]
    assert actual["files"] == ["left-behind"]
    assert row["change_audit"]["write_boundary"] == {
        "contained": False, "receipt_writes": ["service"], "tool_writes": [change_capture.outside_id(str(host_file))],
    }
    assert actual["outside"] == [change_capture.outside_id(str(host_file)), "service"]
    assert len(alerts) == 1
    assert str(host_file) not in json.dumps([alerts, row])


def test_real_fleet_delivery_for_scope_violation_is_idempotent(tmp_path, monkeypatch):
    from lu_machinery.fleet_comms import authority

    root = tmp_path / "authority"
    monkeypatch.setattr(authority, "open_authority_service", lambda: authority.AuthorityService(root=root))
    first = change_audit._alert("audit-test", "Test disclosure")
    assert change_audit._alert("audit-test", "Test disclosure") == first
    with authority.AuthorityService(root=root) as service:
        assert service.claim_next_delivery("claude-cto", "test") is not None
        assert service.claim_next_delivery("claude-cto", "another") is None


def test_boundary_inventory_is_checked_for_identity_and_does_not_leak_host_paths(tmp_path):
    from lu_machinery.dispatcher import write_boundary

    task_file = tmp_path / "audit.json"
    receipt = {"schema": write_boundary.SCHEMA, "task_id": "audit", "mode": "read-only", "status": "ran",
               "canary": {"passed": True}, "import": {"status": "unchanged"}, "outside_writes": ["service"]}
    path = write_boundary.receipt_file(task_file)
    path.write_text(json.dumps(receipt))
    summary, refusal = write_boundary.verify(task_file, "audit")
    assert not refusal
    assert summary["outside_writes"] == ["service"]
    assert "outside_writes" not in write_boundary.verify(task_file, "another")[0]
    path.write_text(json.dumps(dict(receipt, outside_writes=["/private"])))
    summary, refusal = write_boundary.verify(task_file, "audit")
    assert refusal and "outside_writes" not in summary


def test_verified_delivery_excludes_upstream_files_but_keeps_local_edits(checkout):
    root, _, alerts = checkout
    row = task(root, {"files": ["old"], "outside": []})
    (root / "incoming").write_text("upstream")
    run_git(root, "add", "incoming")
    run_git(root, "commit", "-m", "upstream")
    row["audit_committed"] = []
    (root / "old").write_text("edited")
    change_audit.settle(row, root, placed=False)
    assert row["change_audit"]["actual"]["files"] == ["old"]
    assert not alerts


def test_late_merge_never_creates_a_declaration_for_a_missing_audit():
    record = {"task_id": "audit", "status": "failed", "merged_delivery_recheck_until": "future"}
    worker._answer_merged_refusal(record, {"paths": []})
    assert (record["status"], record["error"]) == ("failed", change_report.MISSING)


def test_absent_probe_cannot_hide_observed_changes_or_claim_complete_coverage(checkout, monkeypatch):
    root, _, alerts = checkout
    record = task(root)
    (root / "old").write_text("different")
    monkeypatch.setattr(change_capture, "resources", lambda: {})
    change_audit.settle(record, root, placed=False)
    assert record["change_audit"]["unreported"] == ["old"]
    assert "protected_resources" in record["change_audit"]["gaps"]
    assert len(alerts) == 1


def test_deep_tool_events_do_not_hide_a_later_completed_edit(tmp_path):
    path = tmp_path / "host-file"
    event = {"type": "item.completed", "item": {"type": "file_change", "status": "completed",
                                               "changes": [{"path": str(path)}]}}
    deep = json.dumps(event).replace("host-file", "untrusted")[:-1] + ',"nested":' + "[" * 513 + "]" * 513 + "}"
    stream = deep + "\n" + json.dumps(event)
    assert change_capture.tool_writes("codex", stream, tmp_path / "task") == {change_capture.outside_id(str(path))}
