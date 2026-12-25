from __future__ import annotations

import hashlib
import json
import re
import shlex
import shutil
from pathlib import Path

import pytest

from lu_machinery.orchestration import lifecycle_observation as lo
from lu_machinery.orchestration import merge_closeout as mc
from lu_machinery.orchestration import task_lifecycle as tl
from tests.orchestration import closeout_fixtures
from tests.orchestration.test_merge_closeout import add_worktree, git, init_repo
from tests.orchestration.test_task_lifecycle import NOW, _body, _ledger, _observation
from tests.test_fleet_repos import transferred_catalog

bound_case = closeout_fixtures.bound_case


@pytest.mark.parametrize("depth", [1, 2], ids=["missing-parent", "missing-fork"])
def test_shallow_closeout_fetch_advice_recovers_missing_ancestry(tmp_path, depth):
    source = tmp_path / "source"
    git(tmp_path, "init", "-b", "main", str(source))
    git(source, "config", "user.email", "tester@example.invalid")
    git(source, "config", "user.name", "Test")
    workflow = "filter.yml"
    (source / workflow).write_text("on: {pull_request: {paths: ['src/**']}}\n")
    git(source, "add", workflow)
    git(source, "commit", "-m", "Shared workflow")
    git(source, "switch", "-c", "topic")
    (source / "notes.md").write_text("change")
    git(source, "add", "notes.md")
    git(source, "commit", "-m", "Outside filter")
    head = git(source, "rev-parse", "HEAD")
    git(source, "update-ref", "refs/pull/77/head", head)
    git(source, "switch", "main")
    git(source, "commit", "--allow-empty", "-m", "Advance base")
    base = git(source, "rev-parse", "HEAD")
    git(source, "cherry-pick", head)
    pull = {"number": 77, "base": {"sha": base, "ref": "main"}, "head": {"sha": head},
            "merge_commit_sha": git(source, "rev-parse", "HEAD"), "changed_files": 1}
    repo = tmp_path / "shallow"
    git(tmp_path, "clone", "--depth", str(depth), source.as_uri(), str(repo))
    git(repo, "fetch", "--depth=1", "origin", "refs/pull/77/head")
    with lo.repository_context(repo):
        with pytest.raises(lo.ObservationRefusal) as refusal:
            lo._conditional_applies(pull, {"files": ["notes.md"]}, workflow)
        command = str(refusal.value).partition("; run git ")[2].partition(" in the closeout checkout")[0]
        assert command.startswith("fetch ")
        git(repo, *shlex.split(command))
        assert not lo._conditional_applies(pull, {"files": ["notes.md"]}, workflow)


