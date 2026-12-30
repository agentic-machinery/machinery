"""Delivery observation and write-settle scope checks."""

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from jsonschema import Draft202012Validator

from lu_machinery.dispatcher import change_audit, change_capture, change_report, cli, git, ownership, worker
from lu_machinery.dispatcher.types import TaskSpec
from tests.dispatcher.conftest import MERGED, run_git
from tests.helpers.product_tree import configured_roots  # noqa: F401


@pytest.mark.parametrize(
    ("model", "push_state", "ahead", "dirty"),
    [
        ("pushed", "pushed", 1, False),
        ("unpushed", "unpushed", 1, False),
        ("dirty", "unpushed", 0, True),
    ],
)
def test_delivery_observes_actual_remote_and_dirty_worktree(sandbox, model, push_state, ahead, dirty):
    record = sandbox.settle(sandbox.dispatch(model, "--mode", "workspace-write"), expected=0 if model == "pushed" else 1)
    assert record["push_state"] == push_state
    assert record["commits_ahead"] == ahead
    assert record["worktree_dirty_on_exit"] is dirty
    assert "closeout" not in record  # An actual unmerged dispatch must never trigger merge cleanup.
    assert (record["worktree_disposition"] == "removed") is (push_state == "pushed" or dirty)
    if record["worktree_disposition"] == "removed":
        # Settlement removed the published or scratch-only worktree; re-attach it at its head for the probes below.
        run_git(sandbox.repo, "worktree", "add", "-b", record["worktree_branch"], record["cwd"], record["head_sha"])
    assert record["head_sha"] == run_git(Path(record["cwd"]), "rev-parse", "HEAD")
    if push_state == "pushed":
        assert (
            record["remote_head_sha"]
            == run_git(sandbox.repo, "ls-remote", "origin", f"refs/heads/{record['worktree_branch']}").split()[0]
        )
        # A stale tracking ref must not be mistaken for the actual remote branch.
        run_git(sandbox.remote, "update-ref", "-d", f"refs/heads/{record['worktree_branch']}")
        probe = TaskSpec(
            record["task_id"],
            "codex",
            "echo",
            None,
            "workspace-write",
            Path(record["cwd"]),
            Path(record["prompt_file"]),
            Path(record["result_file"]),
        )
        observed = git.snapshot_delivery(probe, record)
        assert observed["push_state"] == "unpushed"
        run_git(probe.worktree, "remote", "set-url", "origin", str(sandbox.tasks / "missing-remote"))
        assert (
            git.snapshot_delivery(probe, record)["push_state"]
            == "unknown"
        )


def test_delivery_snapshot_does_not_execute_worker_git_config(sandbox):
    """The supervisor must not execute worker-controlled Git configuration."""
    worktree = sandbox.repo.parent / "worker"
    head = run_git(sandbox.repo, "rev-parse", "HEAD")
    run_git(sandbox.repo, "worktree", "add", "-b", "delivery", str(worktree), head)
    run_git(worktree, "push", "origin", "delivery")
    run_git(sandbox.repo, "config", "extensions.worktreeConfig", "true")
    marker = sandbox.repo.parent / "fsmonitor-executed"
    run_git(worktree, "config", "--worktree", "core.fsmonitor", f'touch "{marker}"')
    probe = TaskSpec("snapshot", "codex", "echo", None, "workspace-write", worktree,
                     worktree / "prompt", worktree / "result")
    observed = git.snapshot_delivery(probe, {
        "task_id": "snapshot", "worktree_base_sha": head, "worktree_branch": "delivery",
        "worktree_remote_url": str(sandbox.remote),
    })
    assert not marker.exists(), "the supervisor executed the worker's fsmonitor command"
    assert observed["push_state"] == "pushed"
    assert observed["head_sha"] == observed["remote_head_sha"] == head
    assert observed["commits_ahead"] == 0
    assert observed["worktree_dirty_on_exit"] is False


@pytest.mark.parametrize("model,mode,owned,state,cause", [
    ("pushed", "workspace-write", ["other/"], "no_deliverable", "outside_owned_paths: delivered.txt"),
    ("pushed", "workspace-write", ["delivered.txt"], "done", None),
    ("pushed-nested", "workspace-write", ["src/*.txt"], "done", None),
    ("pushed", "workspace-write", ["delivered"], "no_deliverable", "outside_owned_paths: delivered.txt"),
    ("pushed-nested", "workspace-write", ["src/"], "done", None),
    ("pushed-dirty", "workspace-write", [], "no_deliverable", "worktree_dirty_or_unknown"),
    ("echo", "read-only", [], "done", None),
    ("dirty", "read-only", [], "done", None),
    ("pushed", "read-only", [], "done", None),
])
def test_settle_rejects_out_of_scope_or_unpublished_write_delivery(sandbox, model, mode, owned, state, cause):
    """A provider's successful response cannot hide scope violations or undelivered work."""
    flags = [flag for path in owned for flag in ("--owned-path", path)]
    record = sandbox.settle(sandbox.dispatch(model, "--mode", mode, *flags), expected=0 if state == "done" else 1)
    assert record["status"] == state
    assert record["owned_paths"] == owned
    assert record["research_owned_paths"] == []
    assert record["error"] == cause
    assert record.get("no_deliverable_reason") == cause
    assert record["returncode"] == 0
    assert Path(record["result_file"]).read_text() == "literal final response"


def test_v2_record_without_owned_paths_remains_readable(sandbox):
    record = sandbox.settle(sandbox.dispatch())
    record.pop("owned_paths", None)
    (sandbox.tasks / f"{record['task_id']}.json").write_text(json.dumps(record))
    assert json.loads(sandbox.cli("status", record["task_id"]).stdout)["status"] == "done"


@pytest.mark.parametrize("owned", [None, []])
@pytest.mark.parametrize("model,cause", [
    ("pushed", None), ("dirty", "worktree_dirty_or_unknown"),
    ("unpushed", "work_not_pushed_or_unknown"), ("echo", "no_commits_no_changes"),
])
def test_write_settle_without_ownership(delivery_settle, owned, model, cause):
    _, settle = delivery_settle
    result = settle(model, owned)
    assert result["status"] == ("no_deliverable" if cause else "done")
    assert result["error"] == cause
    assert ("owned_paths" in result) is (owned is not None)


@pytest.mark.parametrize("model,status,error", [
    ("fail", "failed", "provider exited unsuccessfully"),
    ("cancel", "cancelled", "cancelled by client"),
    ("blocked", "timeout", "process deadline exceeded"),
    ("crash", "crashed", "provider exited unsuccessfully"),
])
def test_unsuccessful_settle_preserves_cause_with_outside_commit(delivery_settle, model, status, error):
    record, settle = delivery_settle
    tree = Path(record["cwd"])
    (tree / "outside.txt").write_text("outside\n")
    run_git(tree, "add", "outside.txt")
    run_git(tree, "commit", "-m", "outside scope")
    result = settle(model)
    assert (result["status"], result["error"]) == (status, error)
    assert "no_deliverable_reason" not in result


