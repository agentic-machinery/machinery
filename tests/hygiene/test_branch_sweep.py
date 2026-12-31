"""Branch deletion contract using local repositories and injected PR evidence."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
from pathlib import Path

import pytest

from lu_machinery.hygiene import branch_sweep as sweep
from lu_machinery.orchestration.worktree_git import PullRequestState
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.hygiene import test_branch_sweep_archive_expired as archive

remote_guards = archive.remote_guards
pytestmark = pytest.mark.usefixtures("configured_roots")



def git(repo: Path, *args: str) -> str:
    # Fixture seeding pushes main to a disposable bare origin; the host's
    # production pre-push hook correctly forbids agents pushing real main.
    command = ["git", "-c", "core.hooksPath=/dev/null", *args] if args[0] == "push" else ["git", *args]
    result = subprocess.run(command, cwd=repo, capture_output=True, text=True, check=False, timeout=30)
    assert result.returncode == 0, f"git {args[0]} failed: {result.stderr}"
    return result.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")
    remote = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True, timeout=30)
    root = tmp_path / "checkout"
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.invalid")
    (root / "readme").write_text("base\n")
    git(root, "add", "readme")
    git(root, "commit", "-m", "base")
    git(root, "remote", "add", "origin", str(remote))
    git(root, "push", "-u", "origin", "main")
    monkeypatch.setenv("LU_STATE_ROOT", str(root))
    return root


def test_git_default_text_input_and_output(repo: Path) -> None:
    content = "ordinary UTF-8: \u00e9\n"
    raw = content.encode("utf-8")
    expected = hashlib.sha1(f"blob {len(raw)}\0".encode("ascii") + raw).hexdigest()
    result = sweep._git(repo, "hash-object", "--stdin", input=content)
    assert result.returncode == 0
    assert result.stdout == expected + "\n"
    assert result.stderr == ""


def test_git_binary_mode_preserves_input_and_output(repo: Path) -> None:
    content = b"arbitrary: \xff\x00\r\nnext\rline\n"
    expected = hashlib.sha1(f"blob {len(content)}\0".encode("ascii") + content).hexdigest()
    stored = sweep._git(repo, "hash-object", "-w", "--stdin", input=content, text=False)
    assert stored.returncode == 0
    assert stored.stdout == (expected + "\n").encode("ascii")
    assert stored.stderr == b""
    read = sweep._git(repo, "cat-file", "blob", expected, text=False)
    assert read.returncode == 0
    assert read.stdout == content
    assert read.stderr == b""
    with pytest.raises(UnicodeDecodeError):
        sweep._git(repo, "cat-file", "blob", expected)


def test_git_failure_keeps_default_text_and_binary_diagnostics(repo: Path) -> None:
    text = sweep._git(repo, "rev-parse", "--verify", "refs/heads/absent")
    binary = sweep._git(repo, "rev-parse", "--verify", "refs/heads/absent", text=False)
    assert text.returncode == binary.returncode == 128
    assert text.stdout == ""
    assert binary.stdout == b""
    assert text.stderr == "fatal: Needed a single revision\n"
    assert binary.stderr == b"fatal: Needed a single revision\n"


def branch(repo: Path, name: str, *, unique: bool = False, remote: bool = True) -> str:
    git(repo, "branch", name, "main")
    if unique:
        parent = git(repo, "rev-parse", "main")
        tree = git(repo, "rev-parse", "main^{tree}")
        new_head = git(repo, "commit-tree", tree, "-p", parent, "-m", name)
        git(repo, "update-ref", f"refs/heads/{name}", new_head)
    sha = git(repo, "rev-parse", f"refs/heads/{name}")
    if remote:
        git(repo, "push", "origin", name)
    return sha


def lookup(states: dict[str, list[PullRequestState]] | None = None, error: str | None = None):
    states = states or {}
    return lambda _repo, name: (states.get(name, []), error)


def only(repo: Path, name: str, *, apply: bool = False, states=None, error=None) -> sweep.Decision:
    return next(
        item
        for item in sweep.sweep(
            repo,
            apply=apply,
            pr_lookup=lookup(states, error),
            protected_lookup=lambda _repo: set(),
        )
        if item.branch == name
    )


def test_open_pr_is_never_deleted(repo: Path) -> None:
    sha = branch(repo, "codex/open", unique=True)
    item = only(repo, "codex/open", apply=True, states={"codex/open": [PullRequestState(1, "OPEN", sha)]})
    assert item.classification == "skipped-open-PR"
    assert git(repo, "ls-remote", "--heads", "origin", "codex/open")


def test_registered_worktree_is_never_deleted(repo: Path, tmp_path: Path) -> None:
    branch(repo, "claude/checked-out")
    git(repo, "worktree", "add", str(tmp_path / "other"), "claude/checked-out")
    item = only(repo, "claude/checked-out", apply=True)
    assert item.classification == "skipped-worktree"
    assert git(repo, "ls-remote", "--heads", "origin", "claude/checked-out")


def test_detached_worktree_at_tip_is_never_deleted(repo: Path, tmp_path: Path) -> None:
    sha = branch(repo, "claude/detached")
    git(repo, "worktree", "add", "--detach", str(tmp_path / "detached"), sha)
    item = only(repo, "claude/detached", apply=True)
    assert item.classification == "skipped-worktree"
    assert git(repo, "ls-remote", "--heads", "origin", "claude/detached")


def test_worker_starting_during_final_archive_checks_keeps_whole_batch(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "local"
    repo.mkdir()
    monkeypatch.setenv("LU_STATE_ROOT", str(repo))
    git(repo, "init", "-b", "main")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "base")
    heads = {name: branch(repo, name, remote=False) for name in ("codex/free", "codex/worker")}
    tasks = repo / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    read_active = sweep._active_tasks
    reads = 0

    def start_after_read(root: Path) -> set[str]:
        nonlocal reads
        active = read_active(root)
        reads += 1
        if reads == 1:
            (tasks / "worker.json").write_text(json.dumps({"worktree_branch": "codex/worker", "status": "running"}))
        return active

    monkeypatch.setattr(sweep, "_active_tasks", start_after_read)
    with pytest.raises(RuntimeError, match="codex/worker"):
        sweep._delete_archived_refs(repo, list(heads.items()))
    assert {name: git(repo, "rev-parse", f"refs/heads/{name}") for name in heads} == heads
    assert reads == 2


@pytest.mark.parametrize("status", ["spawning", "needs_finalize", None, "unexpected", {"unknown": True}])
def test_unreleased_task_is_never_deleted(repo: Path, status: object) -> None:
    branch(repo, "grok/live")
    directory = repo / "batch_state" / "tasks"
    directory.mkdir(parents=True)
    state = {"worktree_branch": "grok/live"}
    if status is not None:
        state["status"] = status
    (directory / "live.json").write_text(json.dumps(state))
    item = only(repo, "grok/live", apply=True)
    assert item.classification == "skipped-live-task"
    assert git(repo, "ls-remote", "--heads", "origin", "grok/live")


@pytest.mark.parametrize(
    "name",
    [
        "main",
        "gh-pages",
        "production",
        "ordinary/branch",
        "claude/cto-opus56-seat56b",
        "gh-readonly-queue/main/pr-1-x",
        "dependabot/x/pr-2",
        "release/pr-3",
    ],
)
def test_protected_or_non_candidate_name_is_not_deleted(repo: Path, name: str) -> None:
    if name != "main":
        branch(repo, name)
    item = only(repo, name, apply=True)
    assert item.classification == "protected"


def test_matching_merged_pr_head_deletes_both_refs(repo: Path) -> None:
    sha = branch(repo, "codex/finished", unique=True)
    item = only(repo, "codex/finished", apply=True, states={"codex/finished": [PullRequestState(4, "MERGED", sha)]})
    assert item.classification == "delete-merged"
    assert item.remote_deleted and item.local_deleted
    assert not git(repo, "ls-remote", "--heads", "origin", "codex/finished")
    assert not git(repo, "branch", "--list", "codex/finished")


@pytest.mark.parametrize("unique", [True, False])
def test_matching_closed_unmerged_pr_head_is_report_only(repo: Path, unique: bool) -> None:
    sha = branch(repo, "codex/closed", unique=unique)
    item = only(repo, "codex/closed", apply=True, states={"codex/closed": [PullRequestState(4, "CLOSED", sha)]})
    assert item.classification == "report-only"
    assert "unmerged" in item.reason
    assert git(repo, "ls-remote", "--heads", "origin", "codex/closed")
    assert git(repo, "branch", "--list", "codex/closed")


def test_closed_pr_head_mismatch_with_unique_commits_is_report_only(repo: Path) -> None:
    branch(repo, "codex/moved", unique=True)
    item = only(repo, "codex/moved", apply=True, states={"codex/moved": [PullRequestState(5, "MERGED", "0" * 40)]})
    assert item.classification == "report-only"
    assert "does not match" in item.reason
    assert git(repo, "ls-remote", "--heads", "origin", "codex/moved")


def test_ancestor_of_main_deletes_both_refs(repo: Path) -> None:
    branch(repo, "agy/old")
    item = only(repo, "agy/old", apply=True)
    assert item.classification == "delete-ancestor"
    assert item.remote_deleted and item.local_deleted
    assert not git(repo, "ls-remote", "--heads", "origin", "agy/old")


def test_no_pr_unique_commit_is_report_only_with_age(repo: Path) -> None:
    branch(repo, "kimi/unmerged", unique=True)
    item = only(repo, "kimi/unmerged", apply=True)
    assert item.classification == "report-only"
    assert item.age_days is not None
    assert git(repo, "ls-remote", "--heads", "origin", "kimi/unmerged")


@pytest.mark.parametrize("name", ["codex/has space", "codex/a:b", "codex/a..b", "codex/@{bad"])
def test_hostile_branch_name_is_never_passed_to_git(repo: Path, name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, ...]] = []
    original = sweep._git

    def capture(root: Path, *args: str, **kwargs):
        calls.append(args)
        return original(root, *args, **kwargs)

    monkeypatch.setattr(sweep, "_git", capture)
    item = sweep._classify(
        repo,
        sweep.Branch(name, remote_sha=git(repo, "rev-parse", "main")),
        worktree_branches=set(),
        detached_heads=set(),
        active_tasks=set(),
        protected_branches=sweep.PROTECTED,
        pr_lookup=lookup(),
    )
    assert item.classification == "report-only"
    assert item.reason == "invalid or unsafe branch name"
    assert not calls


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("codex/good-branch", True),
        ("pr-123", True),
        ("rescue/task-1", True),
        ("-x/review-1", False),
        ("-leading-dash", False),
        ("+refspec", False),
        ("origin/main", False),
        ("refs/heads/main", False),
        ("codex/has space", False),
        ("codex/a:b", False),
        ("codex/a..b", False),
        ("codex/@{bad", False),
        ("HEAD", False),
        ("@", False),
        ("", False),
    ],
)
def test_valid_branch_name_validator_directly(repo: Path, name: str, expected: bool) -> None:
    assert sweep._valid(name, repo) is expected


def test_unknown_pr_state_and_malformed_task_fail_closed(repo: Path) -> None:
    branch(repo, "glm/unknown")
    assert only(repo, "glm/unknown", apply=True, error="quota exhausted").classification == "report-only"
    directory = repo / "batch_state" / "tasks"
    directory.mkdir(parents=True)
    (directory / "bad.json").write_text("{")
    with pytest.raises(RuntimeError, match="cannot inspect task state"):
        sweep.sweep(repo, apply=True, pr_lookup=lookup(), protected_lookup=lambda _repo: set())


def test_branch_sweep_keeps_evidence_from_a_listed_record_moved_to_archive(tmp_path, monkeypatch):
    """Defect class: an archive move aborts the branch sweep's task inventory."""
    monkeypatch.setattr(sweep.reaper, "control_plane_root", lambda repo: repo)
    tasks = tmp_path / "batch_state" / "tasks"
    hot = tasks / "retired.json"
    archived = tasks / "archive" / hot.name
    archived.parent.mkdir(parents=True)
    state = {"task_id": "retired", "status": "done", "worktree_branch": "codex/retired"}
    hot.write_text(json.dumps(state))
    from lu_machinery.orchestration import task_record_store

    read_bytes = task_record_store.read_regular_bytes

    def archive_before_read(path):
        if path == hot and hot.exists():
            hot.rename(archived)
        return read_bytes(path)

    monkeypatch.setattr(task_record_store, "read_regular_bytes", archive_before_read)

    assert sweep._task_records(tmp_path) == [(archived, state)]


