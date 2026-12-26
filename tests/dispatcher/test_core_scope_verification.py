"""Scope-verification failure, private ownership git and merge-resolution containment."""



import concurrent.futures
import copy
import hashlib
import json
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path
from unittest.mock import Mock

import pytest

from lu_machinery.dispatcher import cli, git, ownership, store, worker
from tests.dispatcher.conftest import MERGED as MERGED
from tests.dispatcher.conftest import run_git as run_git
from tests.helpers.product_tree import configured_roots as configured_roots


@pytest.mark.parametrize("fault", ["deleted-branch", "deleted-after-initial", "transient", "persistent"])
@pytest.mark.parametrize("scope", ["owned", "granted", "outside"])
def test_fetch_failure_does_not_falsely_reject_published_owned_delivery(
        sandbox, delivery_settle, monkeypatch, fault, scope):
    """Deleted refs and transient transport failures must not lose a pushed delivery or bypass scope."""
    _, settle = delivery_settle
    record = settle("pushed")
    if scope != "owned":
        record["owned_paths"] = ["other.txt"]
    if scope == "granted":
        record["owned_path_grants"] = [{
            "task_id": record["task_id"], "run_nonce": record["run_nonce"], "grant_id": "approved",
            "owned_paths": ["delivered.txt"], "reason": "Approved delivery", "approval_ref": "coordinator-reply"}]
    if fault.startswith("deleted-"):
        run_git(sandbox.remote, "update-ref", "refs/pull/42/head", record["head_sha"])
    if fault == "deleted-branch":
        run_git(sandbox.remote, "update-ref", "-d", f"refs/heads/{record['worktree_branch']}")
    original_run = subprocess.run
    attempts = []

    def transport(argv, *args, **kwargs):
        if argv[0] == git.GIT_BINARY and "fetch" in argv:
            attempts.append(argv)
            if fault == "deleted-after-initial" and any(arg.startswith("--shallow-since=") for arg in argv):
                run_git(sandbox.remote, "update-ref", "-d", f"refs/heads/{record['worktree_branch']}")
            if fault == "persistent" or (fault == "transient" and len(attempts) == 1):
                raise subprocess.CalledProcessError(
                    128, argv, stderr="private diagnostic: secret /private/transport-location\n"
                    "fatal: The requested URL returned error: 503\n")
        return original_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", transport)
    monkeypatch.setattr(git, "merged_delivery", lambda _: None)
    worker._enforce_delivery(record)
    if fault == "persistent":
        assert (record["status"], record["error"]) == (
            "no_deliverable", "owned_paths_verification_failed: git fetch failed (exit 128; HTTP 503)")
        assert len(attempts) == 2
        # The salvage gate's best-effort fetch must still be suppressed by its existing boundary.
        with suppress(OSError, subprocess.SubprocessError):
            try:
                git._verification_git(Path(record["cwd"]), "fetch", "--", "origin", record["head_sha"])
            except git.VerificationFetchError as exc:
                assert "secret" not in repr(exc) and "transport-location" not in str(exc.args)
                raise
    else:
        assert (record["status"], record["error"]) == (
            ("no_deliverable", "outside_owned_paths: delivered.txt") if scope == "outside" else ("done", None))
        assert len(attempts) >= 2
    failures = record.get("owned_paths_fetch_failures", [])
    if fault.startswith("deleted-"):
        assert failures == []
        assert len(attempts) == 2
        assert all(f"+{record['head_sha']}:refs/heads/delivery" in argv for argv in attempts)
    else:
        assert failures[0]["reason"] == "HTTP 503"
    assert "secret" not in json.dumps(record) and "transport-location" not in json.dumps(failures)
    if scope == "granted" and fault != "persistent":
        assert record["owned_path_grants_used"] == [{"path": "delivered.txt", "grant_id": "approved"}]