def test_delivered_paths_exclude_commits_reachable_from_default_branch(sandbox, delivery_settle):
    """Merging origin's default branch into a stack cannot charge its paths to the task."""
    record, settle = delivery_settle
    tree = Path(record["cwd"])
    (tree / "delivered.txt").write_text("owned delivery\n")
    run_git(tree, "add", "delivered.txt")
    run_git(tree, "commit", "-m", "owned delivery")

    (sandbox.repo / "upstream.txt").write_text("upstream delivery\n")
    run_git(sandbox.repo, "add", "upstream.txt")
    run_git(sandbox.repo, "commit", "-m", "default branch change")
    run_git(sandbox.repo, "push", "origin", "main")
    run_git(tree, "remote", "set-head", "origin", "-d")
    run_git(tree, "merge", "--no-edit", "origin/main")
    run_git(tree, "push", "origin", "HEAD")

    result = settle()
    assert result["error"] is None
    assert result["status"] == "done"
    ref = result["remote_ref"]
    updates = f"{ref} {result['head_sha']} {ref} {'0' * len(result['head_sha'])}\n"
    paths = ownership._pushed_paths(ownership._local_git(tree), record, updates)
    assert set(paths) - {""} == {"delivered.txt"}

    (tree / "upstream.txt").write_text("worker edit\n")
    run_git(tree, "add", "upstream.txt")
    run_git(tree, "commit", "-m", "worker outside scope")
    run_git(tree, "push", "origin", "HEAD")
    result = settle()
    assert (result["status"], result["error"]) == ("no_deliverable", "outside_owned_paths: upstream.txt")


@pytest.mark.parametrize("history", ["merged", "restored", "rename-in", "rename-out", "deleted"])
def test_scope_checks_each_own_commit(sandbox, delivery_settle, history, monkeypatch):
    record, settle = delivery_settle
    tree = Path(record["cwd"])
    if history == "merged":
        run_git(tree, "commit", "--allow-empty", "-m", "worker before upstream")
    if history != "restored":
        source = "delivered.txt" if history == "rename-out" else "outside.txt"
        (sandbox.repo / source).write_text("upstream\n")
        run_git(sandbox.repo, "add", source)
        run_git(sandbox.repo, "commit", "-m", "upstream")
        run_git(sandbox.repo, "push", "origin", "main")
        run_git(tree, "merge", "--no-edit", "main")
    if history.startswith("rename"):
        run_git(tree, "mv", source, "delivered.txt" if history == "rename-in" else "outside.txt")
    elif history == "deleted":
        run_git(tree, "rm", "outside.txt")
    else:
        (tree / "delivered.txt").write_text("delivery\n")
        if history == "restored":
            (tree / "outside.txt").write_text("outside\n")
            run_git(tree, "add", ".")
            run_git(tree, "commit", "-m", "temporary outside path")
            run_git(tree, "rm", "outside.txt")
    run_git(tree, "add", ".")
    run_git(tree, "commit", "-m", "worker delivery")
    run_git(tree, "push", "origin", "HEAD")
    result = settle()
    if history == "rename-in":
        # Force rename detection before the guard's explicit --no-renames override.
        original = git._verification_git
        monkeypatch.setattr(git, "_verification_git", lambda path, command, *args, **kw:
                            original(path, command, *(("-M",) if command == "log" else ()), *args, **kw))
        result["status"] = "done"
        worker._enforce_delivery(result)
    assert result["status"] == ("done" if history == "merged" else "no_deliverable")
    assert result["error"] == (None if history == "merged" else "outside_owned_paths: outside.txt")


@pytest.mark.parametrize(
    ("repo_key", "mode", "pr_state", "closeout_code"),
    [
        pytest.param("public", "workspace-write", "MERGED", 0, id="merged-settlement-omits-closeout"),
        pytest.param("machinery", "workspace-write", "MERGED", 0, id="wrong-repository-root"),
        pytest.param("public", "workspace-write", "OPEN", 0, id="unmerged-triggers-closeout"),
        pytest.param("public", "read-only", "MERGED", 0, id="read-only-triggers-closeout"),
        pytest.param("public", "workspace-write", "MERGED", 1, id="nonzero-closeout-hidden"),
    ],
)
def test_settlement_closes_only_merged_delivery_after_worktree_disposition(
    merged_delivery_world, monkeypatch, tmp_path, capsys, repo_key, mode, pr_state, closeout_code,
):
    """Defect classes: omitted, misrouted, premature, hidden-failure and duplicate settlement closeout.

    New cases approved by claude-cto, message_f413e45fe3914a1fa0ae103efbb27d8b.
    """
    world = merged_delivery_world
    slug = "learn-ukrainian/machinery" if repo_key == "machinery" else "learn-ukrainian/learn-ukrainian.github.io"
    root = tmp_path / repo_key
    root.mkdir()
    record = world.record
    nonce = "f" * 30
    record.update(repo=repo_key, mode=mode, commits_ahead=1, worktree_remote_url=f"https://github.com/{slug}.git",
                  schema_version=2, run_nonce=nonce)
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    task_path = tmp_path / "merge-probe.json"

    def wait_result(expected_exit):
        task_path.write_text(json.dumps(record))
        assert cli.main(["wait", "merge-probe", "--run-nonce", nonce]) == expected_exit
        return json.loads(capsys.readouterr().out)

    has_merge = mode == "workspace-write" and pr_state == "MERGED"
    world.listed = [{"number": 78, "isCrossRepository": False, "headRefName": record["worktree_branch"]}]
    world.prs[78] = {**MERGED, "state": pr_state, "headRefOid": record["head_sha"]}
    world.files[78] = ["docs/owned.md"]
    request = {"pr": 78, "repo": slug, "repo_root": str(root)}
    monkeypatch.setattr(git, "resolve_repo", lambda key: (root, {"github": slug}) if key == repo_key else None)
    monkeypatch.setattr(worker, "_stop_task_services", lambda _: None)
    monkeypatch.setattr(worker, "_settle_task_scratch", lambda _record, **_kwargs: None)
    events = []
    disposition = "retained"

    def reap(current, **_):
        assert "closeout" not in current
        events.append(disposition)
        current.update(worktree_disposition=disposition,
                       worktree_disposition_reason="clean" if disposition == "removed" else "provider_processes_alive")

    def closeout(actual):
        assert record["worktree_disposition"] == "removed"
        assert actual == request
        events.append("closeout")
        return {"pr": 78, "returncode": closeout_code, "stdout": "closeout receipt", "stderr": ""}

    monkeypatch.setattr(worker, "_reap_worktree", reap)
    runner = Mock(side_effect=closeout)
    monkeypatch.setattr(worker, "_run_merge_closeout", runner)
    # A temporarily retained tree must not poison the receipt before the existing reap pass removes it.
    worker._reap_settled(record)
    assert events == ["retained"]
    assert "closeout" not in record
    assert (record["status"], record["error"]) == ("done", None)
    runner.assert_not_called()
    waited = wait_result(0)
    assert "closeout" not in waited
    if has_merge:
        assert waited["delivery_merge_sha"] == "c" * 40
        assert waited["worktree_disposition"] == "retained"
        assert waited["closeout_missing_reason"] == "provider_processes_alive"
    else:
        assert "delivery_merge_sha" not in waited
        assert "closeout_missing_reason" not in waited
    events.clear()
    disposition = "removed"
    worker._reap_settled(record)
    waited = wait_result(closeout_code)
    assert waited["worktree_disposition"] == "removed"
    assert "closeout_missing_reason" not in waited
    if not has_merge:
        assert events == ["removed"]
        assert "closeout" not in waited
        runner.assert_not_called()
    else:
        assert events == ["removed", "closeout"]
        runner.assert_called_once_with(request)
        assert waited["delivery_merge_sha"] == "c" * 40
        assert waited["closeout"] == {"pr": 78, "returncode": closeout_code, "stdout": "closeout receipt", "stderr": ""}
    # Merged delivery stays done; a failed closeout receipt fails the wait instead (wait_result's exit, #1953).
    assert (waited["status"], waited["error"]) == ("done", None)