def test_local_remote_tip_difference_is_report_only(repo: Path) -> None:
    branch(repo, "cursor/diverged")
    parent = git(repo, "rev-parse", "cursor/diverged")
    tree = git(repo, "rev-parse", "main^{tree}")
    new_head = git(repo, "commit-tree", tree, "-p", parent, "-m", "later")
    git(repo, "update-ref", "refs/heads/cursor/diverged", new_head)
    item = only(repo, "cursor/diverged", apply=True)
    assert item.classification == "report-only"
    assert "tips differ" in item.reason


def test_dry_run_preserves_eligible_refs(repo: Path) -> None:
    branch(repo, "gemini/old")
    item = only(repo, "gemini/old")
    assert item.classification == "delete-ancestor"
    assert not item.remote_deleted and not item.local_deleted
    assert git(repo, "ls-remote", "--heads", "origin", "gemini/old")


def test_dynamic_protected_branch_is_never_deleted(repo: Path) -> None:
    branch(repo, "codex/locked")
    item = next(
        d
        for d in sweep.sweep(
            repo,
            apply=True,
            pr_lookup=lookup(),
            protected_lookup=lambda _repo: {"codex/locked"},
        )
        if d.branch == "codex/locked"
    )
    assert item.classification == "protected"
    assert git(repo, "ls-remote", "--heads", "origin", "codex/locked")