@pytest.mark.parametrize("remote_state", ["missing", "different"])
def test_unpublished_snapshot_skips_live_ownership_fetch(sandbox, delivery_settle, monkeypatch, remote_state):
    """A missing or stale task ref is an unpublished delivery unless merged proof exists."""
    _, settle = delivery_settle
    record = settle("pushed")
    ref = record["remote_ref"]
    if remote_state == "missing":
        run_git(sandbox.remote, "update-ref", "-d", ref)
    else:
        run_git(sandbox.remote, "update-ref", ref, record["worktree_base_sha"])
    record.update(git.snapshot_delivery(worker._spec(record, {}), record))
    assert (record["push_state"], record["remote_ref"]) == ("unpushed", None)

    live_walk = Mock(side_effect=AssertionError("unpublished head cannot use the live ownership walk"))
    merged_lookup = Mock(return_value=None)
    monkeypatch.setattr(git, "ownership_git", live_walk)
    monkeypatch.setattr(git, "merged_delivery", merged_lookup)
    worker._enforce_delivery(record)
    live_walk.assert_not_called()
    merged_lookup.assert_called_once_with(record)
    assert (record["status"], record["error"]) == ("no_deliverable", "work_not_pushed_or_unknown")


@pytest.mark.parametrize("dirty", [False, True], ids=["clean", "untracked-only"])
@pytest.mark.parametrize("fault", ["transport", "outside"])
def test_matching_branch_requires_ownership_even_for_merge_rescue(
        delivery_settle, monkeypatch, dirty, fault):
    """Untracked scratch does not waive a missing ownership proof or a known scope violation."""
    _, settle = delivery_settle
    record = settle("pushed")
    if dirty:
        (Path(record["worktree_path"]) / "scratch.txt").write_text("untracked\n")
        record.update(git.snapshot_delivery(worker._spec(record, {}), record))
    assert record["remote_ref"] is not None
    assert record["remote_head_sha"] == record["head_sha"]
    assert record["worktree_untracked_only_on_exit"] is dirty

    merged_lookup = Mock(return_value=None)
    monkeypatch.setattr(git, "merged_delivery", merged_lookup)
    if fault == "outside":
        record["owned_paths"] = ["other.txt"]
    else:
        real_run = git._verification_git

        def rejected_fetch(path, command, *args, **kwargs):
            if command == "fetch" and f"+{record['head_sha']}:refs/heads/delivery" in args:
                raise git.VerificationFetchError(128, "fatal: git upload-pack: not our ref")
            return real_run(path, command, *args, **kwargs)

        monkeypatch.setattr(git, "_verification_git", rejected_fetch)

    worker._enforce_delivery(record)
    assert record["status"] == "no_deliverable"
    if fault == "outside":
        assert record["error"] == "outside_owned_paths: delivered.txt"
        merged_lookup.assert_not_called()
    else:
        assert record["error"] == "owned_paths_verification_failed: git fetch failed (exit 128; remote object missing)"
        assert record["owned_paths_fetch_failures"] == [
            {"phase": "initial", "attempt": 1, "reason": "remote object missing", "returncode": 128}]
        merged_lookup.assert_called_once_with(record)