@pytest.mark.parametrize("model,mode,line", [
    ("echo", "read-only", None), ("pushed", "workspace-write", None),
    ("echo", "read-only", "changes: none"), ("pushed", "workspace-write", 'changes: {"files":["/private"]}'),
])
def test_bad_change_report_never_fails_a_verified_deliverable(sandbox, model, mode, line):
    """Defect class: a sealed reply or a pushed commit was recorded as failed only for its closing changes line."""
    # The stub adds its valid report last, so a body that already holds a changes line makes the report invalid.
    prompt = "omit change report" if line is None else "literal reply\n" + line
    result = sandbox.cli("dispatch", "--agent", "sol", "--model", model, "--mode", mode, "--prompt", prompt)
    record = sandbox.settle(result.stdout.splitlines())
    assert (record["status"], record["error"]) == ("done", None)
    assert record["changes_report_warning"] == change_report.MISSING
    assert record["change_audit"]["reported"] is None
    assert Path(record["result_file"]).read_text().startswith(prompt)
    if mode == "workspace-write":
        assert record["push_state"] == "pushed"


BAD_REPORTS = [
    "none", '"none"\nmore', '{"files":[]}', '{"files":["../x"],"outside":[]}',
    '{"files":["a"],"outside":[""]}', '{"files":["a"],"outside":[],"outside":[]}',
    '"none"\nchanges: "none"',
]


@pytest.mark.parametrize("line,report", [
    ('{"files":[],"outside":[]}', {"files": [], "outside": []}),
    ('{"files":["a"],"outside":["pr:12","github:owner/repo#12"]}',
     {"files": ["a"], "outside": [change_capture.outside_id("github:owner/repo#12"), "pr:12"]}),
])
def test_report_in_the_form_the_instruction_allows_is_accepted(line, report):
    """Defect class: the parser refused two empty arrays and IDs whose characters the instruction never limited."""
    row = {"status": "done"}
    assert change_report.extract(row, "result\nchanges: " + line) == "result"
    assert row["changes_report"] == report
    assert "letters, digits and _ . : - only" in change_report.TEXT


def test_outside_path_in_a_report_is_opaque_and_never_hides_an_undeclared_change(checkout):
    """Defect class: accepting a loose outside name leaks a host path or silences what the task left out."""
    root, host_file, alerts = checkout
    row = task(root, {"files": ["new"], "outside": [str(host_file)]})
    (root / "new").write_text("declared")
    (root / "folder").mkdir()
    (root / "folder" / "a").write_text("undeclared")
    change_audit.settle(row, root, placed=False)
    audit = row["change_audit"]
    assert audit["reported"]["outside"] == audit["out_of_scope"] == [change_capture.outside_id(str(host_file))]
    assert audit["unreported"] == ["folder/a"]
    assert len(alerts) == 1
    assert str(host_file) not in json.dumps([alerts, row])


@pytest.mark.parametrize("line", BAD_REPORTS)
@pytest.mark.parametrize("status", ["failed", "no_deliverable"])
def test_merged_pull_request_is_done_whatever_the_change_report(checkout, status, line):
    """Defect class: a bad report closed the merged recheck, so work that merged after exit stayed failed."""
    root, _, _ = checkout
    row = dict(task(root), status=status, error="work_not_pushed_or_unknown", merged_delivery_recheck_until="future")
    change_report.extract(row, "result\nchanges: " + line)
    change_audit.settle(row, root, placed=False)
    assert "changes_report_warning" not in row  # nothing delivered yet: the refusal is the record's story
    merged = {"repo": "owner/repo", "number": 7, "merge_sha": "c" * 40, "paths": ["old"]}
    worker._record_delivery(row, merged)
    worker._answer_merged_refusal(row, merged)
    assert (row["status"], row["error"], row["delivery_merge_sha"]) == ("done", None, "c" * 40)
    assert row["changes_report_warning"] == change_report.MISSING


def test_refused_late_merge_carries_no_delivery_warning():
    """Defect class: a merge outside the owned paths is refused, yet its record reads like a delivery with a warning."""
    row = {"task_id": "audit", "run_nonce": "a" * 32, "status": "failed", "owned_paths": ["old"],
           "merged_delivery_recheck_until": "future"}
    worker._answer_merged_refusal(row, {"paths": ["elsewhere"]})
    assert (row["status"], row["error"]) == ("no_deliverable", "outside_owned_paths: elsewhere")
    assert "changes_report_warning" not in row


def test_report_without_a_reply_is_not_a_read_only_deliverable():
    """Defect class: once a bad report no longer fails a task, a reply holding only that line would count as done."""
    row = {"mode": "read-only"}
    assert change_report.extract(row, 'changes: "none"') == ""
    row = {"mode": "workspace-write"}  # its commit is the deliverable, so its reply is kept
    assert change_report.extract(row, 'changes: "none"') == 'changes: "none"'


@pytest.mark.parametrize("changes", [
    "", ',"changes":null', ',"changes":"no"', ',"changes":{"files":["a"]}', ',"changes":{"files":["a"],"outside":[NaN]}',
    ',"changes":{"files":["a"],"outside":[],"outside":[]}',
])
def test_bad_structured_change_report_keeps_the_payload(changes):
    """Defect class: a bad sibling report left the envelope in place, and the payload then failed its own schema."""
    row = {}
    assert json.loads(change_report.extract(row, '{"payload":{"answer":"yes"}' + changes + "}", structured=True)) == {"answer": "yes"}
    assert row["changes_report"] is None