@pytest.mark.parametrize("case", ["capture", "binding_only", "wrong_branch", "no_ledger"])
def test_delivery_recipe_preserves_only_witnessed_worktree_through_clean_settlement(
    tmp_path, monkeypatch, capsys, case,
):
    """A first read after settlement loses Git proof even for a PR-bound ledger."""
    from lu_machinery.dispatcher import git as dispatch_git
    from lu_machinery.orchestration import task_closeout

    skills = Path(__file__).resolve().parents[2] / "agents_extensions/shared/skills/full-send"
    recipe = (skills / "references/delivery.md").read_text()
    (commands,) = [block for block in re.findall(r"```bash\n(.*?)```", recipe, re.S) if " bind-pr " in block]
    bind, capture = commands.replace("\\\n", " ").strip().splitlines()

    repo = tmp_path / "repo"
    git(tmp_path, "init", "-b", "main", str(repo))
    git(repo, "config", "user.email", "tester@example.invalid")
    git(repo, "config", "user.name", "Test User")
    (repo / ".gitignore").write_text(".worktrees/\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-m", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("LU_STATE_ROOT", str(tmp_path))
    monkeypatch.setattr(dispatch_git, "resolve_repo", lambda key: (repo, {}))
    branch = "codex/42-closeout"
    tree = add_worktree(repo, branch)
    (tree / "change").write_text("implementation\n")
    git(tree, "add", "change")
    git(tree, "commit", "-m", "implement\n\nX-Agent: codex/42-closeout")
    head = git(tree, "rev-parse", "HEAD")
    record = {
        "task_id": "42-closeout", "run_nonce": "attempt", "agent": "codex", "status": "done",
        "mode": "workspace-write", "worktree_branch": branch, "worktree_path": str(tree),
        "worktree_base_sha": git(repo, "rev-parse", "HEAD"),
    }
    (tasks / "42-closeout.json").write_text(json.dumps(record))
    template = _ledger()
    ledger = tl.build_lifecycle(
        template["identity"], author_family="codex", ac_snapshot=template["ac_snapshot"],
        required_checks=["CI Gate"], now=NOW,
    )
    path = tl.lifecycle_path(repo, ledger["identity"])
    github = _observation(_body())["github"]
    github["pr"].update(head_sha=head, head_branch="codex/other" if case == "wrong_branch" else branch)
    monkeypatch.setattr(task_closeout.GhGitHubAdapter, "_github_observation", lambda self, ledger: github)
    # The disposable file remote represents the same synthetic forge repository.
    monkeypatch.setattr(mc.rw, "_pr_repository", lambda root: github["repository"])
    values = {"$WORKTREE": str(tree), "$LEDGER": str(path), "$PR": "77", "$PR_BRANCH": github["pr"]["head_branch"]}

    def run(command):
        argv = shlex.split(command)
        assert argv[:4] == ["$PY", "-I", "-m", "lu_machinery.orchestration.task_closeout"]
        return task_closeout.main([values.get(arg, arg) for arg in argv[4:]])

    if case == "no_ledger":
        assert run(bind) == 2
        assert "lifecycle ledger not found" in capsys.readouterr().err
    else:
        tl.write_lifecycle(path, ledger)
        assert run(bind) == 0
        capsys.readouterr()
        assert tl.load_lifecycle(path)["pr"]["number"] == 77
        if case != "binding_only":
            assert run(capture) == 0
            receipt = json.loads(capsys.readouterr().out)["receipt"]
            local = receipt["observation"]["local"]
            assert local["dispatch_worktree_used"] and local["worktree_present"]
            assert local["worktree"] == str(tree.resolve())
            assert local["actual_worktree_branch"] == branch
            assert local["worktree_branch_matches"] is (case == "capture")
            assert local["commits"][0]["sha"] == head
            assert local["commits"][0]["x_agent_trailers"] == ["X-Agent: codex/42-closeout"]
            assert local["changed_paths"] == ["change"]

    git(repo, "merge", "--ff-only", branch)
    remote = tmp_path / "origin.git"
    git(tmp_path, "clone", "--bare", "--single-branch", "-b", "main", str(repo), str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "fetch", "origin")
    result = dispatch_git.settle_worktree(record, verified_merged_head=head)
    assert result == {"worktree_disposition": "removed", "worktree_disposition_reason": "clean"}
    assert not tree.exists() and not git(repo, "branch", "--list", branch)
    if case == "no_ledger":
        assert not path.exists()
        return
    saved = tl.load_lifecycle(path)
    github["pr"].update(state="MERGED", merge_sha=head, merged_at=NOW)
    after = task_closeout.GhGitHubAdapter(repo).observe(saved, now=NOW)
    assert not any(after["local"][key] for key in ("worktree_present", "local_branch_present", "remote_branch_present"))
    for ac, kind, url, details in (
        ("AC-IMPL", "test", None, {}),
        ("AC-REVIEW", "review", github["comments"][0]["url"],
         {"author_family": "codex", "reviewer_family": "gemini", "verdict": "pass"}),
        ("AC-MERGE", "github", github["pr"]["url"], {}),
    ):
        saved, _ = tl.add_evidence(
            saved, ac_id=ac, evidence_type=kind, summary="fixture proof", url=url,
            commit=head, details=details, recorded_at=NOW,
        )
    result = tl.evaluate(saved, after)
    blockers = result["hard_blockers"]
    if case == "capture":
        assert saved["observation_receipts"] == [receipt]
        assert blockers == [] and result["state"] == "MERGED"
    else:
        assert "implementation was not observed in a dispatch worktree" in blockers
        assert "the claimed dispatch worktree was absent from git worktree list" in blockers
        assert "the claimed dispatch worktree branch did not match Git authority" in blockers


@pytest.fixture
def observation_case(tmp_path, monkeypatch):
    repo = init_repo(tmp_path)
    monkeypatch.setenv("LU_STATE_ROOT", str(repo))
    monkeypatch.chdir(repo)
    git(repo, "config", "core.excludesFile", str(tmp_path / "excludes"))
    (tmp_path / "excludes").write_text(".agent/\nbatch_state/\n")
    worktree = add_worktree(repo, "codex/42-closeout")
    base = git(repo, "rev-parse", "HEAD")
    (worktree / "change").write_text("implementation\n")
    git(worktree, "add", "change")
    git(worktree, "commit", "-m", "implementation\n\nX-Agent: codex/example")
    head = git(worktree, "rev-parse", "HEAD")
    ledger = _ledger()
    state_file = tl.lifecycle_path(repo, ledger["identity"])
    tl.write_lifecycle(state_file, ledger)
    task = {
        "task_id": "example",
        "run_nonce": "attempt",
        "agent": "codex",
        "worktree_path": str(worktree),
        "worktree_branch": "codex/42-closeout",
        "worktree_base_sha": base,
        "final_branch_head_commit": head,
        "task_lifecycle": tl.carrier_projection(ledger, state_file=str(state_file)),
        "worktree_reap_proof": {
            "pr_state": "MERGED",
            "pr_number": 77,
            "pr_head_sha": head,
            "members": [{"task_id": "example", "branch": "codex/42-closeout", "head_sha": head}],
        },
    }
    location = "batch_state/preserved/example/attempt"
    bundle = repo / location
    bundle.mkdir(parents=True)
    (bundle / "proof.txt").write_text("preserved output\n")
    size = (bundle / "proof.txt").stat().st_size
    sha = hashlib.sha256((bundle / "proof.txt").read_bytes()).hexdigest()
    content = hashlib.sha256(json.dumps([("proof.txt", size, sha)]).encode()).hexdigest()
    manifest = {
        "task_id": "example",
        "owner": "example",
        "run_nonce": "attempt",
        "location": location,
        "paths": [{"path": "proof.txt", "size": size, "sha256": sha}],
        "content_sha256": content,
        "worktree_sha256": hashlib.sha256(str(worktree).encode()).hexdigest(),
    }
    manifest_file = bundle.with_suffix(".manifest.json")
    manifest_file.write_text(json.dumps(manifest))
    task["preserved_artifacts"] = {**manifest, "manifest_path": str(manifest_file.relative_to(repo))}
    tasks = repo / "batch_state/tasks"
    tasks.mkdir(parents=True)
    task_file = tasks / "example.json"
    task_file.write_text(json.dumps(task))
    push_file = repo / "push.json"
    push_file.write_text(
        json.dumps(
            {
                "head": head,
                "cwd": str(worktree),
                "remote_head": head,
                "status": "pushed_exact_head",
                "tracked_status": "",
                "steps": [{"name": "push", "exit_code": 0}],
            }
        )
    )
    # The primary must be clean; this source record is ignored in production too.
    with (tmp_path / "excludes").open("a") as f:
        f.write("push.json\n")
    return repo, worktree, state_file, task_file, manifest_file, push_file, head


def test_closeout_records_local_and_keeps_the_worktree(observation_case, monkeypatch):
    repo, worktree, state_file, _, _, _, head = observation_case
    monkeypatch.setattr(
        mc, "fetch_pr_info", lambda *a, **k: mc.PullRequestInfo(77, "MERGED", "codex/42-closeout", head)
    )
    monkeypatch.setattr(mc, "verify_branch_gone", lambda *a, **k: None)

    result = mc.run_merge_closeout(repo, 77, apply=True)

    local = tl._latest_premerge_local(tl.load_lifecycle(state_file))
    assert local is not None and local["commits"][0]["sha"] == head
    assert worktree.exists()
    assert not result.ok
    assert len(result.errors) == 1 and "merge_closeout does not remove worktrees" in result.errors[0]


@pytest.mark.parametrize("layout", ["separate_state_root", "state_root_is_checkout"])
def test_local_git_probes_owning_checkout_not_state_root(tmp_path, monkeypatch, layout):
    """Defect class: the state root stood in for the Git checkout (#1692).

    A separate plain state root made every closeout probe fail with "not a git
    repository". The probe must use the checkout that owns ``repo_root``, still
    prove it clean and the task worktree and branch gone, and refuse with a typed
    reason when no checkout owns the root.
    """
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    repo = init_repo(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("LU_STATE_ROOT", str(state if layout == "separate_state_root" else repo))
    worktree = add_worktree(repo, "codex/42-closeout")

    for root in (repo, worktree):
        local = tl.observe_local_git(root, head_sha=None, branch="codex/42-closeout", worktree=str(worktree))
        assert local["primary_checkout"] == str(repo.resolve())
        assert local["primary_clean"] is True
        assert local["worktree_present"] and local["dispatch_worktree_used"] and local["local_branch_present"]
        assert lo._local_paths(local)["worktree"] == ".worktrees/dispatch/codex-42-closeout"
    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    assert tl.observe_local_git(worktree, head_sha=None, branch=None, worktree=None)["primary_clean"] is False
    git(repo, "checkout", "--", "README.md")
    git(repo, "worktree", "remove", str(worktree))
    git(repo, "branch", "-D", "codex/42-closeout")
    gone = tl.observe_local_git(repo, head_sha=None, branch="codex/42-closeout", worktree=str(worktree))
    assert gone["primary_clean"] is True
    assert not gone["worktree_present"] and not gone["local_branch_present"]

    for unknown in (state, tmp_path / "origin.git"):
        with pytest.raises(tl.LifecycleError, match="primary checkout unknown"):
            tl.observe_local_git(unknown, head_sha=None, branch=None, worktree=None)


def test_recovery_appends_and_is_idempotent(observation_case):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, state_file, task, manifest, push, head = observation_case
    git(repo, "worktree", "remove", str(worktree))
    # The older producer uses local_head/push_exit_code. Its task/run binding
    # comes from the common reaper's verified inventory, not a rewritten task.
    bundle = manifest.with_suffix("").with_suffix("")
    push = bundle / "push.json"
    push.write_text(json.dumps({
        "local_head": head, "remote_head": head, "push_exit_code": 0,
        "cwd": str(worktree), "branch": "codex/42-closeout",
    }))
    saved_manifest = json.loads(manifest.read_text())
    saved_manifest["paths"] = lo.ignored_task_output._path_inventory(bundle, ["proof.txt", "push.json"])
    saved_manifest["content_sha256"] = lo.ignored_task_output._content_digest(bundle, ["proof.txt", "push.json"])
    manifest.write_text(json.dumps(saved_manifest))
    saved_task = json.loads(task.read_text())
    saved_task["preserved_artifacts"] = saved_manifest
    task.write_text(json.dumps(saved_task))
    # Custody copies retain the original manifest layout and bytes. Legacy
    # membership must resolve beside that manifest, not at the old root.
    relocated = repo / "batch_state/copies" / saved_manifest["location"]
    relocated.parent.mkdir(parents=True)
    shutil.copytree(bundle, relocated)
    copied_manifest = relocated.with_suffix(".manifest.json")
    shutil.copyfile(manifest, copied_manifest)
    manifest, push = copied_manifest, relocated / "push.json"
    before = tl.load_lifecycle(state_file)
    receipt, replayed = lo.recover(
        repo, state_file=state_file, task_file=task, manifest_file=manifest, push_file=push, now=NOW
    )
    after = tl.load_lifecycle(state_file)
    assert replayed is False
    assert len(after["observation_receipts"]) == len(before["observation_receipts"]) + 1
    assert after["evidence"] == before["evidence"]
    local = tl._latest_premerge_local(after)
    assert local["recovered_from_preserved"]["task_id"] == "example"
    assert local["commits"][0]["sha"] == head
    assert not worktree.exists()
    again, replayed = lo.recover(
        repo, state_file=state_file, task_file=task, manifest_file=manifest, push_file=push, now=NOW
    )
    assert replayed is True
    assert again["id"] == receipt["id"]
    assert len(tl.load_lifecycle(state_file)["observation_receipts"]) == 1


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        ("missing_bundle", "RECOVERY_INPUT_UNAVAILABLE"),
        ("bundle_bytes", "RECOVERY_BUNDLE_DIGEST_MISMATCH"),
        ("different_task", "RECOVERY_TASK_MISMATCH"),
        ("different_branch", "RECOVERY_BRANCH_MISMATCH"),
        ("missing_commits", "RECOVERY_COMMITS_MISSING"),
        ("absent_commit_object", "RECOVERY_COMMIT_ANCESTRY_MISMATCH"),
        ("failed_push", "RECOVERY_PUSH_UNPROVEN"),
        ("different_push_head", "RECOVERY_PUSH_UNPROVEN"),
        ("different_lifecycle", "RECOVERY_LIFECYCLE_MISMATCH"),
        ("unmerged", "RECOVERY_MERGED_PR_UNPROVEN"),
        ("worktree_hash", "RECOVERY_WORKTREE_MISMATCH"),
        ("missing_preservation", "RECOVERY_BUNDLE_MISMATCH"),
        ("present_worktree", "RECOVERY_WORKTREE_STILL_PRESENT"),
        ("malformed_push", "RECOVERY_INPUT_INVALID"),
        ("missing_task_id", "RECOVERY_TASK_MISMATCH"),
        ("empty_commit_range", "RECOVERY_COMMITS_MISSING"),
    ],
)
def test_recovery_refuses_without_append(observation_case, mutation, reason):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, ledger, task_file, manifest, push_file, _ = observation_case
    if mutation != "present_worktree":
        git(repo, "worktree", "remove", str(worktree))
    task = json.loads(task_file.read_text())
    push = json.loads(push_file.read_text())
    if mutation == "missing_bundle":
        manifest.unlink()
    elif mutation == "bundle_bytes":
        (manifest.with_suffix("").with_suffix("") / "proof.txt").write_text("tampered")
    elif mutation == "different_task":
        task["task_id"] = "other"
    elif mutation == "different_branch":
        task["worktree_branch"] = "codex/other"
    elif mutation == "missing_commits":
        task["worktree_base_sha"] = None
    elif mutation == "absent_commit_object":
        task["worktree_base_sha"] = "f" * 40
    elif mutation == "failed_push":
        push["steps"][0]["exit_code"] = 1
    elif mutation == "different_push_head":
        push["remote_head"] = "f" * 40
    elif mutation == "different_lifecycle":
        task["task_lifecycle"]["lifecycle_id"] = "sha256:" + "f" * 64
    elif mutation == "unmerged":
        task["worktree_reap_proof"]["pr_state"] = "OPEN"
    elif mutation == "worktree_hash":
        task["worktree_path"] += "-other"
        push["cwd"] = task["worktree_path"]
    elif mutation == "missing_preservation":
        task.pop("preserved_artifacts")
    elif mutation == "malformed_push":
        push["steps"] = [None]
    elif mutation == "missing_task_id":
        task.pop("task_id")
    elif mutation == "empty_commit_range":
        task["worktree_base_sha"] = task["final_branch_head_commit"]
        git(repo, "update-ref", "refs/remotes/origin/main", task["final_branch_head_commit"])
    task_file.write_text(json.dumps(task))
    push_file.write_text(json.dumps(push))
    before = ledger.read_bytes()
    with pytest.raises(lo.ObservationRefusal, match=reason):
        lo.recover(repo, state_file=ledger, task_file=task_file, manifest_file=manifest, push_file=push_file, now=NOW)
    assert ledger.read_bytes() == before