def test_unavailable_protection_query_is_report_only(repo: Path) -> None:
    branch(repo, "codex/unknown-protection")

    def unavailable(_repo: Path) -> set[str]:
        raise RuntimeError("query unavailable")

    item = next(
        d
        for d in sweep.sweep(
            repo,
            apply=True,
            pr_lookup=lookup(),
            protected_lookup=unavailable,
        )
        if d.branch == "codex/unknown-protection"
    )
    assert item.classification == "report-only"
    assert "protection query unavailable" in item.reason
    assert git(repo, "ls-remote", "--heads", "origin", "codex/unknown-protection")


def test_remote_head_change_prevents_push_and_local_deletion(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    branch(repo, "codex/moved-remotely")
    original = sweep._origin_head

    def moved(root: Path, name: str) -> str | None:
        return "0" * 40 if name == "codex/moved-remotely" else original(root, name)

    monkeypatch.setattr(sweep, "_origin_head", moved)
    item = only(repo, "codex/moved-remotely", apply=True)
    assert item.classification == "skipped-moved"
    assert "changed" in item.reason
    assert git(repo, "ls-remote", "--heads", "origin", "codex/moved-remotely")
    assert git(repo, "branch", "--list", "codex/moved-remotely")


def test_remote_deletion_passes_one_validated_refspec(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sha = branch(repo, "pr-123")
    calls: list[tuple[str, ...]] = []
    original = sweep._git

    def capture(root: Path, *args: str, **kwargs):
        if args[0] == "push":
            calls.append(args)
        return original(root, *args, **kwargs)

    monkeypatch.setattr(sweep, "_git", capture)
    item = only(repo, "pr-123", apply=True)
    assert item.classification == "delete-ancestor"
    assert calls == [
        (
            "push",
            "--porcelain",
            f"--force-with-lease=refs/heads/pr-123:{sha}",
            "origin",
            ":refs/heads/pr-123",
        )
    ]


def test_remote_advance_during_push_preserves_both_refs(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    old_sha = branch(repo, "codex/racing")
    tree = git(repo, "rev-parse", "main^{tree}")
    new_sha = git(repo, "commit-tree", tree, "-p", old_sha, "-m", "new remote work")
    original = sweep._git
    pushes: list[tuple[str, ...]] = []

    def advance_before_push(root: Path, *args: str, **kwargs):
        if args[0] == "push":
            pushes.append(args)
            git(repo, "push", "origin", f"{new_sha}:refs/heads/codex/racing")
        return original(root, *args, **kwargs)

    monkeypatch.setattr(sweep, "_git", advance_before_push)
    item = only(repo, "codex/racing", apply=True)
    assert item.classification == "skipped-moved"
    assert not item.remote_deleted and not item.local_deleted
    assert git(repo, "ls-remote", "--heads", "origin", "codex/racing").split()[0] == new_sha
    assert git(repo, "rev-parse", "refs/heads/codex/racing") == old_sha
    assert pushes == [
        (
            "push",
            "--porcelain",
            f"--force-with-lease=refs/heads/codex/racing:{old_sha}",
            "origin",
            ":refs/heads/codex/racing",
        )
    ]


def test_remote_disappears_after_classification_allows_local_deletion(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    branch(repo, "codex/absent")
    original = sweep._origin_head

    def disappear(root: Path, name: str) -> str | None:
        if name == "codex/absent":
            git(repo, "push", "origin", "--delete", name)
        return original(root, name)

    monkeypatch.setattr(sweep, "_origin_head", disappear)
    item = only(repo, "codex/absent", apply=True)
    assert item.classification == "delete-ancestor"
    assert not item.remote_deleted and item.local_deleted
    assert not git(repo, "branch", "--list", "codex/absent")


def test_already_absent_remote_and_local_has_honest_receipt(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    branch(repo, "pr-absent")
    git(repo, "branch", "-D", "pr-absent")
    original = sweep._origin_head

    def disappear(root: Path, name: str) -> str | None:
        if name == "pr-absent":
            git(repo, "push", "origin", "--delete", name)
        return original(root, name)

    monkeypatch.setattr(sweep, "_origin_head", disappear)
    item = only(repo, "pr-absent", apply=True)
    assert item.classification == "already-absent"
    assert not item.remote_deleted and not item.local_deleted


@pytest.mark.parametrize("failure", ["fetch", "task-recheck"])
def test_json_receipts_survive_failure_after_deletion(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    branch(repo, "codex/a")
    branch(repo, "codex/b")
    original_sweep = sweep.sweep
    monkeypatch.setattr(sweep.reaper, "resolve_repo_root", lambda: repo)
    monkeypatch.setattr(
        sweep,
        "sweep",
        lambda root, *, apply: original_sweep(
            root,
            apply=apply,
            pr_lookup=lookup(),
            protected_lookup=lambda _repo: set(),
        ),
    )
    if failure == "fetch":
        original_checked = sweep._checked

        def fail_fetch(root: Path, *args: str) -> str:
            if args[0] == "fetch":
                raise RuntimeError("final fetch failed")
            return original_checked(root, *args)

        monkeypatch.setattr(sweep, "_checked", fail_fetch)
    else:
        original_tasks = sweep._active_tasks
        calls = 0

        def fail_recheck(root: Path) -> set[str]:
            nonlocal calls
            calls += 1
            if calls == 3:
                raise RuntimeError("task file unreadable")
            return original_tasks(root)

        monkeypatch.setattr(sweep, "_active_tasks", fail_recheck)
    assert sweep.main(["--apply", "--json"]) == 1
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["ok"] is False
    assert failure.split("-")[0] in receipt["error"]
    deleted = [d for d in receipt["decisions"] if d["branch"] == "codex/a"]
    assert len(deleted) == 1
    assert deleted[0]["remote_deleted"] and deleted[0]["local_deleted"]
    assert not git(repo, "ls-remote", "--heads", "origin", "codex/a")


def test_no_bulk_root_means_no_local_deletion(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without a marker-valid bulk root, an age-out apply removes nothing and records nothing."""
    archive = repo / sweep.ARCHIVE_DIR
    archive.mkdir(parents=True)
    bundle = archive / "stale-local-20200101T000000Z.bundle"
    bundle.write_bytes(b"not read: the bulk root is checked first")
    old = bundle.stat().st_mtime - 40 * 86400
    os.utime(bundle, (old, old))
    receipts = archive / "stale-local-receipts.jsonl"
    receipts.write_text('{"event":"earlier"}\n')
    empty_root = tmp_path / "not-a-bulk-root"  # lacks literary_texts/ and textbook_chunks/
    empty_root.mkdir()
    monkeypatch.setenv("LU_BULK_ROOT", str(empty_root))
    monkeypatch.setattr(sweep.reaper, "resolve_repo_root", lambda: repo)

    assert sweep.main(["--age-out-bundles", "--apply", "--json"]) == 1

    report = json.loads(capsys.readouterr().out)
    assert [item["status"] for item in report["results"]] == ["retained"]
    assert bundle.read_bytes() == b"not read: the bulk root is checked first"
    assert receipts.read_text() == '{"event":"earlier"}\n'
    assert not empty_root.joinpath(sweep.BULK_ARCHIVE_DIR).exists()


def test_branch_sweep_and_remote_cleanup_refuse_non_ascii_slugs_and_digits():
    """Defect class: non-ASCII digits, Kelvin-sign look-alikes, or NBSP pass branch-sweep or remote-cleanup checks."""
    from datetime import UTC, datetime, timedelta

    from lu_machinery.hygiene import remote_branch_cleanup as rbc

    assert sweep._ISSUE_NUMBER_RE.findall("420 \u0664\u0662\u0660 42\u0660") == ["420"]
    assert sweep._COMMIT_ISSUE_RE.findall("#420 #\u0664\u0662\u0660 #42\u0660") == ["420"]
    assert sweep._MERGE_SUBJECT_RE.match("Merge pull request #\u0664\u0662 from o/b") is None
    assert sweep._SQUASH_SUBJECT_RE.search("feat: x (#\u0664\u0662)") is None
    assert sweep._closes_issue("Fixes learn-ukrainian/machinery#42", 42) is True
    assert sweep._closes_issue("Fixes learn-u\u212arainian/machinery#42", 42) is False
    assert sweep._closes_issue("Fixes #42\u0660", 42) is False
    assert sweep._closes_issue("\u00e9close #42", 42) is False
    assert sweep._same_origin_repository(
        {"repository": {"full_name": "learn-u\u212arainian/machinery"}}, ("learn-ukrainian", "machinery")
    ) is False

    now = datetime(2026, 11, 25, tzinfo=UTC)
    candidate = rbc.Candidate("topic", "a" * 40, now - timedelta(days=5), False)
    evidence = rbc.Evidence("main", "a" * 40, "b" * 40, frozenset(), frozenset(), frozenset())
    with pytest.raises(rbc.Unknown, match="invalid repository identity"):
        rbc.eligible(candidate, evidence, "learn-u\u212arainian/machinery", now)


@pytest.fixture
def closed_branch(repo, remote_guards, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(repo.parent))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("LU_PLACED_WORKTREE", raising=False)
    monkeypatch.setenv("LU_TASKS_DIR", str(repo / "batch_state/tasks"))
    name = "codex/expired"
    tip = branch(repo, name, unique=True)
    git(repo, "push", "origin", f"{tip}:refs/pull/42/head")
    row = dict(number=42, state="CLOSED", headRefName=name, headRefOid=tip, closedAt=archive._when(15),
               headRepository={"nameWithOwner": "owner/repo"})
    # The guards query and the per-branch query use distinct aliases.
    remote_guards["ref"] = {"branchProtectionRule": None, "target": {"oid": tip}}
    remote_guards["pullRequests"]["totalCount"] = 0
    remote_guards["rest"] = {"name": name, "protected": False, "commit": {"sha": tip}}
    read = sweep.github_client.run

    def request(args, **kwargs):
        if args[:2] == ["gh", "api"] and args[-1] == "repos/owner/repo/branches/codex%2Fexpired":
            return subprocess.CompletedProcess(args, 0, json.dumps(remote_guards["rest"]), "")
        return read(args, **kwargs)

    monkeypatch.setattr(sweep.github_client, "run", request)
    remote_guards.update(nameWithOwner="owner/repo", history={
        "nodes": [row, dict(row, number=43, closedAt=archive._when(21), headRefOid="0" * 40)],
        "totalCount": 2, "pageInfo": {"hasNextPage": False},
    })
    return name, tip, {name: [PullRequestState(42, "CLOSED", tip)]}


def test_closed_pr_uses_latest_close_and_settings_and_restores_exact_remote_offline(
    repo, closed_branch, monkeypatch,
):
    name, tip, states = closed_branch
    config = repo.parent / "settings"
    config.mkdir(mode=0o700)
    monkeypatch.setenv("LU_CONFIG_DIR", str(config))
    settings = config / "branch_sweep.yaml"
    settings.write_text("salvage_after_days: 16\n")
    assert archive.by_name(archive.run(repo, states=states))[name].classification == "report-only"
    settings.unlink()
    assert archive.by_name(archive.run(repo, states=states))[name].classification == "archive-closed-pr"
    assert not archive.receipt_rows(repo) and archive.remote_sha(repo, name) == tip
    result = archive.by_name(archive.run(repo, states=states, apply=True))[name]
    assert result.remote_deleted and not result.local_deleted and archive.ref_sha(repo, name) == tip
    assert not git(repo, "ls-remote", "--heads", "origin", name)
    row, = archive.receipt_rows(repo)
    assert (row["branch"], row["pr_number"], row["sha"]) == (name, 42, tip)
    empty = repo.parent / "offline"
    git(repo, "init", "--bare", str(empty))
    git(empty, *shlex.split(str(row["restore"]))[1:])
    assert archive.ref_sha(empty, name) == tip


@pytest.mark.parametrize("change", [
    "reopened", "fork", "undated", "recent", "unreadable", "local", "held", "lost-ref", "base", "different-tip",
])
def test_closed_pr_late_veto_prevents_deletion(repo, remote_guards, closed_branch, monkeypatch, change):
    name, tip, states = closed_branch
    original = sweep._write_archive_receipts

    def intervene(*args, **kwargs):
        original(*args, **kwargs)
        row = remote_guards["history"]["nodes"][0]
        if change == "reopened":
            row["state"] = "OPEN"
        elif change == "fork":
            row["headRepository"]["nameWithOwner"] = "fork/repo"
        elif change == "undated":
            remote_guards["history"]["nodes"][1]["closedAt"] = None
        elif change == "recent":
            row["closedAt"] = archive._when(13)
        elif change == "unreadable":
            del remote_guards["history"]["nodes"]
        elif change == "local":
            archive.move_head(repo, name)
        elif change == "held":
            tasks = repo / "batch_state/tasks/archive"
            tasks.mkdir(exist_ok=True)
            task = dict(task_id="other", status="failed", worktree_retention_hold=True, worktree_branch=name)
            (tasks / "other.json").write_text(json.dumps(task))
        elif change == "lost-ref":
            git(repo, "push", "origin", ":refs/pull/42/head")
        elif change == "base":
            remote_guards["pullRequests"]["totalCount"] = 1
            remote_guards["pullRequests"]["nodes"].append(dict(number=44, headRefName="other", baseRefName=name))
        else:
            row["headRefOid"] = "1" * 40

    monkeypatch.setattr(sweep, "_write_archive_receipts", intervene)
    result = archive.by_name(archive.run(repo, states=states, apply=True))[name]
    assert archive.receipt_rows(repo)[0]["pr_number"] == 42
    assert not result.remote_deleted and archive.remote_sha(repo, name) == tip


@pytest.mark.parametrize("race", [True, False], ids=["concurrent-push", "failed-bundle"])
def test_closed_pr_lease_and_bundle_verification_prevent_loss(repo, closed_branch, monkeypatch, race):
    name, tip, states = closed_branch
    original = sweep._git
    hits = []

    def intervene(root, *args, **kwargs):
        if race and args[0] == "push":
            assert archive.receipt_rows(repo)[0]["sha"] == tip
            hits.append(archive.move_head(repo, name))
            archive.publish(repo, name)
        elif not race and args[:2] == ("bundle", "verify"):
            Path(args[2]).write_bytes(b"damaged")
            hits.append(tip)
        return original(root, *args, **kwargs)

    monkeypatch.setattr(sweep, "_git", intervene)
    result = archive.by_name(archive.run(repo, states=states, apply=True))[name]
    assert hits == [archive.remote_sha(repo, name)] and not result.remote_deleted
    assert bool(archive.receipt_rows(repo)) == race


@pytest.mark.parametrize("change", [
    "rest-unknown", "ruleset", "incomplete-open", "different-task-store", "hosted", "unknown-hold",
    "receipt-lost", "other-worktree", "changed-origin", "malformed-claim",
])
def test_closed_pr_requires_visible_guards_and_recovery_at_push(repo, remote_guards, closed_branch, monkeypatch, change):
    """Late loss of protection, recovery or control-plane visibility must leave the tip intact."""
    name, tip, states = closed_branch
    original = sweep._write_archive_receipts
    archived = []

    def intervene(*args, **kwargs):
        original(*args, **kwargs)
        archived.append(kwargs["bundle_path"])
        if change == "rest-unknown":
            del remote_guards["rest"]["protected"]
        elif change == "ruleset":
            remote_guards["rest"]["protected"] = True
        elif change == "incomplete-open":
            remote_guards["pullRequests"]["totalCount"] = 1
        elif change == "different-task-store":
            monkeypatch.setenv("LU_TASKS_DIR", str(repo.parent / "other-store"))
        elif change == "hosted":
            monkeypatch.setenv("GITHUB_ACTIONS", "true")
        elif change in {"unknown-hold", "malformed-claim"}:
            task = dict(task_id="other", status="failed", worktree_retention_hold=None,
                        publish_branch=f"refs/heads/{name}" if change == "unknown-hold" else [name])
            (repo / "batch_state/tasks/other.json").write_text(json.dumps(task))
        elif change == "receipt-lost":
            (repo / sweep.RECEIPT_PATH).unlink()
        elif change == "other-worktree":
            git(repo, "branch", "busy", tip)
            git(repo, "worktree", "add", str(repo.parent / "busy"), "busy")
        else:
            other = repo.parent / "other.git"
            git(repo, "clone", "--bare", str(repo), str(other))
            git(repo, "remote", "set-url", "--push", "origin", str(other))

    monkeypatch.setattr(sweep, "_write_archive_receipts", intervene)
    result = archive.by_name(archive.run(repo, states=states, apply=True))[name]
    assert archived and archived[0].is_file()
    assert not result.remote_deleted and archive.remote_sha(repo, name) == tip
    if change == "changed-origin":
        assert git(repo.parent / "other.git", "rev-parse", name) == tip


@pytest.mark.parametrize("merged", [True, False])
def test_rescue_kept_even_when_merged_or_ancestor(repo, merged):
    name = "rescue/never-remove"
    tip = branch(repo, name)
    states = {name: [PullRequestState(1, "MERGED", tip)]} if merged else {}
    only(repo, name, apply=True, states=states)
    assert archive.ref_sha(repo, name) == archive.remote_sha(repo, name) == tip


@pytest.mark.parametrize("late", [False, True])
def test_salvage_age_cannot_bypass_closed_pr_guards(repo, remote_guards, monkeypatch, late):
    name = "salvage/reused"
    tip = archive.commit_unique(repo, name, days=30)
    archive.publish(repo, name)
    closed = [PullRequestState(1, "CLOSED", tip)]
    states = {name: [] if late else closed}
    original = sweep._write_archive_receipts

    def intervene(*args, **kwargs):
        original(*args, **kwargs)
        states[name] = closed

    monkeypatch.setattr(sweep, "_write_archive_receipts", intervene)
    result = archive.by_name(archive.run(repo, states=states, apply=True))[name]
    assert not result.remote_deleted and archive.remote_sha(repo, name) == tip
    assert bool(archive.receipt_rows(repo)) == late


def test_archive_screen_reads_each_task_once_and_refreshes_next_run(tmp_path: Path, monkeypatch) -> None:
    repo = tmp_path / "local"
    repo.mkdir()
    monkeypatch.setenv("LU_STATE_ROOT", str(repo))
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "commit", "--allow-empty", "-m", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    name = "codex/worker"
    branch(repo, name, remote=False)
    tasks = repo / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    record = tasks / "worker.json"
    record.write_text(json.dumps({"worktree_branch": name, "status": "running"}))
    reads = []
    read = sweep.read_task_record_bytes

    def observe(path, **kwargs):
        reads.append(path)
        return read(path, **kwargs)

    monkeypatch.setattr(sweep, "read_task_record_bytes", observe)

    def classify():
        decisions = sweep.sweep(repo, archive_only=True, pr_lookup=lookup(), protected_lookup=lambda _: set())
        return next(item.classification for item in decisions if item.branch == name)

    assert classify() == "skipped-live-task"
    assert reads == [record]
    record.write_text(json.dumps({"worktree_branch": name, "status": "done"}))
    assert classify() == "delete-ancestor"
    assert reads == [record, record]
    record.write_text("{")
    with pytest.raises(sweep.SweepError, match="cannot inspect task state"):
        classify()


def test_archive_scan_compares_shared_tips_once_and_rechecks_before_bundling(tmp_path, monkeypatch):
    repo = tmp_path / "local"
    repo.mkdir()
    monkeypatch.setenv("LU_STATE_ROOT", str(repo))
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "commit", "--allow-empty", "-m", "base")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "branch", "codex/ancestor")
    tip = branch(repo, "codex/one", unique=True, remote=False)
    git(repo, "branch", "codex/two", tip)
    probes = []
    original = sweep._git

    def observe(root, *args, **kwargs):
        if args[0] == "merge-base":
            probes.append(args)
        return original(root, *args, **kwargs)

    monkeypatch.setattr(sweep, "_git", observe)
    options = dict(archive_only=True, archive_after_days=0, protected_lookup=lambda _: set(), pr_lookup=lookup())
    rows = sweep.sweep(repo, **options)
    assert {row.branch: row.classification for row in rows if row.branch.startswith("codex/")} == {
        "codex/ancestor": "delete-ancestor", "codex/one": "archive-expired", "codex/two": "archive-expired",
    }
    assert not probes

    apply_archive = sweep._apply_archive

    def move_main(root, *args, **kwargs):
        git(root, "update-ref", "refs/remotes/origin/main", tip)
        return apply_archive(root, *args, **kwargs)

    monkeypatch.setattr(sweep, "_apply_archive", move_main)
    sweep.sweep(repo, apply=True, **options)
    assert all(git(repo, "rev-parse", name) == tip for name in ("codex/one", "codex/two"))


def test_settlement_and_branch_guards_share_decoding_but_even_unrelated_task_edits_veto_archive(tmp_path, monkeypatch):
    monkeypatch.setenv("LU_STATE_ROOT", str(tmp_path))
    tasks = tmp_path / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    record = tasks / "work.json"
    name = "codex/work"
    data = dict(status="done", task_id="work", agent="codex", finished_at="2020-01-01T00:00:00Z", note="one")
    record.write_text(json.dumps(data))
    branch_row = sweep.Branch(name=name, local_sha="a" * 40)
    parsed = []
    original = sweep.parse_task_record

    def observe(path, raw):
        parsed.append(path)
        return original(path, raw)

    def snapshot():
        return sweep._archive_local_snapshot(tmp_path, branches=[branch_row], worktrees=[])

    monkeypatch.setattr(sweep, "parse_task_record", observe)
    with sweep.shared_task_reads():
        assert sweep.settlement_record(record, record.read_bytes()) == data
        before = snapshot()
        assert name not in sweep._active_tasks(tmp_path)
        assert parsed == [record]
        record.write_text(json.dumps(data | {"note": "two"}))
        assert snapshot() != before
        record.write_text(json.dumps(data | {"status": "running"}))
        assert name in sweep._active_tasks(tmp_path)
        record.write_text("{")
        with pytest.raises(RuntimeError, match="cannot inspect task state"):
            snapshot()


def test_closed_pr_bundle_must_restore_even_if_header_is_intact(repo, closed_branch, monkeypatch):
    """Bundle verification and list-heads can both accept a truncated pack."""
    name, tip, states = closed_branch
    original = sweep._verify_bundle_heads
    checked = []

    def damaged(root, bundle, expected):
        bundle.write_bytes(bundle.read_bytes()[:-20])
        original(root, bundle, expected)
        checked.append(True)

    monkeypatch.setattr(sweep, "_verify_bundle_heads", damaged)
    result = archive.by_name(archive.run(repo, states=states, apply=True))[name]
    assert checked and not result.remote_deleted and archive.remote_sha(repo, name) == tip
    assert not archive.receipt_rows(repo)


def test_old_merge_cannot_override_a_closed_pr_at_a_different_tip(repo):
    name = "codex/reused"
    tip = branch(repo, name, unique=True)
    states = {name: [PullRequestState(4, "MERGED", tip), PullRequestState(5, "CLOSED", "0" * 40)]}
    result = only(repo, name, states=states, apply=True)
    assert not result.remote_deleted and not result.local_deleted
    assert archive.ref_sha(repo, name) == archive.remote_sha(repo, name) == tip