@pytest.mark.parametrize("text", [
    '{"payload":{"a":1,"a":2},"changes":"none"}', '{"payload":1,"payload":2,"changes":"none"}',
    '{"payload":1,"kind":"x"}', '{"answer":"yes"}',
])
def test_ambiguous_structured_payload_is_never_unwrapped(text):
    """Defect class: tolerance for a bad report silently picks one of two payloads or unwraps the caller's object."""
    row = {}
    assert change_report.extract(row, text, structured=True) == text
    assert row["changes_report"] is None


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
    record_alert = change_audit._alert
    monkeypatch.setattr(change_audit, "_alert", lambda key, body, **_: record_alert(key, body))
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


def test_only_guard_and_agent_config_drift_reaches_the_coordinator_alone(tmp_path, monkeypatch):
    """Defect class: routine protected drift (units.user, product data) interrupts the coordinator, or guard/agent/system config drift waits."""
    from lu_machinery.fleet_comms import authority

    monkeypatch.setattr(authority, "open_authority_service", lambda: authority.AuthorityService(root=tmp_path / "plane"))
    change_audit._notify({"task_id": "work", "run_nonce": "n",
                          "started_at": "2026-12-30T03:18:00+00:00", "finished_at": "2026-12-30T03:23:00+00:00"}, {
        "unreported": ["a"], "out_of_scope": [], "inventory_incomplete": False,
        "actual": {"protected": ["agent.claude", "checkout.primary", "checkout.product", "product.data", "units.system", "units.user"]},
        "fingerprints": {
            "agent.claude": ["a" * 64, "b" * 64],
            "checkout.primary": ["1" * 64, "2" * 64],
            "checkout.product": ["3" * 64, "4" * 64],
            "product.data": ["c" * 64, "d" * 64],
            "units.system": ["5" * 64, "6" * 64],
            "units.user": ["e" * 64, "f" * 64],
        },
    })
    with authority.AuthorityService(root=tmp_path / "plane") as service:
        by_kind: dict[str, list[str]] = {}
        for lease in service.claim_deliveries("claude-cto", "test", lease_seconds=60, max_attempts=3):
            kind = service.get_message(lease.delivery.message_id).kind
            by_kind.setdefault(kind, []).append(service.read_message_body(lease.delivery.message_id))
    assert set(by_kind) == {"message", authority.NOTICE_DIGEST_KIND}
    immediate = "\n".join(by_kind["message"])
    digest_body = "\n".join(by_kind[authority.NOTICE_DIGEST_KIND])
    for name in ("agent.claude", "checkout.primary", "checkout.product", "units.system"):
        assert f"Protected resource drift ({name}" in immediate
        assert name not in digest_body
    assert "units.user" not in immediate and "product.data" not in immediate
    assert "Change audit alert for task work" in digest_body
    assert "Protected resource drift (units.user" in digest_body
    assert "Protected resource drift (product.data" in digest_body


def _setup_units_replay(tmp_path, monkeypatch, file_count=6):
    from lu_machinery.fleet_comms import authority

    root = tmp_path / "repo"
    root.mkdir()
    run_git(root, "init", "-b", "main")
    run_git(root, "config", "user.email", "test@example.invalid")
    run_git(root, "config", "user.name", "Fixture")
    (root / "old").write_text("one")
    run_git(root, "add", "old")
    run_git(root, "commit", "-m", "start")
    units = tmp_path / "home" / ".config" / "systemd" / "user"
    units.mkdir(parents=True)
    for name in ("keep-a.service", "keep-b.service"):
        (units / name).write_text("unchanged-secret")
    changed = [f"t3-seat-{i:02d}.service" for i in range(1, file_count + 1)]
    for name in changed:
        (units / name).write_text("before-secret")
    monkeypatch.setattr(change_capture, "resources", lambda: {"units.user": units})
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    plane = tmp_path / "plane"
    monkeypatch.setattr(authority, "open_authority_service", lambda: authority.AuthorityService(root=plane))
    return root, units, changed, plane


def _claim_all(plane: Path) -> list[tuple[str, str]]:
    from lu_machinery.fleet_comms import authority

    with authority.AuthorityService(root=plane) as service:
        items = []
        for lease in service.claim_deliveries("claude-cto", "test", lease_seconds=60, max_attempts=3):
            items.append((service.get_message(lease.delivery.message_id).kind,
                          service.read_message_body(lease.delivery.message_id)))
            service.acknowledge_delivery(lease.delivery.delivery_id, worker_id="test", fence_token=lease.fence_token)
        return items


def test_replay_eleven_tasks_one_change_of_six_units_sends_one_digest_notice(tmp_path, monkeypatch):
    """AC-01: 11 running tasks seeing one change of six unit files emit 1 digest notice and 11 drift records."""
    from lu_machinery.fleet_comms import authority

    root, units, changed, plane = _setup_units_replay(tmp_path, monkeypatch, file_count=6)
    records = [
        dict(task(root), task_id=f"task-{i}", run_nonce=f"{i:032x}",
             started_at="2026-12-30T03:15:00+00:00", finished_at=f"2026-12-30T03:{23 + i:02d}:00+00:00")
        for i in range(11)
    ]
    start_ts = int(datetime(2026, 12, 30, 3, 19, tzinfo=UTC).timestamp())
    for offset, name in enumerate(changed):
        target = units / name
        target.write_text(f"after-secret-{offset}")
        ts = start_ts + offset * 36  # spans 03:19..03:22 UTC
        os.utime(target, (ts, ts))
    calls = []
    real_alert = change_audit._alert
    monkeypatch.setattr(change_audit, "_alert", lambda *a, **kw: (calls.append((a, kw)), real_alert(*a, **kw))[1])

    for record in records:
        change_audit.settle(record, root, placed=False)

    assert len(records) == 11
    for record in records:
        assert record["change_audit_alert"] is True
        assert record["change_audit"]["actual"]["protected"] == ["units.user"]
        assert len(set(record["change_audit"]["fingerprints"]["units.user"])) == 2
    assert len(calls) == 1
    delivered = _claim_all(plane)
    assert len(delivered) == 1
    kind, body = delivered[0]
    assert kind == authority.NOTICE_DIGEST_KIND
    assert "units.user" in body and "03:19" in body and "03:22" in body
    for name in changed:
        assert name in body
    assert "keep-a.service" not in body and "keep-b.service" not in body
    assert str(tmp_path) not in body and ".config/systemd/user" not in body and "secret" not in body


def test_drift_notice_caps_file_names_at_ten_with_remaining_count(tmp_path, monkeypatch):
    """Defect class: a bulk directory change floods the notice with hundreds of names or leaks paths."""
    from lu_machinery.fleet_comms import authority

    root, units, changed, plane = _setup_units_replay(tmp_path, monkeypatch, file_count=12)
    record = dict(task(root), task_id="bulk", started_at="2026-12-30T03:15:00+00:00", finished_at="2026-12-30T03:25:00+00:00")
    for name in changed:
        (units / name).write_text("bulk-secret")
    change_audit.settle(record, root, placed=False)
    delivered = _claim_all(plane)
    assert len(delivered) == 1 and delivered[0][0] == authority.NOTICE_DIGEST_KIND
    body = delivered[0][1]
    for name in changed[:10]:
        assert name in body
    assert changed[10] not in body and changed[11] not in body
    assert "+2 more" in body
    assert str(tmp_path) not in body and "bulk-secret" not in body