@pytest.mark.parametrize("source", ["task", "manifest", "push", "bundle"])
def test_recovered_receipt_rechecks_all_digests(observation_case, source):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, ledger, task, manifest, push, _ = observation_case
    git(repo, "worktree", "remove", str(worktree))
    lo.recover(repo, state_file=ledger, task_file=task, manifest_file=manifest, push_file=push, now=NOW)
    path = {
        "task": task,
        "manifest": manifest,
        "push": push,
        "bundle": manifest.with_suffix("").with_suffix("") / "proof.txt",
    }[source]
    path.write_bytes(path.read_bytes() + b" ")
    data = tl.load_lifecycle(ledger)
    assert tl._latest_premerge_local(data) is None
    local = data["observation_receipts"][-1]["observation"]["local"]
    expected = "RECOVERY_BUNDLE_DIGEST_MISMATCH" if source == "bundle" else "RECOVERY_DIGEST_MISMATCH"
    assert lo.recovery_refusal(data, local) == expected
    with pytest.raises(lo.ObservationRefusal, match=expected):
        lo.recover(repo, state_file=ledger, task_file=task, manifest_file=manifest, push_file=push, now=NOW)


@pytest.mark.parametrize("closeout_shape", ["current", "before_fr01b"])
def test_recovered_receipt_checks_authoritative_pr_branch_and_ancestry(observation_case, monkeypatch, closeout_shape):
    from lu_machinery.orchestration import lifecycle_observation as lo
    from lu_machinery.orchestration.task_closeout import GhGitHubAdapter

    repo, worktree, ledger, task, manifest, push, head = observation_case
    git(repo, "worktree", "remove", str(worktree))
    original = json.loads(task.read_text())
    original.pop("worktree_reap_proof")
    bundle = manifest.with_suffix("").with_suffix("")
    closeout = bundle / "closeout.json"
    # A current closeout removes nothing; one written before FR-01b proves its removal row.
    worktree_proof = {"matched_worktrees": []} if closeout_shape == "current" else {
        "matched_worktrees": [str(worktree)],
        "reap_results": [{"path": str(worktree), "branch": "codex/42-closeout",
                          "action": "preserved_then_removed", "error": None}],
    }
    closeout.write_text(json.dumps({
        "pr": {"number": 77, "state": "MERGED", "head_ref_name": "codex/42-closeout", "head_sha": head,
               "repository": tl.load_lifecycle(ledger)["identity"]["repository"]},
        "apply": True, "ok": True, "errors": [], **worktree_proof,
        "branch_status": {"branch": "codex/42-closeout", "remote_gone": True, "local_gone": True},
    }))
    saved_manifest = json.loads(manifest.read_text())
    saved_manifest["paths"] = lo.ignored_task_output._path_inventory(bundle, ["closeout.json", "proof.txt"])
    saved_manifest["content_sha256"] = lo.ignored_task_output._content_digest(bundle, ["closeout.json", "proof.txt"])
    manifest.write_text(json.dumps(saved_manifest))
    original["preserved_artifacts"] = saved_manifest
    task.write_text(json.dumps(original))
    pr = {"number": 77, "url": tl.load_lifecycle(ledger)["pr"]["url"], "state": "MERGED",
          "head_branch": "codex/42-closeout", "head_sha": head, "merge_sha": git(repo, "rev-parse", "main")}
    reads = []
    monkeypatch.setattr(GhGitHubAdapter, "_read_pr", lambda self, repository, number: reads.append((repository, number)) or pr)
    before = task.read_bytes()
    lo.recover(repo, state_file=ledger, task_file=task, manifest_file=manifest, push_file=push, now=NOW,
               closeout_file=closeout, merged_pr=pr)
    assert reads == [(tl.load_lifecycle(ledger)["identity"]["repository"], 77)]
    assert task.read_bytes() == before
    data = tl.load_lifecycle(ledger)
    assert tl._latest_premerge_local(data, branch="codex/other", head_sha=head) is None
    assert tl._latest_premerge_local(data, branch="codex/42-closeout", head_sha=git(repo, "rev-parse", "main")) is None
    observation = _observation(_body(), pr_state="MERGED", clean=True)
    observation["github"]["pr"]["head_sha"] = head
    observation["github"]["pr"]["head_branch"] = "codex/other"
    assert "RECOVERY_BRANCH_MISMATCH" in tl.evaluate(data, observation)["hard_blockers"]