@pytest.mark.parametrize("status", ["done", "failed", "cancelled", "timeout", "crashed"])
@pytest.mark.parametrize("command", ["fetch", "ls-remote", "version", "rev-list", "log"])
def test_scope_verification_failure_only_rejects_success(request, monkeypatch, status, command):
    """Git failures reject a claimed success. Other terminal results must survive without verification."""
    if status != "done":
        record = {
            "mode": "workspace-write", "status": status, "error": f"provider stopped during git {command}",
            "push_state": "pushed", "commits_ahead": 1, "owned_paths": ["delivered.txt"],
        }
        before = copy.deepcopy(record)
        verify = Mock(side_effect=AssertionError("unexpected delivery verification"))
        monkeypatch.setattr(ownership, "effective_scope", verify)
        worker._enforce_delivery(record)
        verify.assert_not_called()
        assert record == before
        return

    _, settle = request.getfixturevalue("delivery_settle")
    record = settle("pushed")
    record.update(status=status, error="original cause")
    original = git._verification_git
    def broken(path, *args, **kwargs):
        if args[0] == command:
            raise subprocess.CalledProcessError(1, ["git", command])
        return original(path, *args, **kwargs)
    monkeypatch.setattr(git, "_verification_git", broken)
    failures = []
    original_cause = worker._verification_cause

    def diagnostic_cause(exc):
        origins = []
        frame = exc.__traceback__
        while frame is not None:
            origins.append((Path(frame.tb_frame.f_code.co_filename).name,
                            frame.tb_frame.f_code.co_name, frame.tb_lineno))
            frame = frame.tb_next
        failures.append({"type": type(exc).__name__, "origins": origins,
                         "filename": getattr(exc, "filename", None),
                         "filename2": getattr(exc, "filename2", None)})
        return original_cause(exc)

    monkeypatch.setattr(worker, "_verification_cause", diagnostic_cause)
    worker._enforce_delivery(record)
    assert record["status"] == "no_deliverable", failures
    assert record["error"] == f"owned_paths_verification_failed: git {command} failed", failures