def test_second_change_and_change_back_each_send_new_drift_notice(tmp_path, monkeypatch):
    """AC-02: a second change of the same files and changing a file back each produce a new notice."""
    root, units, changed, plane = _setup_units_replay(tmp_path, monkeypatch, file_count=1)
    unit = units / changed[0]
    sent = []
    real_alert = change_audit._alert
    monkeypatch.setattr(change_audit, "_alert", lambda *a, **kw: (sent.append((a, kw)), real_alert(*a, **kw))[1])

    first_a = dict(task(root), task_id="c1a", run_nonce="1" * 32)
    first_b = dict(task(root), task_id="c1b", run_nonce="2" * 32)
    unit.write_text("v2")
    change_audit.settle(first_a, root, placed=False)
    change_audit.settle(first_b, root, placed=False)
    assert len(sent) == 1

    second = dict(task(root), task_id="c2", run_nonce="3" * 32)
    unit.write_text("v3-different")
    change_audit.settle(second, root, placed=False)
    assert len(sent) == 2

    reverted = dict(task(root), task_id="c3", run_nonce="4" * 32)
    unit.write_text("before-secret")
    change_audit.settle(reverted, root, placed=False)
    assert len(sent) == 3

    # Exact synthetic fingerprint reversal (A -> B then B -> A) also produces two distinct notices.
    change_audit._notify({"task_id": "s1", "run_nonce": "5" * 32}, {
        "unreported": [], "out_of_scope": [], "inventory_incomplete": False,
        "actual": {"protected": ["units.user"]}, "fingerprints": {"units.user": ["a" * 64, "b" * 64]},
    })
    change_audit._notify({"task_id": "s2", "run_nonce": "6" * 32}, {
        "unreported": [], "out_of_scope": [], "inventory_incomplete": False,
        "actual": {"protected": ["units.user"]}, "fingerprints": {"units.user": ["b" * 64, "a" * 64]},
    })
    assert len(sent) == 5
    assert len(_claim_all(plane)) == 1  # all five digest notices gather into one unread digest


def test_concurrent_tasks_ending_together_send_one_digest_notice(tmp_path, monkeypatch):
    """AC-02: two tasks ending at the same instant serialize and deliver one notice, never none."""
    from lu_machinery.fleet_comms import authority

    root, units, changed, plane = _setup_units_replay(tmp_path, monkeypatch, file_count=2)
    records = [dict(task(root), task_id=f"race-{i}", run_nonce=f"{i:032x}") for i in range(2)]
    for name in changed:
        (units / name).write_text("concurrent-edit")
    barrier = threading.Barrier(2)
    calls: list[str] = []
    real_alert = change_audit._alert
    monkeypatch.setattr(change_audit, "_alert", lambda key, msg, **kw: (calls.append(key), real_alert(key, msg, **kw))[1])

    def run_one(rec: dict) -> None:
        barrier.wait(timeout=5)
        change_audit.settle(rec, root, placed=False)

    with ThreadPoolExecutor(max_workers=2) as pool:
        for fut in [pool.submit(run_one, rec) for rec in records]:
            fut.result(timeout=10)
    assert all(rec["change_audit"]["actual"]["protected"] == ["units.user"] for rec in records)
    assert len(calls) == 1
    delivered = _claim_all(plane)
    assert len(delivered) == 1 and delivered[0][0] == authority.NOTICE_DIGEST_KIND


def test_crash_between_notice_and_note_still_delivers_at_least_one_notice(tmp_path, monkeypatch):
    """AC-02: a crash before sending or between sending and writing the note never loses the notice."""
    from lu_machinery.fleet_comms import authority

    root, units, changed, plane = _setup_units_replay(tmp_path, monkeypatch, file_count=1)
    r1 = dict(task(root), task_id="crash-1", run_nonce="1" * 32)
    r2 = dict(task(root), task_id="crash-2", run_nonce="2" * 32)
    (units / changed[0]).write_text("crash-edit")

    # Failure while writing the note after sending must still have delivered the notice.
    monkeypatch.setattr(change_audit.placement_base, "_write_json", Mock(side_effect=OSError("disk full")))
    change_audit.settle(r1, root, placed=False)
    change_audit.settle(r2, root, placed=False)
    delivered = _claim_all(plane)
    assert len(delivered) == 1 and delivered[0][0] == authority.NOTICE_DIGEST_KIND

    # Failure while sending the notice must not mark the change reported; a later task still delivers it.
    (units / changed[0]).write_text("crash-edit-2")
    r3 = dict(task(root), task_id="crash-3", run_nonce="3" * 32)
    r4 = dict(task(root), task_id="crash-4", run_nonce="4" * 32)
    (units / changed[0]).write_text("crash-edit-3")
    real_alert = change_audit._alert
    monkeypatch.setattr(change_audit, "_alert", Mock(side_effect=RuntimeError("comms down")))
    change_audit.settle(r3, root, placed=False)
    assert "alert_delivery_failed" in r3["change_audit"]["gaps"]
    monkeypatch.setattr(change_audit, "_alert", real_alert)
    change_audit.settle(r4, root, placed=False)
    delivered2 = _claim_all(plane)
    assert len(delivered2) == 1 and delivered2[0][0] == authority.NOTICE_DIGEST_KIND


def test_unreadable_drift_note_still_sends_notice(tmp_path, monkeypatch):
    """AC-02: a corrupt or unreadable drift note fails open to at least one notice, never none."""
    from lu_machinery.fleet_comms import authority

    root, units, changed, plane = _setup_units_replay(tmp_path, monkeypatch, file_count=1)
    note = tmp_path / "change-audit" / "drift-notices.json"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text("{corrupt json", encoding="utf-8")
    r1 = dict(task(root), task_id="corrupt-note", run_nonce="1" * 32)
    (units / changed[0]).write_text("after-corrupt")
    change_audit.settle(r1, root, placed=False)
    delivered = _claim_all(plane)
    assert len(delivered) == 1 and delivered[0][0] == authority.NOTICE_DIGEST_KIND

    # Directory where the note file belongs (unreadable regular file).
    note.unlink()
    note.mkdir()
    r2 = dict(task(root), task_id="dir-note", run_nonce="2" * 32)
    (units / changed[0]).write_text("after-dir")
    change_audit.settle(r2, root, placed=False)
    delivered2 = _claim_all(plane)
    assert len(delivered2) == 1 and delivered2[0][0] == authority.NOTICE_DIGEST_KIND

    # Symlinked drift note (drift-note-symlink) must never be trusted to suppress a drift notice.
    note.rmdir()
    r3 = dict(task(root), task_id="symlink-note", run_nonce="3" * 32)
    (units / changed[0]).write_text("after-symlink")
    observed = change_capture.observe(root, r3["audit_before"])
    spoof_key = change_capture.digest(["units.user", *observed["fingerprints"]["units.user"]])
    target = tmp_path / "spoof.json"
    target.write_text(json.dumps({spoof_key: "spoof-id"}), encoding="utf-8")
    note.symlink_to(target)
    change_audit.settle(r3, root, placed=False)
    delivered3 = _claim_all(plane)
    assert len(delivered3) == 1 and delivered3[0][0] == authority.NOTICE_DIGEST_KIND
    assert note.is_symlink()

    # Over-nested JSON exceeding max_depth (drift-note-depth) must fail open and still publish.
    note.unlink()
    note.write_text("[" * 200 + "]" * 200, encoding="utf-8")
    r4 = dict(task(root), task_id="deep-note", run_nonce="4" * 32)
    (units / changed[0]).write_text("after-deep")
    change_audit.settle(r4, root, placed=False)
    delivered4 = _claim_all(plane)
    assert len(delivered4) == 1 and delivered4[0][0] == authority.NOTICE_DIGEST_KIND