def test_closeout_retains_everything_when_observation_write_fails(observation_case, monkeypatch):
    repo, worktree, _, _, _, _, head = observation_case
    monkeypatch.setattr(
        mc, "fetch_pr_info", lambda *a, **k: mc.PullRequestInfo(77, "MERGED", "codex/42-closeout", head)
    )
    monkeypatch.setattr(tl, "write_lifecycle", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    monkeypatch.setattr(mc, "verify_branch_gone", lambda *a, **k: pytest.fail("must not remove branches"))
    result = mc.run_merge_closeout(repo, 77, apply=True)
    assert not result.ok
    assert result.errors == ["lifecycle observation refused: disk full"]
    assert worktree.exists()


def test_capture_replays_without_changing_ledger(observation_case):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, ledger, *_ = observation_case
    assert lo.before_reap(repo, worktree)[0]["status"] == "recorded"
    before = ledger.read_bytes()
    assert lo.before_reap(repo, worktree) == []
    assert ledger.read_bytes() == before


def test_capture_after_fast_forward_merge_keeps_commits(observation_case):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, ledger, *_, head = observation_case
    git(repo, "merge", "--ff-only", head)
    git(repo, "update-ref", "refs/remotes/origin/main", head)
    lo.before_reap(repo, worktree)
    assert tl._latest_premerge_local(tl.load_lifecycle(ledger))["commits"][0]["sha"] == head


def test_recovery_cli_appends_without_network(observation_case, capsys):
    from lu_machinery.orchestration import task_closeout

    repo, worktree, ledger, task, manifest, push, _ = observation_case
    git(repo, "worktree", "remove", str(worktree))
    args = [
        "--repo-root",
        str(repo),
        "recover-local",
        "--state-file",
        str(ledger),
        "--task-record",
        str(task),
        "--preserved-manifest",
        str(manifest),
        "--push-record",
        str(push),
    ]
    assert task_closeout.main(args) == 0
    assert json.loads(capsys.readouterr().out)["replayed"] is False
    assert task_closeout.main(args) == 0
    assert json.loads(capsys.readouterr().out)["replayed"] is True


def test_no_ledger_keeps_existing_reap_path(observation_case):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, _, task_file, *_ = observation_case
    task = json.loads(task_file.read_bytes())
    task.pop("task_lifecycle")
    task_file.write_text(json.dumps(task))
    assert lo.before_reap(repo, worktree) == []


def test_missing_claimed_ledger_refuses_reap(observation_case):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, ledger, *_ = observation_case
    ledger.unlink()
    with pytest.raises(lo.ObservationRefusal, match="LIFECYCLE_LEDGER_MISSING"):
        lo.before_reap(repo, worktree)


def test_capture_wrong_branch_refuses_reap(observation_case):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, _, task_file, *_ = observation_case
    task = json.loads(task_file.read_bytes())
    task["worktree_branch"] = "codex/other"
    task_file.write_text(json.dumps(task))
    with pytest.raises(lo.ObservationRefusal, match="LIFECYCLE_LOCAL_OBSERVATION_INCOMPLETE"):
        lo.before_reap(repo, worktree)


def test_blank_bypass_reason_refuses(observation_case):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, *_ = observation_case
    with pytest.raises(lo.ObservationRefusal, match="LIFECYCLE_OBSERVATION_BYPASS_REASON_REQUIRED"):
        lo.before_reap(repo, worktree, no_lifecycle_observation=" ")


def test_missing_bundle_cli_returns_typed_refusal(observation_case, capsys):
    from lu_machinery.orchestration import task_closeout

    repo, worktree, ledger, task, manifest, push, _ = observation_case
    git(repo, "worktree", "remove", str(worktree))
    manifest.unlink()
    assert (
        task_closeout.main(
            [
                "--repo-root",
                str(repo),
                "recover-local",
                "--state-file",
                str(ledger),
                "--task-record",
                str(task),
                "--preserved-manifest",
                str(manifest),
                "--push-record",
                str(push),
            ]
        )
        == 2
    )
    assert json.loads(capsys.readouterr().err) == {"error": "RECOVERY_INPUT_UNAVAILABLE"}


def test_capture_uses_explicit_lifecycle_locator(observation_case):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, ledger, task_file, *_ = observation_case
    custom = repo / ".agent/custom-ledger.json"
    ledger.rename(custom)
    task = json.loads(task_file.read_bytes())
    task["task_lifecycle"]["state_file"] = str(custom)
    task_file.write_text(json.dumps(task))
    assert lo.before_reap(repo, worktree)[0]["status"] == "recorded"
    assert tl._latest_premerge_local(tl.load_lifecycle(custom)) is not None


def _assert_no_host_paths(value, repo):
    if isinstance(value, dict):
        for item in value.values():
            _assert_no_host_paths(item, repo)
    elif isinstance(value, list):
        for item in value:
            _assert_no_host_paths(item, repo)
    elif isinstance(value, str):
        assert not value.startswith("/"), value
        assert str(repo) not in value, value


def test_capture_receipt_has_no_host_paths(observation_case):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, ledger, *_ = observation_case
    lo.before_reap(repo, worktree)
    _assert_no_host_paths(tl.load_lifecycle(ledger)["observation_receipts"], repo)
    local = tl._latest_premerge_local(tl.load_lifecycle(ledger))
    assert local["primary_checkout"] == "."
    assert local["worktree"] == ".worktrees/dispatch/codex-42-closeout"


def test_recovery_receipt_and_cli_have_no_host_paths(observation_case, capsys, monkeypatch):
    from lu_machinery.orchestration import task_closeout

    repo, worktree, ledger, task, manifest, push, _ = observation_case
    git(repo, "worktree", "remove", str(worktree))
    # --repo-root must supply validation context even from another directory.
    monkeypatch.chdir(repo.parent)
    assert task_closeout.main([
        "--repo-root", str(repo), "recover-local", "--state-file", str(ledger),
        "--task-record", str(task), "--preserved-manifest", str(manifest), "--push-record", str(push),
    ]) == 0
    _assert_no_host_paths(json.loads(capsys.readouterr().out), repo)
    _assert_no_host_paths(tl.load_lifecycle(ledger)["observation_receipts"], repo)


@pytest.mark.parametrize("name", ["manifest", "task", "push"])
@pytest.mark.parametrize("locator", ["../outside.json", "/outside.json", "link/outside.json"])
def test_recovery_refuses_escaping_locators(observation_case, tmp_path, name, locator):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, ledger, task, manifest, push, _ = observation_case
    git(repo, "worktree", "remove", str(worktree))
    lo.recover(repo, state_file=ledger, task_file=task, manifest_file=manifest, push_file=push, now=NOW)
    (repo / "link").symlink_to(tmp_path, target_is_directory=True)
    data = tl.load_lifecycle(ledger)
    local = data["observation_receipts"][-1]["observation"]["local"]
    local["recovered_from_preserved"]["inputs"][name]["path"] = locator
    assert lo.recovery_refusal(data, local) == "RECOVERY_LOCATOR_INVALID"


def test_relocated_recovery_receipt_still_verifies(observation_case, tmp_path, monkeypatch):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, ledger, task, manifest, push, head = observation_case
    git(repo, "worktree", "remove", str(worktree))
    receipt, _ = lo.recover(
        repo, state_file=ledger, task_file=task, manifest_file=manifest, push_file=push, now=NOW
    )
    relocated = tmp_path / "relocated"
    repo.rename(relocated)
    monkeypatch.setenv("LU_STATE_ROOT", str(relocated))
    monkeypatch.chdir(relocated)
    data = tl.load_lifecycle(relocated / ledger.relative_to(repo))
    local = data["observation_receipts"][-1]["observation"]["local"]
    assert lo.recovery_refusal(data, local, head_sha=head, branch="codex/42-closeout") is None
    assert tl._latest_premerge_local(data) == local
    again, replayed = lo.recover(
        relocated, state_file=relocated / ledger.relative_to(repo), task_file=relocated / task.relative_to(repo),
        manifest_file=relocated / manifest.relative_to(repo), push_file=relocated / push.relative_to(repo), now=NOW,
    )
    assert replayed is True
    assert again == receipt
    _assert_no_host_paths(again, repo)


def test_existing_absolute_observation_still_reads_without_rewrite(observation_case):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, ledger, *_, head = observation_case
    local = tl.observe_local_git(repo, head_sha=head, branch="codex/42-closeout", worktree=str(worktree))
    assert local["primary_checkout"] == str(repo)
    assert local["worktree"] == str(worktree)
    observation = _observation(_body())
    observation["local"] = local
    updated, _, _ = tl.reconcile(tl.load_lifecycle(ledger), observation, now=NOW)
    tl.write_lifecycle(ledger, updated)
    before = ledger.read_bytes()
    assert lo.before_reap(repo, worktree) == []
    assert ledger.read_bytes() == before
    assert tl._latest_premerge_local(tl.load_lifecycle(ledger)) == local


@pytest.mark.parametrize("operation", ["capture", "recover"])
@pytest.mark.parametrize("history", ["unchanged_main", "advanced_main", "merged_main", "fast_forward"])
def test_observation_counts_only_task_history(observation_case, operation, history):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, state_file, task_file, manifest, push_file, first = observation_case
    if history in {"advanced_main", "merged_main"}:
        for count in (2, 4):
            name = f"main-only-{count}"
            (repo / name).write_text("unrelated PR\n")
            git(repo, "add", name)
            git(repo, "commit", "-m", "squashed PR\n\n" + "\n".join(
                f"X-Agent: claude/unrelated-{i}" for i in range(count)
            ))
        git(repo, "push", "origin", "main")
    if history == "merged_main":
        # This task's second commit includes the main integration. Its own
        # change and trailer must still be observed and validated.
        git(worktree, "merge", "--no-ff", "--no-commit", "origin/main")
    (worktree / "second-change").write_text("second task change\n")
    git(worktree, "add", "second-change")
    git(worktree, "commit", "-m", "second implementation\n\nX-Agent: codex/example")
    head = git(worktree, "rev-parse", "HEAD")
    if history == "fast_forward":
        git(repo, "merge", "--ff-only", head)
        git(repo, "update-ref", "refs/remotes/origin/main", head)
    task = json.loads(task_file.read_bytes())
    task["final_branch_head_commit"] = head
    task["worktree_reap_proof"]["pr_head_sha"] = head
    task["worktree_reap_proof"]["members"][0]["head_sha"] = head
    task_file.write_text(json.dumps(task))
    push = json.loads(push_file.read_bytes())
    push.update(head=head, remote_head=head)
    push_file.write_text(json.dumps(push))

    if operation == "capture":
        assert lo.before_reap(repo, worktree)[0]["status"] == "recorded"
    else:
        git(repo, "worktree", "remove", str(worktree))
        lo.recover(repo, state_file=state_file, task_file=task_file, manifest_file=manifest, push_file=push_file, now=NOW)
    ledger = tl.load_lifecycle(state_file)
    local = tl._latest_premerge_local(ledger)
    assert [commit["sha"] for commit in local["commits"]] == [head, first]
    assert local["changed_paths"] == ["change", "second-change"]
    github = ledger["observation_receipts"][-1]["observation"]["github"]
    assert "pr" not in github
    assert "local capture only" in github["error"]
    assert "authoritative PR does not match the lifecycle binding" in ledger["observation_receipts"][-1]["hard_blockers"]
    assert tl._local_readiness(local) == []


def test_task_commit_range_refuses_ambiguous_absorbed_merge(observation_case):
    from lu_machinery.orchestration import lifecycle_observation as lo

    repo, worktree, ledger, task_file, *_ = observation_case
    base = json.loads(task_file.read_bytes())["worktree_base_sha"]
    (repo / "main-only").write_text("unrelated PR\n")
    git(repo, "add", "main-only")
    git(repo, "commit", "-m", "main update\n\nX-Agent: claude/unrelated")
    git(repo, "push", "origin", "main")
    git(worktree, "merge", "--no-ff", "origin/main", "-m", "integration\n\nX-Agent: codex/example")
    head = git(worktree, "rev-parse", "HEAD")
    git(repo, "merge", "--ff-only", head)
    git(repo, "update-ref", "refs/remotes/origin/main", head)

    with pytest.raises(tl.LifecycleError, match="task range is ambiguous"):
        tl.task_commit_range(repo, head, base)
    local = tl.observe_local_git(repo, head_sha=head, branch="codex/42-closeout", worktree=str(worktree), base_sha=base)
    assert local["commits"] == []
    assert local["changed_paths"] == []
    assert tl._local_readiness(local) == ["no task commits were available for X-Agent validation"]
    before = ledger.read_bytes()
    with pytest.raises(lo.ObservationRefusal, match="LIFECYCLE_LOCAL_OBSERVATION_INCOMPLETE"):
        lo.before_reap(repo, worktree)
    assert ledger.read_bytes() == before


@pytest.mark.parametrize(
    ("payload_slug", "job_slug", "refusal"),
    [
        ("org/repo", "org/repo", None),
        ("ORG/Repo", "NewOrg/Repo", None),
        ("neworg/repo", "neworg/repo", None),
        ("org/repo", "neworg/repo", None),
        ("evil/repo", "evil/repo", "CLOSEOUT_MERGED_PR_MISMATCH"),
        ("org/repo", "evil/repo", "CLOSEOUT_JOB_RUN_MISMATCH"),
    ],
)
def test_merged_run_evidence_binds_either_baked_slug_of_the_ledger_repository(
    bound_case, observation_case, monkeypatch, payload_slug, job_slug, refusal
):
    """Defect class: a payload naming the other baked slug (or an ASCII case variant) of the same
    repository is refused, or a slug with the same repository name under another owner is accepted
    (ledger and evidence recorded as org/repo or ORG/Repo; separate reads may mix the two baked
    slugs and ASCII case variants, including child recovery and replay)."""
    from copy import deepcopy

    from lu_machinery.orchestration import task_identity

    transferred_catalog(monkeypatch)
    _, observation, pull, run, jobs = bound_case
    run_url = f"https://github.com/{payload_slug}/actions/runs/123"
    pull["html_url"] = f"https://github.com/{payload_slug}/pull/77"
    pull["base"]["repo"]["full_name"] = payload_slug
    run.update(html_url=run_url, repository={"full_name": payload_slug})
    jobs[0]["html_url"] = f"https://github.com/{job_slug}/actions/runs/123/job/456"
    observation["github"]["pr"]["url"] = pull["html_url"]

    if refusal:
        with pytest.raises(lo.ObservationRefusal, match=refusal):
            closeout_fixtures.derive(bound_case)
    else:
        _, report = closeout_fixtures.derive(bound_case)
        assert report["run_url"] == run_url
        assert [item["executed"][0]["url"] for item in report["criteria"]] == [jobs[0]["html_url"]]

    # Child recovery and replay must bind either baked slug (including ASCII case variants) for carrier
    # and PR URLs, and refuse foreign or non-ASCII look-alike slugs.
    repo, worktree, child_file, task_file, manifest, push_file, head = observation_case
    child = tl.load_lifecycle(child_file)
    if payload_slug == "ORG/Repo":
        # Exercise a schema-valid mixed-case child ledger paired with mixed-case and canonical PR URLs.
        cased_identity = deepcopy(child["identity"])
        cased_identity.update(
            repository="ORG/Repo",
            github_issue_url="https://github.com/ORG/Repo/issues/42",
            stream_epic_url="https://github.com/ORG/Repo/issues/10",
        )
        child = tl.build_lifecycle(
            cased_identity, author_family="codex", ac_snapshot=child["ac_snapshot"],
            required_checks=["CI Gate"], now=NOW, pr_number=77,
        )
        child_file = tl.lifecycle_path(repo, cased_identity)
        tl.write_lifecycle(child_file, child)
    carrier_slug = "NewOrg/Repo" if payload_slug in {"neworg/repo", "ORG/Repo"} else "org/repo"
    earlier_identity = deepcopy(child["identity"])
    earlier_identity.update(
        repository=carrier_slug,
        github_issue_number=41,
        github_issue_url=f"https://github.com/{carrier_slug}/issues/41",
        stream_epic_url=f"https://github.com/{carrier_slug}/issues/10",
        visible_title=task_identity.visible_title(
            semantic_title=earlier_identity["semantic_title"],
            github_issue_number=41,
            task_family=earlier_identity["task_family"],
        ),
    )
    earlier_identity["carriers"] = dict.fromkeys(earlier_identity["carriers"], earlier_identity["visible_title"])
    earlier = tl.build_lifecycle(
        earlier_identity, author_family="codex", ac_snapshot=child["ac_snapshot"],
        required_checks=["CI Gate"], now=NOW, pr_number=76,
    )
    earlier_file = tl.lifecycle_path(repo, earlier_identity)
    tl.write_lifecycle(earlier_file, earlier)
    task = json.loads(task_file.read_text())
    task["task_lifecycle"] = tl.carrier_projection(earlier, state_file=str(earlier_file))
    task_file.write_text(json.dumps(task))
    git(repo, "worktree", "remove", str(worktree))
    recover_kwargs = dict(
        state_file=child_file, task_file=task_file, manifest_file=manifest, push_file=push_file, now=NOW,
    )
    first_pr = {
        "number": 77, "url": f"https://github.com/{payload_slug}/pull/77",
        "state": "MERGED", "head_sha": head, "head_branch": task["worktree_branch"],
    }
    replay_pr = {**first_pr, "url": f"https://github.com/{job_slug}/pull/77"}
    if payload_slug == "evil/repo":
        with pytest.raises(lo.ObservationRefusal, match="RECOVERY_CHILD_PR_MISMATCH"):
            lo.recover(repo, **recover_kwargs, child_pr=first_pr)
        return
    receipt, replayed = lo.recover(repo, **recover_kwargs, child_pr=first_pr)
    assert replayed is False
    if job_slug == "evil/repo":
        with pytest.raises(lo.ObservationRefusal, match="RECOVERY_CHILD_PR_MISMATCH"):
            lo.recover(repo, **recover_kwargs, child_pr=replay_pr)
        return
    again, replayed = lo.recover(repo, **recover_kwargs, child_pr=replay_pr)
    assert replayed is True and again == receipt
    if payload_slug == "ORG/Repo":
        # Case-only replay and exact-host/suffix guards hold on mixed-case ledgers too.
        lower_again, lower_replayed = lo.recover(
            repo, **recover_kwargs, child_pr={**first_pr, "url": "https://github.com/org/repo/pull/77"},
        )
        assert lower_replayed is True and lower_again == receipt
        for bad_url in (
            "HTTPS://GITHUB.COM/org/repo/pull/77",
            "https://github.com/org/repo/PULL/77",
            "https://github.com/org/repo\u212a/pull/77",
        ):
            with pytest.raises(lo.ObservationRefusal, match="RECOVERY_CHILD_PR_MISMATCH"):
                lo.recover(repo, **recover_kwargs, child_pr={**first_pr, "url": bad_url})


direct_case = closeout_fixtures.direct_case


@pytest.mark.parametrize("defect", ["mode", "event", "workflow", "job", "check", "review", "cleanup", "step"])
def test_direct_replay_cannot_replace_delivery_or_execution_proof(direct_case, tmp_path, defect):
    """A recomputed digest and copied green flags cannot prove an invalid direct merge."""
    ledger, observation, *_ = direct_case
    updated, report = mc.collect_merged_run_evidence(tmp_path, ledger, observation, now=NOW)
    assert report["closure_ready"]
    execution = report["execution"]
    if defect == "mode":
        execution["queue_enabled"] = True
    elif defect == "event":
        execution["runs"][1]["event"] = "push"
    elif defect == "workflow":
        execution["runs"][2]["path"] = execution["runs"][0]["path"]
    elif defect == "job":
        execution["jobs"][0]["head_sha"] = report["merge_sha"]
    elif defect == "check":
        observation["github"]["pr"]["checks"][0]["status"] = "PENDING"
    elif defect == "review":
        observation["github"]["comments"] = []
    elif defect == "cleanup":
        observation["local"]["worktree_present"] = True
    else:
        execution["jobs"][-1]["steps"][0]["conclusion"] = "skipped"
    report["execution_sha256"] = tl.digest(execution)
    if defect in {"review", "cleanup", "step"}:
        assert not lo.validated_merged_criteria(updated, observation)["closure_ready"]
    else:
        with pytest.raises(lo.ObservationRefusal, match="CLOSEOUT_"):
            lo.validated_merged_criteria(updated, observation)