def test_private_ownership_git_does_not_start_background_maintenance(delivery_settle, monkeypatch, tmp_path):
    """Defect class: a disposable Git namespace starts writers that outlive its fetch."""
    _, settle = delivery_settle
    record = settle("pushed")
    trace = tmp_path / "verification-trace.json"
    original_run = subprocess.run

    def traced_run(argv, *args, **kwargs):
        if argv[0] == git.GIT_BINARY and any(str(arg).startswith("--git-dir=") for arg in argv):
            kwargs["env"] = {**kwargs["env"], "GIT_TRACE2_EVENT": str(trace)}
        return original_run(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", traced_run)
    with git.ownership_git(record) as run:
        assert run("rev-parse", "refs/heads/delivery") == record["head_sha"]
    complete, _, _ = trace.read_text().rpartition("\n")
    events = [json.loads(line) for line in complete.splitlines()]
    assert any(event.get("event") == "start" and "fetch" in event.get("argv", []) for event in events)
    maintenance = [event["argv"] for event in events
                   if event.get("event") == "child_start" and "maintenance" in event.get("argv", [])]
    assert maintenance == []


@pytest.mark.parametrize("history", ["conflict", "no-commit", "unrelated", "parentless", "clean"])
def test_merge_resolution_and_root_paths_cannot_escape_scope(sandbox, delivery_settle, history, monkeypatch):
    record, settle = delivery_settle
    tree = Path(record["cwd"])
    branch = record["worktree_branch"]
    if history in {"unrelated", "parentless"}:
        run_git(tree, "checkout", "--orphan", "new-root")
        run_git(tree, "read-tree", "--empty")
        (tree / "outside.txt").write_text("root addition\n")
        run_git(tree, "add", "outside.txt")
        run_git(tree, "commit", "-m", "parentless outside addition")
        if history == "unrelated":
            run_git(tree, "checkout", branch)
            run_git(tree, "merge", "--allow-unrelated-histories", "--no-edit", "new-root")
        else:
            # Keep the parentless commit as HEAD's first-parent ancestor.
            run_git(tree, "merge", "--allow-unrelated-histories", "--no-edit", branch)
            run_git(tree, "branch", "-f", branch, "HEAD")
            run_git(tree, "checkout", branch)
    else:
        (sandbox.repo / "outside.txt").write_text("upstream\n")
        run_git(sandbox.repo, "add", "outside.txt")
        run_git(sandbox.repo, "commit", "-m", "upstream outside path")
        if history == "conflict":
            (tree / "outside.txt").write_text("worker conflict\n")
            run_git(tree, "add", "outside.txt")
            run_git(tree, "commit", "-m", "worker side")
            # This models a commit already present at dispatch. Only the merge is new.
            record["worktree_base_sha"] = run_git(tree, "rev-parse", "HEAD")
        else:
            run_git(tree, "commit", "--allow-empty", "-m", "worker side")
        merge = subprocess.run(["git", "-C", str(tree), "merge", "--no-commit", "main"],
                               capture_output=True, text=True, timeout=30)
        assert merge.returncode == (1 if history == "conflict" else 0)
        if history != "clean":
            (tree / "outside.txt").write_text("worker merge edit\n")
            run_git(tree, "add", "outside.txt")
        run_git(tree, "commit", "--no-edit")
    run_git(sandbox.repo, "push", "origin", "main")
    # A new owned commit makes the supervisor exercise delivery after the merge.
    result = settle("pushed")
    assert result["status"] == ("done" if history == "clean" else "no_deliverable")
    assert result["error"] == (None if history == "clean" else "outside_owned_paths: outside.txt")
    original = git._verification_git
    monkeypatch.setattr(git, "_verification_git", lambda path, command, *args, **kw:
                        "git version 2.35.0" if command == "version" else original(path, command, *args, **kw))
    result.update(status="done", error=None)
    worker._enforce_delivery(result)
    assert (result["status"], result["error"]) == ("no_deliverable", "owned_paths_verification_failed: merge resolution paths cannot be verified")


@pytest.fixture
def grant_task(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    run_git(root, "init", "-b", "main")
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.delenv(ownership.TASK_ID_ENV, raising=False)
    monkeypatch.setenv("SESSION_HANDOFF_AGENT", "coordinator")
    record = dict(schema_version=2, task_id="worker", run_nonce="nonce", status="running",
                  mode="workspace-write", worktree_path=str(root), repo="public", repository_id="org/repo",
                  owned_paths=["original.txt"], options={})
    store.record_path("worker").parent.mkdir()
    store.replace(record)
    return record


def grant(record, *paths, nonce=None):
    return store.grant_paths(record["task_id"], nonce or record["run_nonce"], list(paths),
                             "Approved fixture change", "message-approval")


class TestSupervisorWritePreservesGrant:
    @pytest.mark.usefixtures('configured_roots')
    def test_stale_writes_retries_and_nonce(self, grant_task):
        """A stale supervisor or a concurrent replacement must not wipe an issued grant."""
        stale = copy.deepcopy(grant_task)
        first = grant(grant_task, "extra.txt")
        assert first["grant"]["granted_by"] == "coordinator"
        assert first["grant"]["granted_by_authenticated"] is False
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(store.replace, copy.deepcopy(stale)),
                       pool.submit(grant, grant_task, "second.txt")]
            for result in results:
                result.result(timeout=5)
        with store.task_state_lock(store.record_path("worker")):
            store.replace(stale)  # the already-locked settlement path must not deadlock
        assert grant(grant_task, "extra.txt")["grant_id"] == first["grant_id"]
        current = store.read("worker")
        assert current["owned_paths"] == ["original.txt"]
        assert len(current["owned_path_grants"]) == 2
        assert ownership.effective_scope(current) == ["original.txt", "extra.txt", "second.txt"]
        before = store.record_path("worker").read_bytes()
        with pytest.raises(ValueError, match="nonce"):
            grant(grant_task, "third.txt", nonce="stale")
        with pytest.raises(ValueError, match="nonce"):
            store.replace(dict(stale, run_nonce="stale"))
        assert store.record_path("worker").read_bytes() == before


class TestSettlementClosesGrants:
    @pytest.mark.usefixtures('configured_roots')
    @pytest.mark.parametrize("status", ["running", "done", "cancelled"])
    def test_closed_grant_has_no_partial_mutation(self, grant_task, status, capsys):
        """A grant arriving after provider exit or terminal publication is refused."""
        grant(grant_task, "extra.txt")
        store.begin_settlement(grant_task)
        grant_task["status"] = status
        store.replace(grant_task)
        before = store.record_path("worker").read_bytes()
        assert cli.main(["grant-paths", "worker", "--run-nonce", "nonce", "--owned-path", "late.txt",
                         "--reason", "approved", "--approval-ref", "message-id"]) == 2
        assert "not settling" in capsys.readouterr().err
        assert store.record_path("worker").read_bytes() == before


class TestHooksAndSettlementShareScope:
    @pytest.mark.usefixtures('configured_roots')
    @pytest.mark.parametrize("file_count", [1, 10_000])
    def test_paused_task_resumes_in_same_worktree_and_wait_reports_usage(self, sandbox, file_count):
        """The same running task accepts a grant at both hook stages and settlement only."""
        from lu_machinery.fleet_comms.authority import AuthorityService

        plane = sandbox.repo.parent / "plane"
        with AuthorityService(root=plane):
            pass
        sandbox.env["FLEET_COMMS_ROOT"] = str(plane)
        sandbox.env.pop(ownership.TASK_ID_ENV, None)
        sandbox.env["PYTHONDONTWRITEBYTECODE"] = "1"
        task_id, nonce = task = sandbox.dispatch("blocked", "--mode", "workspace-write",
                                               "--owned-path", "original.txt")
        path = sandbox.tasks / f"{task_id}.json"
        deadline = time.monotonic() + 10
        initial = json.loads(path.read_text())
        # Provider startup does not imply the supervisor has published its process group.
        while not initial.get("provider_pgid"):
            assert time.monotonic() < deadline
            time.sleep(0.02)
            initial = json.loads(path.read_text())
        tree = Path(initial["worktree_path"])
        task_env = {**sandbox.env, ownership.TASK_ID_ENV: task_id}

        def hook(stage, updates=None):
            return subprocess.run([sys.executable, "-m", "lu_machinery.dispatcher.ownership", "--worktree", str(tree), stage],
                                  cwd=tree, env=task_env, input=updates, capture_output=True, text=True, timeout=30)

        (tree / "extra").mkdir()
        names = [f"extra/{index:05}.txt" for index in range(file_count)]
        for name in names:
            (tree / name).write_text("approved change\n")
        run_git(tree, "add", "extra")
        assert hook("staged").returncode == 1
        args = ["grant-paths", task_id, "--run-nonce", nonce, "--owned-path", "extra/",
                "--reason", "Approved fixture change", "--approval-ref", "message-approval"]
        receipt = json.loads(sandbox.cli(*args).stdout)
        assert receipt["effective_scope"] == ["original.txt", "extra"]
        assert json.loads(sandbox.cli(*args).stdout)["grant_id"] == receipt["grant_id"]
        assert hook("staged").returncode == 0
        (tree / "second.txt").write_text("unapproved change\n")
        run_git(tree, "add", "second.txt")
        refused = hook("staged")
        assert refused.returncode == 1 and "second.txt" in refused.stderr
        run_git(tree, "reset", "--", "second.txt")
        (tree / "second.txt").unlink()
        run_git(tree, "commit", "-m", "approved extra path")
        head = run_git(tree, "rev-parse", "HEAD")
        updates = f"refs/heads/task {head} refs/heads/task {'0' * 40}\n"
        assert hook("push", updates).returncode == 0
        run_git(tree, "push", "origin", "HEAD")
        (tree / "second.txt").write_text("unapproved change\n")
        run_git(tree, "add", "second.txt")
        run_git(tree, "commit", "-m", "second path")
        refused = hook("push", f"refs/heads/task {run_git(tree, 'rev-parse', 'HEAD')} refs/heads/task {'0' * 40}\n")
        assert refused.returncode == 1 and "second.txt" in refused.stderr
        run_git(tree, "push", "origin", "HEAD")
        record = dict(json.loads(path.read_text()), status="done", error=None,
                      worktree_dirty_on_exit=False, commits_ahead=2, push_state="pushed",
                      head_sha=run_git(tree, "rev-parse", "HEAD"))
        worker._enforce_delivery(record)
        assert (record["status"], record["error"]) == ("no_deliverable", "outside_owned_paths: second.txt")
        run_git(tree, "revert", "--no-edit", "HEAD")
        # A revert still counts as outside scope; remove the unapproved local history before release.
        run_git(tree, "reset", "--hard", head)
        # A disposable remote permits this test-only restoration; no production branch is involved.
        run_git(tree, "push", "--force-with-lease", "origin", "HEAD")
        assert run_git(tree, "status", "--porcelain") == ""
        Path(initial["prompt_file"]).with_suffix(".release").touch()
        result = sandbox.settle(task)
        assert result["task_id"] == task_id and result["run_nonce"] == nonce
        assert result["worktree_path"] == initial["worktree_path"] and result["provider_pgid"] == initial["provider_pgid"]
        assert path.stat().st_size < 64 * 1024
        usage = result["owned_path_grants_used"]
        if file_count == 10_000:
            assert usage["count"] == file_count
            payload = (sandbox.tasks / usage["path"]).read_bytes()
            assert hashlib.sha256(payload).hexdigest() == usage["sha256"]
            usage = json.loads(payload)
        assert usage == [{"path": name, "grant_id": receipt["grant_id"]} for name in names]
        assert result["owned_path_grants"] == [receipt["grant"]]
        assert result["settling_at"]


class TestSelfAndDescendantRefusal:
    @pytest.mark.usefixtures('configured_roots')
    @pytest.mark.parametrize("caller", ["worker", "child", "grandchild"])
    def test_ancestry_guard(self, grant_task, monkeypatch, caller):
        """A worker cannot approve its own scope, directly or through a child task."""
        store.replace(dict(grant_task, task_id="child", parent_task_id="worker"))
        store.replace(dict(grant_task, task_id="grandchild", parent_task_id="child"))
        monkeypatch.setenv(ownership.TASK_ID_ENV, caller)
        before = store.record_path("worker").read_bytes()
        with pytest.raises(ValueError, match="self or descendant"):
            grant(grant_task, "extra.txt")
        assert store.record_path("worker").read_bytes() == before


class TestSealedEnvelopeRefusal:
    @pytest.mark.usefixtures('configured_roots')
    @pytest.mark.parametrize("binding", [
        {"mode": "read-only"}, {"review_attempt": {}}, {"advisory_envelope": {}},
        {"advisory_binding_sha256": "bound"}, {"driver_brief": {}},
        {"research_task_family": "bounded_implementation"}, {"bounded": True},
        {"options": {"advisory_task": "advisor"}},
    ])
    def test_admission_cannot_be_widened(self, grant_task, binding):
        """A grant cannot mutate the scope sealed into an admission or review envelope."""
        store.replace(dict(grant_task, **binding))
        before = store.record_path("worker").read_bytes()
        with pytest.raises(ValueError, match="sealed"):
            grant(grant_task, "extra.txt")
        assert store.record_path("worker").read_bytes() == before


class TestGrantPathValidation:
    @pytest.mark.usefixtures('configured_roots')
    @pytest.mark.parametrize("bad", ["*", "tests/**", "tests/?.py", "../escape", "tests/../escape", ".", "/",
                                        "/absolute", "tests/./x", "tests/line\nfeed", "tests/zero\u200bwidth",
                                        "tests/line\u2028separator", "C:/escape", ":(top)escape", "escape/link"])
    def test_invalid_requests_are_atomic_and_brackets_are_literal(self, grant_task, bad, tmp_path):
        """Literal grant validation rejects escapes and sparse trees without interpreting brackets."""
        root = Path(grant_task["worktree_path"])
        (root / "escape").symlink_to(tmp_path, target_is_directory=True)
        before = store.record_path("worker").read_bytes()
        with pytest.raises(ValueError):
            grant(grant_task, "valid.txt", bad)
        assert store.record_path("worker").read_bytes() == before
        receipt = grant(grant_task, "tests/[id].py")
        assert ownership.outside_owned(["tests/[id].py", "tests/else.py"], receipt["effective_scope"]) == ["tests/else.py"]
        generated = grant(grant_task, "scripts/lexicon/fix.py")
        assert generated["owned_paths"] == ["scripts/lexicon/fix.py", "site/src/data/lexicon-manifest.fingerprint.json"]
        (root / "data").mkdir()
        (root / "data/excluded.txt").write_text("excluded\n")
        run_git(root, "add", "data")
        run_git(root, "-c", "user.name=Stub", "-c", "user.email=stub@example.invalid", "commit", "-m", "sparse input")
        run_git(root, "sparse-checkout", "set", "--no-cone", "/*", "!/data/")
        before = store.record_path("worker").read_bytes()
        with pytest.raises(ValueError, match="sparse-excluded"):
            grant(grant_task, "valid.txt", "data/new.txt")
        assert store.record_path("worker").read_bytes() == before


class TestMergedPRRecoveryUsesGrant:
    @pytest.mark.usefixtures('configured_roots')
    def test_merged_delivery_uses_effective_scope(self, merged_delivery_world):
        """Merged-PR recovery must honour a grant and still reject another ungranted path."""
        world = merged_delivery_world
        world.record["run_nonce"] = "nonce"
        world.record["owned_path_grants"] = [dict(task_id="merge-probe", run_nonce="nonce",
                                                      grant_id="grant", owned_paths=["extra.txt"])]
        world.accept(77)
        world.prs[77], world.files[77] = {**MERGED, "headRefOid": world.record["head_sha"]}, ["extra.txt"]
        worker._enforce_delivery(world.record)
        assert (world.record["status"], world.record["error"]) == ("done", None)
        assert world.record["owned_path_grants_used"] == [{"path": "extra.txt", "grant_id": "grant"}]
        world.files[77] = ["extra.txt", "second.txt"]
        worker._enforce_delivery(world.record)
        assert (world.record["status"], world.record["error"]) == ("no_deliverable", "outside_owned_paths: second.txt")


@pytest.mark.usefixtures('configured_roots')
@pytest.mark.parametrize("mutation", ["heartbeat", "settling", "terminal", "nonce"])
def test_validation_does_not_hold_lock_and_rechecks_settlement(grant_task, monkeypatch, mutation):
    """Slow grant validation cannot block supervision or grant after its cutoff."""
    import threading

    validating, release = threading.Event(), threading.Event()
    original = store._grant_paths_validated

    def validation(root, paths):
        validating.set()
        assert release.wait(5), "validation was never released"
        return original(root, paths)

    def supervisor_write():
        path = store.record_path("worker")
        with store.task_state_lock(path):
            current = store.read("worker")
            if mutation == "settling":
                store.begin_settlement(current)
            elif mutation == "nonce":
                current["run_nonce"] = "replacement"
                path.write_text(json.dumps(current))
            else:
                current.update(heartbeat="fresh")
                if mutation == "terminal":
                    current["status"] = "done"
                store.replace(current)

    monkeypatch.setattr(store, "_grant_paths_validated", validation)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        request = pool.submit(grant, grant_task, "extra.txt")
        try:
            assert validating.wait(5)
            pool.submit(supervisor_write).result(timeout=5)
        finally:
            release.set()
        if mutation == "heartbeat":
            assert request.result(timeout=5)["effective_scope"] == ["original.txt", "extra.txt"]
            assert store.read("worker")["heartbeat"] == "fresh"
        else:
            with pytest.raises(ValueError, match=r"nonce|not settling"):
                request.result(timeout=5)
            assert "owned_path_grants" not in store.read("worker")

pytestmark = [pytest.mark.usefixtures('configured_roots')]