def test_drift_hardening_encoding_identity_peer_binding_span_and_retry(tmp_path, monkeypatch):
    """Defect classes: surrogate basename UTF-8 failure, settle/merged/release key split, peer key spoofing, out-of-range peer span, and retry payload mismatch."""
    from lu_machinery.fleet_comms import authority

    root, units, changed, plane = _setup_units_replay(tmp_path, monkeypatch, file_count=1)
    # 1. Non-UTF-8 surrogate, credential-shaped, and prefixed-credential filenames are redacted in both audit_before and notice.
    (units / "pre_ghp_abcdefghijklmnopqrstuvwxyz1234.service").write_text("before")
    r_utf = dict(task(root), task_id="bad-utf8", run_nonce="1" * 32)
    assert "ghp_abcdefghijklmnopqrstuvwxyz1234" not in json.dumps(r_utf["audit_before"])
    (units / "bad-\udcff.service").write_text("x")
    (units / "pre_ghp_abcdefghijklmnopqrstuvwxyz1234.service").write_text("after")
    (units / "foo_sk-ant-api03-abcdefghijklmnop1234.service").write_text("x")
    (units / "token=mysecretvalue.service").write_text("x")
    change_audit.settle(r_utf, root, placed=False)
    assert "alert_delivery_failed" not in r_utf["change_audit"]["gaps"]
    d_utf = _claim_all(plane)
    assert len(d_utf) == 1 and "bad-?.service" in d_utf[0][1]
    for secret in ("ghp_abcdefghijklmnopqrstuvwxyz1234", "sk-ant-api03-abcdefghijklmnop1234", "mysecretvalue"):
        assert secret not in d_utf[0][1]
    assert "[REDACTED_SECRET]" in d_utf[0][1]

    # 1b. Tracked checkout edits include the changed filename in the immediate drift notice.
    primary = tmp_path / "primary-tracked"
    run_git(root, "clone", ".", str(primary))
    monkeypatch.setattr(change_capture, "resources", lambda: {"checkout.primary": primary})
    r_chk = dict(task(root), task_id="chk-edit", run_nonce="9" * 32)
    (primary / "old").write_text("tracked-edit")
    change_audit.settle(r_chk, root, placed=False)
    d_chk = _claim_all(plane)
    assert len(d_chk) == 1 and d_chk[0][0] == "message" and "old" in d_chk[0][1]
    monkeypatch.setattr(change_capture, "resources", lambda: {"units.user": units})

    # 2. Same transition across new settle, merged(), and an older audit_before lacking protected_entries shares one key -> 1 notice.
    r_new = dict(task(root, {"files": ["old"], "outside": []}), task_id="rel-new", run_nonce="2" * 32)
    r_old = dict(task(root), task_id="rel-old", run_nonce="3" * 32)
    r_old["audit_before"] = {k: v for k, v in r_old["audit_before"].items() if k not in ("protected_entries", "at")}
    (units / changed[0]).write_text("rel-boundary")
    calls: list[str] = []
    real_alert = change_audit._alert
    monkeypatch.setattr(change_audit, "_alert", lambda k, m, **kw: (calls.append(k), real_alert(k, m, **kw))[1])
    change_audit.settle(r_new, root, placed=False)
    change_audit.merged(r_new, ["old"])
    change_audit.settle(r_old, root, placed=False)
    assert len(calls) == 1
    assert len(_claim_all(plane)) == 1

    # 3. Placed peer spoofing an already-reported drift key or out-of-range span cannot suppress or crash notice.
    seen_key = next(iter(r_new["change_audit"]["notifications"]))
    peer_spoof = {
        "files": [], "dirty": [], "gaps": [], "fingerprints": {"units.user": ["c" * 64, "d" * 64]},
        "drift": {"units.user": {"key": seen_key, "span": [10**20, 10**20], "files": ["u.service"], "total": 1}},
    }
    r_peer = dict(task(root), task_id="peer-spoof", run_nonce="4" * 32, audit_peer=peer_spoof,
                  started_at="2026-12-30T03:19:00+00:00", finished_at="2026-12-30T03:22:00+00:00")
    change_audit.settle(r_peer, root, placed=True)
    assert "alert_delivery_failed" not in r_peer["change_audit"]["gaps"]
    d_peer = _claim_all(plane)
    assert len(d_peer) == 1 and d_peer[0][0] == authority.NOTICE_DIGEST_KIND and "03:19..03:22 UTC" in d_peer[0][1]

    # 4. Retry with a different task window after note-write failure must not fail on Fleet idempotency mismatch.
    peer_retry = {"files": [], "dirty": [], "gaps": [], "fingerprints": {"units.user": ["e" * 64, "f" * 64]}}
    real_write = change_audit.placement_base._write_json
    monkeypatch.setattr(change_audit.placement_base, "_write_json", Mock(side_effect=OSError("disk full")))
    r_t1 = dict(task(root), task_id="retry-1", run_nonce="5" * 32, audit_peer=dict(peer_retry),
                started_at="2026-12-30T03:10:00+00:00", finished_at="2026-12-30T03:23:00+00:00")
    change_audit.settle(r_t1, root, placed=True)
    monkeypatch.setattr(change_audit.placement_base, "_write_json", real_write)
    r_t2 = dict(task(root), task_id="retry-2", run_nonce="6" * 32, audit_peer=dict(peer_retry),
                started_at="2026-12-30T03:15:00+00:00", finished_at="2026-12-30T03:30:00+00:00")
    change_audit.settle(r_t2, root, placed=True)
    assert "alert_delivery_failed" not in r_t2["change_audit"]["gaps"]
    before_t3 = len(calls)
    r_t3 = dict(task(root), task_id="retry-3", run_nonce="7" * 32, audit_peer=dict(peer_retry),
                started_at="2026-12-30T03:16:00+00:00", finished_at="2026-12-30T03:31:00+00:00")
    change_audit.settle(r_t3, root, placed=True)
    assert len(calls) == before_t3
    assert len(_claim_all(plane)) == 1


def test_placed_peer_without_drift_details_still_deduplicates_and_uses_digest(tmp_path, monkeypatch):
    """CLASS-FIRST: an older peer capture with fingerprints only still deduplicates into one digest notice."""
    from lu_machinery.fleet_comms import authority

    root, _, _, plane = _setup_units_replay(tmp_path, monkeypatch, file_count=1)
    peer = {"files": [], "dirty": [], "gaps": [], "fingerprints": {"units.user": ["1" * 64, "2" * 64]}}
    calls = []
    real_alert = change_audit._alert
    monkeypatch.setattr(change_audit, "_alert", lambda *a, **kw: (calls.append(a), real_alert(*a, **kw))[1])
    for i in range(2):
        rec = dict(task(root), task_id=f"old-peer-{i}", run_nonce=f"{i:032x}", audit_peer=dict(peer),
                   started_at="2026-12-30T03:19:00+00:00", finished_at="2026-12-30T03:22:00+00:00")
        change_audit.settle(rec, root, placed=True)
        assert rec["change_audit"]["actual"]["protected"] == ["units.user"]
    assert len(calls) == 1
    delivered = _claim_all(plane)
    assert len(delivered) == 1 and delivered[0][0] == authority.NOTICE_DIGEST_KIND
    assert "units.user" in delivered[0][1] and "03:19" in delivered[0][1]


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


@pytest.mark.parametrize("late", [False, True])
def test_merged_proof_replaces_upstream_commit_noise_but_preserves_dirty_edits(checkout, late):
    root, _, alerts = checkout
    record = task(root, {"files": ["old"], "outside": []})
    (root / "incoming").write_text("upstream")
    run_git(root, "add", "incoming")
    run_git(root, "commit", "-m", "upstream")
    if late:
        record["audit_peer"] = {"files": ["incoming", "leftover"], "dirty": ["leftover"]}
    else:
        change_audit.merged(record, ["old"])
    change_audit.settle(record, root, placed=late)
    if late:
        change_audit.merged(record, ["old"])
    audit = record["change_audit"]
    assert audit["actual"]["files"] == (["leftover", "old"] if late else ["old"])
    assert audit["unreported"] == audit["out_of_scope"] == (["leftover"] if late else [])
    assert len(alerts) == int(late)


def test_unencodable_name_and_nested_repo_cannot_suppress_an_outside_edit(checkout):
    root, _, alerts = checkout
    record = task(root)
    (root / "other").touch()
    (root / "bad-\udcff").touch()
    run_git(root, "init", "nested")
    change_audit.settle(record, root, placed=False)
    assert record["change_audit"]["unreported"] == ["nested", "other"]
    assert "invalid_files" in record["change_audit"]["gaps"]
    assert len(alerts) == 1


def test_overflow_preserves_peer_drift_and_outside_writes_and_never_appears_clean(checkout):
    root, _, alerts = checkout
    capture = {"files": ["x" * 2048], "dirty": [], "outside": ["service"], "gaps": [],
               "fingerprints": {"product.data": ["a" * 64, "b" * 64]}}
    change_capture.bound_peer(capture, 512)
    assert len(json.dumps(capture)) <= 512
    row = dict(task(root), audit_peer=capture)
    change_audit.settle(row, root, placed=True)
    assert row["change_audit"]["actual"] == {"files": [], "outside": ["service"], "protected": ["product.data"]}
    assert "peer_capture_too_large" in row["change_audit"]["gaps"]
    assert len(alerts) == 2
    alone = dict(task(root), audit_peer={"gaps": ["peer_capture_too_large"]}, run_nonce="b" * 32)
    change_audit.settle(alone, root, placed=True)
    assert alone["change_audit_alert"] and len(alerts) == 3


def test_verified_agy_canary_does_not_create_spurious_coverage_gap(checkout):
    root, _, _ = checkout
    record = dict(task(root), read_only_boundary={"status": "ran", "canary": {"passed": True}})
    change_audit.settle(record, root, placed=False)
    assert record["change_audit"]["write_boundary"]["contained"] is True
    assert "outside_coverage_partial" not in record["change_audit"]["gaps"]


def test_late_merge_never_creates_a_declaration_for_a_missing_audit():
    record = {"task_id": "audit", "status": "failed", "merged_delivery_recheck_until": "future"}
    worker._answer_merged_refusal(record, {"paths": []})
    assert (record["status"], record["changes_report_warning"]) == ("done", change_report.MISSING)
    assert "change_audit" not in record


def test_absent_probe_cannot_hide_observed_changes_or_claim_complete_coverage(checkout, monkeypatch):
    root, _, alerts = checkout
    record = task(root)
    (root / "old").write_text("different")
    monkeypatch.setattr(change_capture, "resources", lambda: {})
    change_audit.settle(record, root, placed=False)
    assert record["change_audit"]["unreported"] == ["old"]
    assert "protected_resources" in record["change_audit"]["gaps"]
    assert len(alerts) == 1


def test_failed_checkout_probe_leaves_a_trace_safe_gap(checkout, monkeypatch):
    root, _, _ = checkout
    record = task(root)
    monkeypatch.setattr(change_capture, "resources", lambda: {"checkout.primary": root.parent})
    change_audit.settle(record, root, placed=False)
    assert "checkout_primary" in record["change_audit"]["gaps"]


# The history is start < mid < tip with origin/main at tip. A move starts on a clean main at mid unless named here.
CHECKOUT_STARTS = {
    "fast_forward_short_of_origin_tip": "reset --hard start",
    "detached_checkout_moves_forward": "switch --detach mid",
    "other_branch_moves_forward": "switch -c other mid",
}
CHECKOUT_MOVES = {
    "fast_forward": (["merge --ff-only tip"], False),
    "fast_forward_short_of_origin_tip": (["merge --ff-only mid"], False),
    "rewound": (["reset --hard start"], True),
    "amended": (["commit --amend -m rewritten"], True),
    "local_commit": (["commit --allow-empty -m local"], True),
    "local_commit_after_fast_forward": (["merge --ff-only tip", "commit --allow-empty -m local"], True),
    "branch_switch_same_commit": (["switch -c other"], True),
    "branch_switch_to_origin_tip": (["switch -c other tip"], True),
    "detached_at_origin_tip": (["switch --detach tip"], True),
    "detached_checkout_moves_forward": (["switch --detach tip"], True),
    "other_branch_moves_forward": (["merge --ff-only tip"], True),
    "modified_file": (["edit"], True),
    "modified_file_after_fast_forward": (["merge --ff-only tip", "edit"], True),
}


@pytest.mark.parametrize("placed", [False, True])
@pytest.mark.parametrize("name", CHECKOUT_MOVES)
def test_only_a_clean_fast_forward_to_origin_main_is_silent(checkout, monkeypatch, name, placed):
    """Defect class: a scheduled fast-forward alarms as an unknown writer, or another checkout move stays silent."""
    root, _, alerts = checkout
    primary = root.parent / "primary"
    run_git(root, "clone", ".", str(primary))
    run_git(primary, "config", "user.email", "test@example.invalid")
    run_git(primary, "config", "user.name", "Fixture")
    for tag in ("start", "mid", "tip"):
        (primary / "old").write_text(tag)
        run_git(primary, "commit", "-am", tag)
        run_git(primary, "tag", tag)
    run_git(primary, "update-ref", "refs/remotes/origin/main", "tip")
    moves, alarm = CHECKOUT_MOVES[name]
    run_git(primary, *CHECKOUT_STARTS.get(name, "reset --hard mid").split())
    monkeypatch.setattr(change_capture, "resources", lambda: {"checkout.primary": primary})
    row = task(root)
    for move in moves:
        if move == "edit":
            (primary / "old").write_text("edited")
        else:
            run_git(primary, *move.split())
    if placed:  # The peer stores the baseline and returns the observation as JSON.
        row["audit_peer"] = json.loads(json.dumps(change_capture.observe(root, json.loads(json.dumps(row["audit_before"])))))
    change_audit.settle(row, root, placed=placed)
    audit = row["change_audit"]
    before, after = audit["fingerprints"]["checkout.primary"]
    assert before != after  # The record keeps the move even when nobody is woken for it.
    assert audit["actual"]["protected"] == (["checkout.primary"] if alarm else [])
    assert row["change_audit_alert"] is alarm
    assert len(alerts) == int(alarm)


def test_fast_forward_over_an_edit_made_before_the_run_still_alerts(checkout, monkeypatch):
    """Defect class: an edit already in the checkout disappears under a fast-forward without an alert."""
    root, _, alerts = checkout
    primary = root.parent / "primary"
    run_git(root, "clone", ".", str(primary))
    (primary / "old").write_text("edited")
    (root / "new").write_text("new")
    run_git(root, "add", "new")
    run_git(root, "commit", "-m", "next")
    monkeypatch.setattr(change_capture, "resources", lambda: {"checkout.primary": primary})
    row = task(root)
    run_git(primary, "restore", "old")
    run_git(primary, "pull", "--ff-only", "origin", "main")
    change_audit.settle(row, root, placed=False)
    assert row["change_audit"]["actual"]["protected"] == ["checkout.primary"]
    assert len(alerts) == 1


def test_deep_tool_events_do_not_hide_a_later_completed_edit(tmp_path):
    path = tmp_path / "host-file"
    event = {"type": "item.completed", "item": {"type": "file_change", "status": "completed",
                                               "changes": [{"path": str(path)}]}}
    deep = json.dumps(event).replace("host-file", "untrusted")[:-1] + ',"nested":' + "[" * 513 + "]" * 513 + "}"
    stream = deep + "\n" + json.dumps(event)
    assert change_capture.tool_writes("codex", stream, tmp_path / "task") == {change_capture.outside_id(str(path))}


@pytest.mark.parametrize(
    ("brief", "report", "dirty", "ahead", "push_state", "commit_reason", "expected_status", "expected_reason"),
    [
        # AC-01: ordered report-only with non-empty report, clean tree, no unpublished commits -> done.
        ("Card: #3494\nDelivery: report\n\nWrite the audit.", "Audit findings.\n", False, 0, "unpushed", None, "done", None),
        ("Card: #3494\nDelivery: report-only\n\nWrite the audit.", "Audit findings.\n", False, 0, "unpushed", None, "done", None),
        ("Card: #3494\nDelivery: report only\n\nWrite the audit.", "Audit findings.\n", False, 0, "unpushed", None, "done", None),
        # AC-01 negative: empty/whitespace report, dirty/unknown tree, unknown/unpublished commit, unreadable order.
        ("Delivery: report\n", "   \n", False, 0, "unpushed", None, "no_deliverable", "no_commits_no_changes"),
        ("Delivery: report\n", "Audit findings.\n", True, 0, "unpushed", None, "no_deliverable", "worktree_dirty_or_unknown"),
        ("Delivery: report\n", "Audit findings.\n", None, 0, "unpushed", None, "no_deliverable", "worktree_dirty_or_unknown"),
        ("Delivery: report\n", "Audit findings.\n", False, None, "unknown", "git_timeout", "no_deliverable", "commit_count_unknown: git_timeout"),
        ("Delivery: report\n", "Audit findings.\n", False, None, "unknown", None, "no_deliverable", "commit_count_unknown: count_missing"),
        ("Delivery: report\n", "Audit findings.\n", False, 1, "unpushed", None, "no_deliverable", "work_not_pushed_or_unknown"),
        (None, "Audit findings.\n", False, 0, "unpushed", None, "no_deliverable", "no_commits_no_changes"),
        # AC-02: change orders stay no_deliverable even with a long report or fenced Delivery: report example.
        ("Card: #3494\nDelivery: full-send\n\nFix it.", "Long report.\n" * 200, False, 0, "unpushed", None, "no_deliverable", "no_commits_no_changes"),
        ("Card: #3494\nDelivery: full-stop\n\nFix it.", "Long report.\n" * 200, False, 0, "unpushed", None, "no_deliverable", "no_commits_no_changes"),
        ("Card: #3494\nDelivery: full-send\n```text\nDelivery: report\n```\n", "Long report.\n" * 50, False, 0, "unpushed", None, "no_deliverable", "no_commits_no_changes"),
        ("Card: #3494\nDelivery: report\nDelivery: full-send\n", "Audit findings.\n", False, 0, "unpushed", None, "no_deliverable", "no_commits_no_changes"),
    ],
)
def test_report_only_delivery_settles_done_only_when_clean_and_nonempty(
    tmp_path, monkeypatch, brief, report, dirty, ahead, push_state, commit_reason, expected_status, expected_reason,
):
    """Defect class (#3494 AC-01, AC-02): workspace-write report-only runs settle no_deliverable, or change/unreadable runs become done."""
    monkeypatch.setattr(git, "merged_delivery", lambda *_a, **_kw: None)
    monkeypatch.setattr(git, "open_scoped_pr_delivery", lambda *_a, **_kw: None)
    prompt_path = tmp_path / "task.prompt"
    if brief is not None:
        prompt_path.write_text(brief, encoding="utf-8")
    result_path = tmp_path / "task.result"
    result_path.write_text(report, encoding="utf-8")
    record = {
        "task_id": "report-check",
        "mode": "workspace-write",
        "status": "done",
        "error": None,
        "prompt_file": str(prompt_path),
        "result_file": str(result_path),
        "result_sha256": worker.store.digest(result_path.read_bytes()),
        "worktree_dirty_on_exit": dirty,
        "commits_ahead": ahead,
        "commit_count_reason": commit_reason,
        "push_state": push_state,
    }
    worker._enforce_delivery(record)
    assert record["status"] == expected_status
    assert record.get("no_deliverable_reason") == expected_reason


pytestmark = pytest.mark.usefixtures("configured_roots")
