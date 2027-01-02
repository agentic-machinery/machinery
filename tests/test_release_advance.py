"""Replay and acceptance tests for lu_machinery.release_advance (#2915)."""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import hashlib
import json
import os
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from lu_machinery import release_advance, release_cut
from lu_machinery.orchestration.integration_sweep import MARKER_PREFIX
from lu_machinery.review.review_lineage import ReviewRun

PRODUCT_REPO = "learn-ukrainian/learn-ukrainian.github.io"
MACHINERY_REPO = "agentic-machinery/machinery"
FLEET_LOGIN = "fleet-bot"

# Real recorded release metadata for 0.1.133 and 0.1.134.
REL_133_COMMIT = "11820e1f6f9441614bf35d1b2eb8988b17d4f895"
REL_133_WHEEL = "e3d77608005754b3959e98e38d07d8213d9f7030aa56c266da283245c15afe63"
REL_133_SDIST = "d99c57d968bba54591fc9eefb78d095143fcaf18aefb9df3b23e5ea68e454f9a"
REL_133_SUMS = "2b1a7445ded0f6f608adb27115e89277f1e4925e9197cd0c22f0687a7f76ffdb"
REL_133_ADOPT_HEAD = "fc7ed23cfee3dfd5c2fcab52bb5ae4fd0d3ac8ae"
REL_133_ADOPT_MERGE = "4f2d1b9c8e7a6d5c4b3a2f1e0d9c8b7a6f5e4d3c"
REL_133_POST_HEAD = "2f85af05d8e35c48988ea1f8ae88199a03ca2bf4"

REL_134_COMMIT = "fbe95454778ecb461434514c74c1ea9eee45852e"
REL_134_WHEEL = "016354aa1c34bcbde69da90279f9252e10b81900d2799d1946c4032f121d2ea9"
REL_134_SDIST = "1d82b2b9353153b50112b3cd551455cafc587580ae4c2453e96c2e8d68f7f1d8"
REL_134_SUMS = "6e4d9a28f716ef2430fc471534e3aaca1fab706ff4895fc556d71247a31a0bfb"
REL_134_ADOPT_HEAD = "2a66254324c426802467591bb288c7da17a661ed"
REL_134_ADOPT_MERGE = "9e8d7c6b5a4f3e2d1c0b9a8f7e6d5c4b3a2f1e0d"
REL_134_POST_HEAD = "759fb78fa66d649117c89b28adbb298e1a292c02"

# What each recorded tag peels to on GitHub.
RECORDED_TAG_COMMITS = {"v0.1.133": REL_133_COMMIT, "v0.1.134": REL_134_COMMIT}
RECORDED_WHEELS = {"0.1.133": REL_133_WHEEL, "0.1.134": REL_134_WHEEL}
RECORDED_ADOPT_MERGES = {"0.1.133": REL_133_ADOPT_MERGE, "0.1.134": REL_134_ADOPT_MERGE}


def _wheel_url(version: str) -> str:
    return f"https://github.com/{MACHINERY_REPO}/releases/download/v{version}/lu_machinery-{version}-py3-none-any.whl"


def _lock_text(version: str, *, url: str | None = None, wheel: str | None = None) -> str:
    pinned = url or _wheel_url(version)
    return (
        'version = 1\n\n[[package]]\nname = "fastapi"\nversion = "0.1.0"\n\n'
        f'[[package]]\nname = "lu-machinery"\nversion = "{version}"\nsource = {{ url = "{pinned}" }}\n'
        f'wheels = [\n    {{ url = "{pinned}", hash = "sha256:{wheel or RECORDED_WHEELS[version]}" }},\n]\n'
    )


def _make_release(
    version: str,
    *,
    commit: str,
    wheel: str,
    sdist: str,
    sums: str,
    prerelease: bool = False,
    draft: bool = False,
    notes_wheel_override: str | None = None,
) -> release_advance.ReleaseInfo:
    body = (
        f"## Build\n\n- Commit: `{commit}`\n\n## Identity\n\n```text\n"
        f"{notes_wheel_override or wheel}  lu_machinery-{version}-py3-none-any.whl\n"
        f"{sdist}  lu_machinery-{version}.tar.gz\n```\n"
    )
    return release_advance.ReleaseInfo(
        version=version,
        tag=f"v{version}",
        prerelease=prerelease,
        draft=draft,
        body=body,
        assets=(
            release_advance.ReleaseAsset(f"lu_machinery-{version}-py3-none-any.whl", f"sha256:{wheel}"),
            release_advance.ReleaseAsset(f"lu_machinery-{version}.tar.gz", f"sha256:{sdist}"),
            release_advance.ReleaseAsset("SHA256SUMS", f"sha256:{sums}"),
        ),
    )


def _approved_comment(
    *,
    sha: str,
    task: str,
    model: str = "gpt-6.3-astra",
    family: str = "openai",
    verdict: str = "APPROVED",
    started: str = "2026-12-17T11:13:06.516939+00:00",
) -> dict[str, Any]:
    effort = "medium" if model == "gpt-6.3-astra" else "high"
    body = (
        "### Cross-family review\n"
        "Sources MCP calls: 0\n"
        f"head: {sha}\n"
        f"Reviewer family: {family}\n"
        f"VERDICT: {verdict}\n"
        f"Reviewer model: {model}\n"
        f"Reviewer effort: {effort}\n"
        "Authored by: claude-opus-5-5\n"
        f"Task id: {task}\n\n"
        f"{MARKER_PREFIX} v1 sha={sha} task={task} started={started} verdict={verdict} "
        f"model={model} family={family} sources_calls=0 effort={effort} -->"
    )
    return {
        "id": 1001,
        "user": {"login": FLEET_LOGIN},
        "author_association": "MEMBER",
        "created_at": "2026-12-17T12:02:39Z",
        "updated_at": "2026-12-17T12:02:39Z",
        "body": body,
    }


def _review_reply(*, head: str, verdict: str = "APPROVE") -> str:
    if verdict == "APPROVE":
        payload = {
            "schema_version": "code-review-findings.v1",
            "overall": {
                "correctness": "correct",
                "explanation": f"APPROVE at {head}. All release checks verified.",
                "confidence": 0.99,
                "review_complete": True,
            },
            "findings": [],
        }
    else:
        payload = {
            "schema_version": "code-review-findings.v1",
            "overall": {
                "correctness": "incorrect",
                "explanation": f"REQUEST_CHANGES at {head}. Found blocking release defect.",
                "confidence": 0.95,
                "review_complete": True,
            },
            "findings": [
                {
                    "id": "F1",
                    "title": "Pin mismatch",
                    "body": "Wheel digest does not match the release asset.",
                    "priority": "P1",
                    "confidence": 0.95,
                    "category": "correctness",
                    "location": {"path": "uv.lock", "start_line": 1, "end_line": 1, "claim_type": "present"},
                    "verbatim": "lu-machinery==0.1.134",
                    "why_wrong": "Lock digest disagrees with published SHA256SUMS.",
                    "smallest_fix": "Regenerate uv.lock from the published wheel.",
                    "sources": ["none"],
                    "origin": {"kind": "new"},
                    "trigger": {
                        "actor": "An operator",
                        "entry_point": "release_cut advance",
                        "producer": "A mismatched adoption lockfile",
                        "consequence": "Install refuses the wheel hash.",
                    },
                }
            ],
        }
    return json.dumps(payload)


def _write_review_task(
    task_root: Path,
    *,
    task_id: str,
    repository: str,
    pr_number: int,
    branch: str,
    head: str,
    status: str = "done",
    agent: str = "codex",
    model: str = "gpt-6.3-astra",
    verdict: str = "APPROVE",
    nonce: str = "nonce-abc123",
    pinned_head: str | None = None,
    worktree_base_sha: str | None = None,
    include_digest: bool = True,
    reply_override: str | None = None,
    extra: dict[str, Any] | None = None,
) -> ReviewRun:
    task_root.mkdir(parents=True, exist_ok=True)
    reply = reply_override if reply_override is not None else (_review_reply(head=head, verdict=verdict) if status == "done" else "")
    reply_file = task_root / f"{task_id}.result"
    if reply:
        reply_file.write_text(reply, encoding="utf-8")
    record: dict[str, Any] = {
        "schema_version": 2,
        "task_id": task_id,
        "run_nonce": nonce,
        "status": status,
        "mode": "read-only",
        "agent": agent,
        "model": model,
        "effort": "medium" if model == "gpt-6.3-astra" else "high",
        "repository": repository,
        "pr": pr_number,
        "review_branch": branch,
        "pinned_head": pinned_head if pinned_head is not None else head,
        "worktree_base_sha": worktree_base_sha if worktree_base_sha is not None else head,
        "review_mode": "cross_family",
        "review_profile": "infra",
        "review_author_model": "claude-opus-5-5",
        "require_review_verdict": True,
        "started_at": "2026-12-17T11:13:06.516939+00:00",
    }
    if include_digest and status == "done" and reply:
        record["result_sha256"] = hashlib.sha256(reply.encode("utf-8")).hexdigest()
        record["result_file"] = str(reply_file)
    if extra:
        record.update(extra)
    (task_root / f"{task_id}.json").write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    return ReviewRun(task_id=task_id, record=record, reply=reply or None)


def _green_rollup(head: str) -> dict[str, Any]:
    return {
        "headRefOid": head,
        "statusCheckRollup": [
            {
                "__typename": "CheckRun",
                "name": "CI Gate",
                "workflowName": "CI Gate",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "completedAt": "2026-12-17T12:05:00Z",
            }
        ],
    }


def _pending_rollup(head: str) -> dict[str, Any]:
    return {
        "headRefOid": head,
        "statusCheckRollup": [
            {
                "__typename": "CheckRun",
                "name": "CI Gate",
                "workflowName": "CI Gate",
                "status": "IN_PROGRESS",
                "conclusion": "",
            }
        ],
    }


def _failing_rollup(head: str) -> dict[str, Any]:
    return {
        "headRefOid": head,
        "statusCheckRollup": [
            {
                "__typename": "CheckRun",
                "name": "CI Gate",
                "workflowName": "CI Gate",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "completedAt": "2026-12-17T12:05:00Z",
            }
        ],
    }


def _git(repo: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *args],
        env=env, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _live_ports(root: Path, *, machinery_remote: str | None = None) -> release_advance.LiveAdvancePorts:
    root.mkdir(parents=True, exist_ok=True)
    return release_advance.LiveAdvancePorts(
        machinery_repo=MACHINERY_REPO, product_repo=PRODUCT_REPO, machinery_checkout=root, primary=root,
        runtime_python=root / "python", task_root=root, alert=False, machinery_remote=machinery_remote,
    )


class ReplayPorts:
    """In-memory replay harness backed by real on-disk review records and real gate functions."""

    def __init__(self, *, task_root: Path, release: release_advance.ReleaseInfo | None, installed: str = "0.1.132") -> None:
        self.machinery_repo = MACHINERY_REPO
        self.product_repo = PRODUCT_REPO
        self.task_root = task_root
        self.release = release
        self.installed = installed
        self.cut_busy = False
        self.prs: dict[tuple[str, str], list[release_advance.PullRequestInfo]] = {}
        self.qstatus: dict[tuple[str, int], release_advance.QueueStatus] = {}
        self.tiers: dict[tuple[str, int], str] = {}
        self.comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self.runs: dict[tuple[str, int, str], list[ReviewRun]] = {}
        self.rollups: dict[tuple[str, int], dict[str, Any]] = {}
        self.on_start_post_release: Callable[[str, str, int], None] | None = None
        self.on_dispatch_review: Callable[[str, int, str], None] | None = None
        self.fail_notify = False
        self.events: list[tuple[str, Any]] = []
        self.messages: list[tuple[str, str]] = []
        self.machinery_remote: Path | None = None  # a real repository replaces the recorded tag commit
        self.product_checkout: Path | None = None  # a real repository replaces the recorded lock
        self.product_locks_by_ref: dict[str, str] = {}

    def release_tag_commit(self, tag: str) -> str:
        if self.machinery_remote is None:
            return RECORDED_TAG_COMMITS[tag]
        return _live_ports(self.task_root, machinery_remote=str(self.machinery_remote)).release_tag_commit(tag)

    def product_uv_lock(self, ref: str = "main") -> str:
        if ref in self.product_locks_by_ref:
            return self.product_locks_by_ref[ref]
        if self.product_checkout is None:
            assert self.release is not None
            return _lock_text(self.release.version)
        return _git(self.product_checkout, "show", f"{ref}:uv.lock")

    def release_cut_busy(self) -> bool:
        return self.cut_busy

    def installed_version(self) -> str | None:
        return self.installed

    def latest_release(self, machinery_repo: str) -> release_advance.ReleaseInfo | None:
        assert machinery_repo == self.machinery_repo
        return self.release

    def list_prs(self, repository: str, branch: str) -> list[release_advance.PullRequestInfo]:
        return list(self.prs.get((repository, branch), []))

    def queue_status(self, repository: str, pr_number: int, branch: str) -> release_advance.QueueStatus:
        return self.qstatus[(repository, pr_number)]

    def review_tier(self, repository: str, pr_number: int) -> str:
        return self.tiers.get((repository, pr_number), "high")

    def pr_comments(self, repository: str, pr_number: int) -> tuple[str, list[dict[str, Any]]]:
        return FLEET_LOGIN, list(self.comments.get((repository, pr_number), []))

    def list_review_runs(self, repository: str, pr_number: int, branch: str) -> list[ReviewRun]:
        return list(self.runs.get((repository, pr_number, branch), []))

    def dispatch_review(self, fleet_repo: str, pr_number: int, kind: str, head_sha: str) -> bool:
        self.events.append(("dispatch_review", (fleet_repo, pr_number, kind)))
        if self.on_dispatch_review is not None:
            self.on_dispatch_review(fleet_repo, pr_number, kind)
        return True

    def record_verdict(
        self,
        task_id: str,
        run_nonce: str | None,
        pr_number: int,
        repository: str,
        head_sha: str,
        branch: str,
        result_sha256: str | None,
    ) -> dict[str, Any]:
        self.events.append(("record_verdict", (task_id, pr_number, repository, head_sha)))
        matching = [r for r in self.runs.get((repository, pr_number, branch), []) if r.task_id == task_id]
        assert len(matching) == 1
        run = matching[0]
        reply = run.reply or ""
        verdict = "CHANGES_REQUESTED" if "REQUEST_CHANGES" in reply else "APPROVED"
        self.comments.setdefault((repository, pr_number), []).append(
            _approved_comment(sha=head_sha, task=task_id, verdict=verdict)
        )
        return {
            "task": task_id,
            "pr": pr_number,
            "head": head_sha,
            "review_mode": "cross_family",
            "comment": "posted",
            "status": "posted",
            "publication_marker": "stored",
            "verdict": verdict,
        }

    def pr_checks_rollup(self, repository: str, pr_number: int) -> tuple[dict[str, Any], Callable[[str], object]]:
        return self.rollups[(repository, pr_number)], lambda _endpoint: None

    def queue_pr(self, repository: str, pr_number: int, head_sha: str, *, expect_queue: bool) -> None:
        self.events.append(("queue_pr", (repository, pr_number, head_sha, expect_queue)))
        old = self.qstatus[(repository, pr_number)]
        self.qstatus[(repository, pr_number)] = release_advance.QueueStatus(
            state=old.state,
            merged=old.merged,
            head_sha=old.head_sha,
            in_merge_queue=True,
            merge_queue_enabled=old.merge_queue_enabled,
            merge_state_status=old.merge_state_status,
        )

    def start_post_release(self, x_agent: str, *, product_commit: str, adopt_pr: int) -> None:
        self.events.append(("start_post_release", (x_agent, product_commit, adopt_pr)))
        if self.on_start_post_release is not None:
            self.on_start_post_release(x_agent, product_commit, adopt_pr)

    def notify(self, body: str, idempotency_key: str) -> bool:
        if self.fail_notify:
            raise release_advance.AdvanceProbeError("transient Fleet Comms error")
        self.events.append(("notify", idempotency_key))
        self.messages.append((idempotency_key, body))
        return True


_DEFAULT_MERGE_SHA = object()


def _adopt_pr(
    version: str,
    number: int,
    head: str,
    *,
    state: str = "OPEN",
    is_draft: bool = False,
    labels: tuple[str, ...] = (),
    commit_bodies: tuple[str, ...] = ("X-Agent: claude/claude-opus-5-5\nX-Verified: cut",),
    merge_commit_sha: str | None | object = _DEFAULT_MERGE_SHA,
) -> release_advance.PullRequestInfo:
    resolved_merge: str | None
    if merge_commit_sha is _DEFAULT_MERGE_SHA:
        resolved_merge = RECORDED_ADOPT_MERGES.get(version) if state == "MERGED" else None
    else:
        resolved_merge = merge_commit_sha if isinstance(merge_commit_sha, str) else None
    return release_advance.PullRequestInfo(
        number=number,
        title=f"chore(deps): adopt lu-machinery {version}",
        state=state,
        draft=is_draft,
        head_ref_name=f"release/lu-machinery-{version}",
        head_sha=head,
        base_ref_name="main",
        cross_repository=False,
        labels=labels,
        commit_bodies=commit_bodies,
        merge_commit_sha=resolved_merge,
    )


def _post_pr(
    version: str,
    number: int,
    head: str,
    *,
    state: str = "OPEN",
    is_draft: bool = False,
) -> release_advance.PullRequestInfo:
    upcoming = release_cut.next_version(version)
    return release_advance.PullRequestInfo(
        number=number,
        title=release_cut.BUMP_TITLE.format(released=version, next=upcoming),
        state=state,
        draft=is_draft,
        head_ref_name=f"release/start-{upcoming}",
        head_sha=head,
        base_ref_name="main",
        cross_repository=False,
    )


def _qstatus(
    head: str,
    *,
    state: str = "OPEN",
    merged: bool = False,
    in_queue: bool = False,
    queue_enabled: bool | None = True,
    merge_state: str = "CLEAN",
) -> release_advance.QueueStatus:
    return release_advance.QueueStatus(
        state=state,
        merged=merged,
        head_sha=head,
        in_merge_queue=in_queue,
        merge_queue_enabled=queue_enabled,
        merge_state_status=merge_state,
    )


def test_replay_release_0_1_133_matches_manual_order_with_one_ready_message(tmp_path: Path) -> None:
    """Defect class: out-of-order steps, duplicate mutations, or missing digests during a full 0.1.133 replay."""
    state_dir = tmp_path / "state"
    task_root = tmp_path / "tasks"
    env = {release_advance.CONFIG_ENV: str(tmp_path / "missing-config.json")}
    rel = _make_release(
        "0.1.133", commit=REL_133_COMMIT, wheel=REL_133_WHEEL, sdist=REL_133_SDIST, sums=REL_133_SUMS,
    )
    ports = ReplayPorts(task_root=task_root, release=rel, installed="0.1.132")
    adopt_branch = "release/lu-machinery-0.1.133"
    post_branch = "release/start-0.1.134"
    ports.prs[(PRODUCT_REPO, adopt_branch)] = [_adopt_pr("0.1.133", 14037, REL_133_ADOPT_HEAD)]
    ports.qstatus[(PRODUCT_REPO, 14037)] = _qstatus(REL_133_ADOPT_HEAD)
    ports.rollups[(PRODUCT_REPO, 14037)] = _pending_rollup(REL_133_ADOPT_HEAD)

    # 1. Adopt review still running -> waiting, no post-release started, no message.
    running_adopt = _write_review_task(
        task_root, task_id="relrev-public-pr14037-fc7ed23c", repository=PRODUCT_REPO,
        pr_number=14037, branch=adopt_branch, head=REL_133_ADOPT_HEAD, status="running",
    )
    ports.runs[(PRODUCT_REPO, 14037, adopt_branch)] = [running_adopt]
    r1 = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r1.status, r1.step) == ("waiting", "adopt_review")
    assert ports.events == []

    # 2. Adopt review settles -> records verdict via record_cf_verdict.
    done_adopt = _write_review_task(
        task_root, task_id="relrev-public-pr14037-fc7ed23c", repository=PRODUCT_REPO,
        pr_number=14037, branch=adopt_branch, head=REL_133_ADOPT_HEAD, status="done",
    )
    ports.runs[(PRODUCT_REPO, 14037, adopt_branch)] = [done_adopt]
    r2 = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r2.status, r2.step) == ("advanced", "adopt_record_review")

    # 3. CI still pending on adopt PR -> waits, does not queue.
    r3 = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r3.status, r3.step) == ("waiting", "adopt_ci")

    # 4. CI turns green on adopt PR -> queues adopt PR with --match-head and --expect-queue=true.
    ports.rollups[(PRODUCT_REPO, 14037)] = _green_rollup(REL_133_ADOPT_HEAD)
    r4 = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r4.status, r4.step) == ("advanced", "adopt_queue")

    # 5. Adopt PR is in merge queue -> waits, does not re-queue or start post-release.
    r5 = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r5.status, r5.step) == ("waiting", "adopt_merge_queue")
    assert all(kind != "start_post_release" for kind, _ in ports.events)

    # 6. Adopt PR merges -> starts post-release PR using adopt commit's X-Agent.
    ports.prs[(PRODUCT_REPO, adopt_branch)] = [_adopt_pr("0.1.133", 14037, REL_133_ADOPT_HEAD, state="MERGED")]

    def _create_post(_x_agent: str, _product_commit: str, _adopt_pr_num: int) -> None:
        ports.prs[(MACHINERY_REPO, post_branch)] = [_post_pr("0.1.133", 2899, REL_133_POST_HEAD)]
        ports.qstatus[(MACHINERY_REPO, 2899)] = _qstatus(REL_133_POST_HEAD)
        ports.rollups[(MACHINERY_REPO, 2899)] = _green_rollup(REL_133_POST_HEAD)
        running_post = _write_review_task(
            task_root, task_id="review-cc28-2899-rebind", repository=MACHINERY_REPO,
            pr_number=2899, branch=post_branch, head=REL_133_POST_HEAD, status="running",
        )
        ports.runs[(MACHINERY_REPO, 2899, post_branch)] = [running_post]

    ports.on_start_post_release = _create_post
    r6 = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r6.status, r6.step) == ("advanced", "post_release_start")

    # 7. Post-release review still running -> waits, never starts a second post-release PR.
    r7 = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r7.status, r7.step) == ("waiting", "post_release_review")

    # 8. Post-release review settles -> records verdict.
    done_post = _write_review_task(
        task_root, task_id="review-cc28-2899-rebind", repository=MACHINERY_REPO,
        pr_number=2899, branch=post_branch, head=REL_133_POST_HEAD, status="done",
    )
    ports.runs[(MACHINERY_REPO, 2899, post_branch)] = [done_post]
    r8 = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r8.status, r8.step) == ("advanced", "post_release_record_review")

    # 9. Post-release approved + green CI -> queues post-release PR.
    r9 = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r9.status, r9.step) == ("advanced", "post_release_queue")

    # 10. Post-release merges -> sends ONE ready-to-install message with version and digests.
    ports.prs[(MACHINERY_REPO, post_branch)] = [_post_pr("0.1.133", 2899, REL_133_POST_HEAD, state="MERGED")]
    r10 = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r10.status, r10.step, r10.notified) == ("ready", "ready_to_install", True)
    assert len(ports.messages) == 1
    _key, body = ports.messages[0]
    assert "ready to install lu-machinery 0.1.133" in body
    assert REL_133_COMMIT in body
    assert REL_133_WHEEL in body
    assert REL_133_SDIST in body
    assert REL_133_SUMS in body

    # 11. Exact order of side effects matches manual release sequence.
    assert ports.events == [
        ("record_verdict", ("relrev-public-pr14037-fc7ed23c", 14037, PRODUCT_REPO, REL_133_ADOPT_HEAD)),
        ("queue_pr", (PRODUCT_REPO, 14037, REL_133_ADOPT_HEAD, True)),
        ("start_post_release", ("claude/claude-opus-5-5", REL_133_ADOPT_MERGE, 14037)),
        ("record_verdict", ("review-cc28-2899-rebind", 2899, MACHINERY_REPO, REL_133_POST_HEAD)),
        ("queue_pr", (MACHINERY_REPO, 2899, REL_133_POST_HEAD, True)),
        ("notify", ports.messages[0][0]),
    ]

    # 12. Repeated runs after ready do nothing and send no second message.
    r11 = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r11.status, r11.step, r11.notified) == ("idle", "already_ready", False)
    assert len(ports.messages) == 1


def test_replay_release_0_1_134_with_preopened_post_release_waits_for_adopt_merge(tmp_path: Path) -> None:
    """Defect class: touching post-release PR before adopt merges or opening a duplicate PR in 0.1.134 replay."""
    state_dir = tmp_path / "state"
    task_root = tmp_path / "tasks"
    env = {release_advance.CONFIG_ENV: str(tmp_path / "missing-config.json")}
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    ports = ReplayPorts(task_root=task_root, release=rel, installed="0.1.133")
    adopt_branch = "release/lu-machinery-0.1.134"
    post_branch = "release/start-0.1.135"

    # Both PRs already exist (matching how release_cut opened #14041 and #2904 for 0.1.134).
    ports.prs[(PRODUCT_REPO, adopt_branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    ports.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)
    ports.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(REL_134_ADOPT_HEAD)
    ports.runs[(PRODUCT_REPO, 14041, adopt_branch)] = [
        _write_review_task(
            task_root, task_id="relrev-public-pr14041-2a662543", repository=PRODUCT_REPO,
            pr_number=14041, branch=adopt_branch, head=REL_134_ADOPT_HEAD, status="done",
        )
    ]

    ports.prs[(MACHINERY_REPO, post_branch)] = [_post_pr("0.1.134", 2904, REL_134_POST_HEAD)]
    ports.qstatus[(MACHINERY_REPO, 2904)] = _qstatus(REL_134_POST_HEAD)
    ports.rollups[(MACHINERY_REPO, 2904)] = _green_rollup(REL_134_POST_HEAD)
    ports.runs[(MACHINERY_REPO, 2904, post_branch)] = [
        _write_review_task(
            task_root, task_id="relrev-machinery-pr2904-759fb78f", repository=MACHINERY_REPO,
            pr_number=2904, branch=post_branch, head=REL_134_POST_HEAD, status="done",
        )
    ]

    # Adopt review recorded, then adopt queued; post-release untouched while adopt is not merged.
    assert release_advance.advance_release(ports, state_dir=state_dir, environ=env).step == "adopt_record_review"
    assert release_advance.advance_release(ports, state_dir=state_dir, environ=env).step == "adopt_queue"
    assert release_advance.advance_release(ports, state_dir=state_dir, environ=env).step == "adopt_merge_queue"
    assert all(ev[1][1] != 2904 for ev in ports.events if ev[0] in ("record_verdict", "queue_pr"))

    # Adopt merges -> advances existing #2904 without calling start_post_release.
    ports.prs[(PRODUCT_REPO, adopt_branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="MERGED")]
    assert release_advance.advance_release(ports, state_dir=state_dir, environ=env).step == "post_release_record_review"
    assert release_advance.advance_release(ports, state_dir=state_dir, environ=env).step == "post_release_queue"
    ports.prs[(MACHINERY_REPO, post_branch)] = [_post_pr("0.1.134", 2904, REL_134_POST_HEAD, state="MERGED")]
    ready = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (ready.status, ready.step, ready.notified) == ("ready", "ready_to_install", True)
    assert all(kind != "start_post_release" for kind, _ in ports.events)
    assert len(ports.messages) == 1
    assert REL_134_WHEEL in ports.messages[0][1]
    assert REL_134_SDIST in ports.messages[0][1]
    assert REL_134_SUMS in ports.messages[0][1]


def test_ac01_stale_head_missing_attestation_and_rejection_stop_with_one_message(tmp_path: Path) -> None:
    """Defect class: AC-01 violation recording stale/unattested reviews or continuing past rejection."""
    env = {release_advance.CONFIG_ENV: str(tmp_path / "missing-config.json")}
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    branch = "release/lu-machinery-0.1.134"
    stale_sha = "1" * 40

    # Case A: stale review head -> never calls record_verdict, stops once.
    s_stale = tmp_path / "state-stale"
    p_stale = ReplayPorts(task_root=tmp_path / "tasks-stale", release=rel)
    p_stale.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    p_stale.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)
    p_stale.runs[(PRODUCT_REPO, 14041, branch)] = [
        _write_review_task(
            tmp_path / "tasks-stale", task_id="rev-stale", repository=PRODUCT_REPO,
            pr_number=14041, branch=branch, head=stale_sha, status="done",
        )
    ]
    r_stale = release_advance.advance_release(p_stale, state_dir=s_stale, environ=env)
    assert r_stale.status == "stopped" and r_stale.notified is True
    assert "stale review head" in r_stale.detail
    assert all(kind != "record_verdict" for kind, _ in p_stale.events)
    assert len(p_stale.messages) == 1
    # Second tick does not send a second message.
    r_stale_2 = release_advance.advance_release(p_stale, state_dir=s_stale, environ=env)
    assert r_stale_2.status == "stopped" and r_stale_2.notified is False
    assert len(p_stale.messages) == 1

    # Case B: missing result_sha256 attestation -> never calls record_verdict, stops once.
    s_unatt = tmp_path / "state-unatt"
    p_unatt = ReplayPorts(task_root=tmp_path / "tasks-unatt", release=rel)
    p_unatt.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    p_unatt.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)
    p_unatt.runs[(PRODUCT_REPO, 14041, branch)] = [
        _write_review_task(
            tmp_path / "tasks-unatt", task_id="rev-unatt", repository=PRODUCT_REPO,
            pr_number=14041, branch=branch, head=REL_134_ADOPT_HEAD, status="done", include_digest=False,
        )
    ]
    r_unatt = release_advance.advance_release(p_unatt, state_dir=s_unatt, environ=env)
    assert r_unatt.status == "stopped" and r_unatt.notified is True
    assert "result_sha256" in r_unatt.detail
    assert all(kind != "record_verdict" for kind, _ in p_unatt.events)
    assert len(p_unatt.messages) == 1

    # Case C: unattested model (unknown family) -> never calls record_verdict, stops once.
    s_badmod = tmp_path / "state-badmod"
    p_badmod = ReplayPorts(task_root=tmp_path / "tasks-badmod", release=rel)
    p_badmod.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    p_badmod.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)
    p_badmod.runs[(PRODUCT_REPO, 14041, branch)] = [
        _write_review_task(
            tmp_path / "tasks-badmod", task_id="rev-badmod", repository=PRODUCT_REPO,
            pr_number=14041, branch=branch, head=REL_134_ADOPT_HEAD, status="done", model="mystery-model-9",
        )
    ]
    r_badmod = release_advance.advance_release(p_badmod, state_dir=s_badmod, environ=env)
    assert r_badmod.status == "stopped" and r_badmod.notified is True
    assert all(kind != "record_verdict" for kind, _ in p_badmod.events)
    assert len(p_badmod.messages) == 1

    # Case D: unreadable / malformed review reply -> never calls record_verdict, stops once.
    s_unrd = tmp_path / "state-unrd"
    p_unrd = ReplayPorts(task_root=tmp_path / "tasks-unrd", release=rel)
    p_unrd.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    p_unrd.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)
    p_unrd.runs[(PRODUCT_REPO, 14041, branch)] = [
        _write_review_task(
            tmp_path / "tasks-unrd", task_id="rev-unrd", repository=PRODUCT_REPO,
            pr_number=14041, branch=branch, head=REL_134_ADOPT_HEAD, status="done",
            reply_override="not valid structured review json",
        )
    ]
    r_unrd = release_advance.advance_release(p_unrd, state_dir=s_unrd, environ=env)
    assert r_unrd.status == "stopped" and r_unrd.notified is True
    assert "unreadable or unattested" in r_unrd.detail
    assert all(kind != "record_verdict" for kind, _ in p_unrd.events)
    assert len(p_unrd.messages) == 1

    # Case E: settled attested rejection -> records rejection, stops once, never queues.
    s_rej = tmp_path / "state-rej"
    p_rej = ReplayPorts(task_root=tmp_path / "tasks-rej", release=rel)
    p_rej.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    p_rej.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)
    p_rej.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(REL_134_ADOPT_HEAD)
    p_rej.runs[(PRODUCT_REPO, 14041, branch)] = [
        _write_review_task(
            tmp_path / "tasks-rej", task_id="rev-rej", repository=PRODUCT_REPO,
            pr_number=14041, branch=branch, head=REL_134_ADOPT_HEAD, status="done", verdict="REQUEST_CHANGES",
        )
    ]
    r_rej = release_advance.advance_release(p_rej, state_dir=s_rej, environ=env)
    assert r_rej.status == "stopped" and r_rej.notified is True
    assert "CHANGES_REQUESTED" in r_rej.detail
    assert any(kind == "record_verdict" for kind, _ in p_rej.events)
    assert all(kind != "queue_pr" for kind, _ in p_rej.events)
    assert len(p_rej.messages) == 1
    assert "stopped on lu-machinery 0.1.134" in p_rej.messages[0][1]


def test_ac02_red_check_moved_head_and_queue_ejection_refuse_and_stop_once(tmp_path: Path) -> None:
    """Defect class: AC-02 violation queueing on red CI, moved head, or re-enqueueing after ejection."""
    env = {release_advance.CONFIG_ENV: str(tmp_path / "missing-config.json")}
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    branch = "release/lu-machinery-0.1.134"

    # Case A: approved PR with red CI check -> never queues, stops once.
    s_red = tmp_path / "state-red"
    p_red = ReplayPorts(task_root=tmp_path / "tasks-red", release=rel)
    p_red.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    p_red.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)
    p_red.comments[(PRODUCT_REPO, 14041)] = [_approved_comment(sha=REL_134_ADOPT_HEAD, task="rev-ok")]
    p_red.rollups[(PRODUCT_REPO, 14041)] = _failing_rollup(REL_134_ADOPT_HEAD)
    r_red = release_advance.advance_release(p_red, state_dir=s_red, environ=env)
    assert (r_red.status, r_red.step, r_red.notified) == ("stopped", "adopt_ci", True)
    assert "CI Gate" in r_red.detail
    assert all(kind != "queue_pr" for kind, _ in p_red.events)
    assert len(p_red.messages) == 1

    # Case B: head moved between ticks -> stops once, never queues.
    s_moved = tmp_path / "state-moved"
    p_moved = ReplayPorts(task_root=tmp_path / "tasks-moved", release=rel)
    p_moved.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    p_moved.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)
    p_moved.comments[(PRODUCT_REPO, 14041)] = [_approved_comment(sha=REL_134_ADOPT_HEAD, task="rev-ok")]
    p_moved.rollups[(PRODUCT_REPO, 14041)] = _pending_rollup(REL_134_ADOPT_HEAD)
    assert release_advance.advance_release(p_moved, state_dir=s_moved, environ=env).status == "waiting"

    moved_sha = "b" * 40
    p_moved.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, moved_sha)]
    p_moved.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(moved_sha)
    p_moved.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(moved_sha)
    r_moved = release_advance.advance_release(p_moved, state_dir=s_moved, environ=env)
    assert (r_moved.status, r_moved.step, r_moved.notified) == ("stopped", "adopt_head", True)
    assert "head moved" in r_moved.detail
    assert all(kind != "queue_pr" for kind, _ in p_moved.events)

    # Case D: non-gate check green while required CI Gate has not reported yet -> waits, does not halt or queue.
    s_wait = tmp_path / "state-wait-gate"
    p_wait = ReplayPorts(task_root=tmp_path / "tasks-wait-gate", release=rel)
    p_wait.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    p_wait.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD, merge_state="BLOCKED")
    p_wait.comments[(PRODUCT_REPO, 14041)] = [_approved_comment(sha=REL_134_ADOPT_HEAD, task="rev-ok")]
    p_wait.rollups[(PRODUCT_REPO, 14041)] = {
        "headRefOid": REL_134_ADOPT_HEAD,
        "statusCheckRollup": [
            {
                "__typename": "CheckRun",
                "name": "pr-lifecycle",
                "workflowName": "pr-lifecycle",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "completedAt": "2026-12-17T12:05:00Z",
            }
        ],
    }
    r_wait = release_advance.advance_release(p_wait, state_dir=s_wait, environ=env)
    assert (r_wait.status, r_wait.step) == ("waiting", "adopt_ci")
    assert "CI Gate" in r_wait.detail
    assert p_wait.events == []

    # Case E: ejected from merge queue -> stops once, never re-enqueues.
    s_eject = tmp_path / "state-eject"
    p_eject = ReplayPorts(task_root=tmp_path / "tasks-eject", release=rel)
    p_eject.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    p_eject.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)
    p_eject.comments[(PRODUCT_REPO, 14041)] = [_approved_comment(sha=REL_134_ADOPT_HEAD, task="rev-ok")]
    p_eject.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(REL_134_ADOPT_HEAD)
    assert release_advance.advance_release(p_eject, state_dir=s_eject, environ=env).step == "adopt_queue"

    # Simulate ejection (no longer in merge queue, still OPEN).
    p_eject.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD, in_queue=False)
    r_eject = release_advance.advance_release(p_eject, state_dir=s_eject, environ=env)
    assert (r_eject.status, r_eject.step, r_eject.notified) == ("stopped", "adopt_merge_queue", True)
    assert "ejected" in r_eject.detail
    assert sum(1 for kind, _ in p_eject.events if kind == "queue_pr") == 1


def test_ac04_concurrency_lock_and_crash_restart_prevent_duplicate_pr_review_or_message(tmp_path: Path) -> None:
    """Defect class: AC-04 violation from concurrent runs or restarts creating duplicate PRs, reviews, or messages."""
    state_dir = tmp_path / "state"
    env = {release_advance.CONFIG_ENV: str(tmp_path / "missing-config.json")}
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    branch = "release/lu-machinery-0.1.134"
    ports = ReplayPorts(task_root=tmp_path / "tasks", release=rel)
    ports.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    ports.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)

    # 1. Held release-advance.lock makes a concurrent run return busy with zero mutations.
    state_dir.mkdir(mode=0o700)
    lock_file = state_dir / "release-advance.lock"
    with lock_file.open("wb") as held:
        lock_file.chmod(0o600)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        busy = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
        assert (busy.status, busy.step) == ("busy", "lock")
        assert ports.events == []
        fcntl.flock(held, fcntl.LOCK_UN)

    # 2. Active release_cut lock returns busy with zero mutations.
    ports.cut_busy = True
    busy_cut = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (busy_cut.status, busy_cut.step) == ("busy", "release_cut_lock")
    assert ports.events == []
    ports.cut_busy = False

    # 3. Missing review dispatches ONCE; restart before task appears refuses instead of dispatching a second review.
    ports.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(REL_134_ADOPT_HEAD)
    r_disp = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r_disp.status, r_disp.step) == ("advanced", "adopt_dispatch_review")
    r_dup_rev = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert r_dup_rev.status == "stopped"
    assert sum(1 for kind, _ in ports.events if kind == "dispatch_review") == 1

    # 4. Restart after post-release start crash (no PR created) never starts a second post-release PR.
    state_dir_2 = tmp_path / "state-post"
    ports_2 = ReplayPorts(task_root=tmp_path / "tasks-post", release=rel)
    ports_2.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="MERGED")]
    # First call starts post-release, but simulate crash where no PR appeared on GitHub.
    r_start = release_advance.advance_release(ports_2, state_dir=state_dir_2, environ=env)
    assert (r_start.status, r_start.step) == ("advanced", "post_release_start")
    r_retry = release_advance.advance_release(ports_2, state_dir=state_dir_2, environ=env)
    assert (r_retry.status, r_retry.step) == ("stopped", "post_release_start")
    assert sum(1 for kind, _ in ports_2.events if kind == "start_post_release") == 1

    # 5. Transient Fleet Comms failure on stop retries ONLY notification without redoing mutations.
    state_dir_3 = tmp_path / "state-notify"
    ports_3 = ReplayPorts(task_root=tmp_path / "tasks-notify", release=rel)
    ports_3.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, is_draft=True)]
    ports_3.fail_notify = True
    r_fail_n = release_advance.advance_release(ports_3, state_dir=state_dir_3, environ=env)
    assert (r_fail_n.status, r_fail_n.notified) == ("stopped", False)
    assert ports_3.messages == []
    ports_3.fail_notify = False
    r_ok_n = release_advance.advance_release(ports_3, state_dir=state_dir_3, environ=env)
    assert (r_ok_n.status, r_ok_n.notified) == ("stopped", True)
    assert len(ports_3.messages) == 1
    r_again = release_advance.advance_release(ports_3, state_dir=state_dir_3, environ=env)
    assert (r_again.status, r_again.notified) == ("stopped", False)
    assert len(ports_3.messages) == 1


def test_ac05_kill_switch_disables_next_run_and_malformed_config_fails_closed(tmp_path: Path) -> None:
    """Defect class: AC-05 kill switch ignored or malformed config silently defaulting to enabled."""
    cfg = tmp_path / "release_advance.json"
    cfg.write_text(json.dumps({"enabled": False}), encoding="utf-8")
    env = {release_advance.CONFIG_ENV: str(cfg)}

    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    ports = ReplayPorts(task_root=tmp_path / "tasks", release=rel)
    report = release_advance.advance_release(ports, state_dir=tmp_path / "state", environ=env)
    assert (report.status, report.step) == ("disabled", "disabled")
    assert ports.events == []

    # Non-boolean enabled fails closed.
    cfg.write_text(json.dumps({"enabled": "false"}), encoding="utf-8")
    with pytest.raises(release_advance.AdvanceConfigError):
        release_advance.advance_release(ports, state_dir=tmp_path / "state", environ=env)

    # Unknown keys fail closed.
    cfg.write_text(json.dumps({"enabled": True, "bogus": 1}), encoding="utf-8")
    with pytest.raises(release_advance.AdvanceConfigError):
        release_advance.advance_release(ports, state_dir=tmp_path / "state", environ=env)


def test_already_installed_and_mismatched_release_digests_behave_safely(tmp_path: Path) -> None:
    """Defect class: notifying ready for an already-installed release or shipping mismatched asset digests."""
    env = {release_advance.CONFIG_ENV: str(tmp_path / "missing-config.json")}
    rel_ok = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    ports_inst = ReplayPorts(task_root=tmp_path / "tasks-inst", release=rel_ok, installed="0.1.134")
    r_inst = release_advance.advance_release(ports_inst, state_dir=tmp_path / "state-inst", environ=env)
    assert (r_inst.status, r_inst.step) == ("idle", "already_installed")
    assert ports_inst.messages == []

    # Mismatched wheel digest between release asset and release notes -> stops once, never says ready.
    rel_bad = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
        notes_wheel_override="0" * 64,
    )
    ports_bad = ReplayPorts(task_root=tmp_path / "tasks-bad", release=rel_bad, installed="0.1.133")
    ports_bad.prs[(PRODUCT_REPO, "release/lu-machinery-0.1.134")] = [
        _adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="MERGED")
    ]
    ports_bad.prs[(MACHINERY_REPO, "release/start-0.1.135")] = [
        _post_pr("0.1.134", 2904, REL_134_POST_HEAD, state="MERGED")
    ]
    r_bad = release_advance.advance_release(ports_bad, state_dir=tmp_path / "state-bad", environ=env)
    assert (r_bad.status, r_bad.step, r_bad.notified) == ("stopped", "release_provenance", True)
    assert "does not match" in r_bad.detail
    assert len(ports_bad.messages) == 1
    assert "stopped on lu-machinery 0.1.134" in ports_bad.messages[0][1]


def test_live_ports_invoke_existing_recorder_publisher_post_release_and_comms_from_public_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: wrong cwd or wrong flags passed to record_cf_verdict, publish pr-merge, or post-release."""
    primary = tmp_path / "public-checkout"
    primary.mkdir()
    machinery_checkout = tmp_path / "machinery-checkout"
    machinery_checkout.mkdir()
    task_root = tmp_path / "tasks"
    branch = "release/lu-machinery-0.1.134"
    run = _write_review_task(
        task_root, task_id="relrev-public-pr14041-2a662543", repository=PRODUCT_REPO,
        pr_number=14041, branch=branch, head=REL_134_ADOPT_HEAD, status="done",
    )
    runtime_py = tmp_path / "venv" / "bin" / "python"
    ports = release_advance.LiveAdvancePorts(
        machinery_repo=MACHINERY_REPO,
        product_repo=PRODUCT_REPO,
        machinery_checkout=machinery_checkout,
        primary=primary,
        runtime_python=runtime_py,
        task_root=task_root,
        alert=True,
    )

    calls: list[tuple[list[str], Path | None, str | None]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs.get("cwd"), kwargs.get("input")))
        if "lu_machinery.review.record_cf_verdict" in cmd:
            out = json.dumps({
                "task": run.task_id, "pr": 14041, "head": REL_134_ADOPT_HEAD,
                "review_mode": "cross_family", "comment": "posted", "status": "posted",
                "publication_marker": "stored", "verdict": "APPROVED",
            })
            return subprocess.CompletedProcess(cmd, 0, out, "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(
        release_cut, "_running_module_base",
        lambda module: ([runtime_py, "-I", "-m", module], None),
    )

    receipt = ports.record_verdict(
        run.task_id, run.record["run_nonce"], 14041, PRODUCT_REPO,
        REL_134_ADOPT_HEAD, branch, run.record["result_sha256"],
    )
    assert receipt["verdict"] == "APPROVED"
    ports.queue_pr(PRODUCT_REPO, 14041, REL_134_ADOPT_HEAD, expect_queue=True)
    ports.start_post_release("claude/claude-opus-5-5", product_commit=REL_134_ADOPT_MERGE, adopt_pr=14041)
    ports.notify("release-advance: ready to install lu-machinery 0.1.134", "key-1")

    assert calls[0][0] == [
        str(runtime_py), "-I", "-m", "lu_machinery.review.record_cf_verdict",
        "--task-id", run.task_id, "--pr", "14041", "--review-mode", "cross_family",
    ]
    assert calls[0][1] == primary
    assert calls[1][0] == [
        str(runtime_py), "-I", "-m", "lu_machinery.publish",
        "pr-merge", "--repo", PRODUCT_REPO, "--number", "14041",
        "--match-head", REL_134_ADOPT_HEAD, "--expect-queue", "true",
    ]
    assert calls[1][1] == primary
    assert calls[2][0] == [
        str(runtime_py), "-I", "-m", "lu_machinery.release_cut",
        "post-release", "--x-agent", "claude/claude-opus-5-5",
        "--product-commit", REL_134_ADOPT_MERGE, "--adopt-pr", "14041", "--no-alert",
    ]
    assert calls[2][1] == primary
    assert calls[3][0] == [
        str(runtime_py), "-I", "-m", "lu_machinery.fleet_comms",
        "channel", "publish", "cto", "-",
        "--sender", "release-advance", "--source", "release",
        "--recipient", "claude-cto", "--idempotency-key", "key-1",
    ]
    assert calls[3][2] == "release-advance: ready to install lu-machinery 0.1.134"


def test_reconcile_service_unit_wires_release_cut_advance_and_cli_respects_worker_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: missing systemd timer wiring or release_cut advance CLI regression."""
    unit = Path(__file__).resolve().parents[1] / "packaging" / "systemd" / "learn-ukrainian-reconcile.service"
    lines = unit.read_text(encoding="utf-8").splitlines()
    assert "ExecStartPost=-@REPO_ROOT@/.venv/bin/python -I -m lu_machinery.release_cut advance" in lines

    # Refuses running inside a dispatched worker.
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "worker-task")
    assert release_cut.main(["advance"]) == 2
    assert "outside a dispatched worker" in capsys.readouterr().err

    # Disabled setting exits 0 cleanly through release_cut advance CLI.
    monkeypatch.delenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", raising=False)
    cfg = tmp_path / "release_advance.json"
    cfg.write_text(json.dumps({"enabled": False}), encoding="utf-8")
    monkeypatch.setenv(release_advance.CONFIG_ENV, str(cfg))
    assert release_cut.main(["advance", "--json"]) == 0
    out = capsys.readouterr().out
    assert "status=disabled" in out


def test_live_ports_list_review_runs_reads_real_task_store_records(tmp_path: Path) -> None:
    """Defect class: LiveAdvancePorts.list_review_runs failing to load real review records from task_root."""
    task_root = tmp_path / "tasks"
    branch = "release/lu-machinery-0.1.134"
    _write_review_task(
        task_root, task_id="relrev-public-pr14041-2a662543", repository=PRODUCT_REPO,
        pr_number=14041, branch=branch, head=REL_134_ADOPT_HEAD, status="done",
    )
    ports = release_advance.LiveAdvancePorts(
        machinery_repo=MACHINERY_REPO,
        product_repo=PRODUCT_REPO,
        machinery_checkout=tmp_path,
        primary=tmp_path,
        runtime_python=tmp_path / "venv" / "bin" / "python",
        task_root=task_root,
        alert=False,
    )
    runs = ports.list_review_runs(PRODUCT_REPO, 14041, branch)
    assert len(runs) == 1
    assert runs[0].task_id == "relrev-public-pr14041-2a662543"
    assert runs[0].reply is not None
    assert REL_134_ADOPT_HEAD in runs[0].reply


def test_resume_recovers_after_rejection_and_fix_push_with_recorded_or_unrecorded_review(tmp_path: Path) -> None:
    """Defect class: --resume failing to clear old head tracking or blocking CF-stale with a valid new-head review."""
    env = {release_advance.CONFIG_ENV: str(tmp_path / "missing-config.json")}
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    branch = "release/lu-machinery-0.1.134"
    new_head = "b" * 40

    # Scenario 1: rejected at head A, fix pushed as head B with recorded APPROVE + green CI -> --resume queues head B.
    s1 = tmp_path / "state-resume-1"
    p1 = ReplayPorts(task_root=tmp_path / "tasks-resume-1", release=rel)
    p1.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    p1.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)
    p1.comments[(PRODUCT_REPO, 14041)] = [
        _approved_comment(sha=REL_134_ADOPT_HEAD, task="rev-a", verdict="CHANGES_REQUESTED")
    ]
    r_stop = release_advance.advance_release(p1, state_dir=s1, environ=env)
    assert r_stop.status == "stopped" and len(p1.messages) == 1

    # Push fix commit as new_head with recorded APPROVE and green CI.
    p1.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, new_head)]
    p1.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(new_head)
    p1.comments[(PRODUCT_REPO, 14041)].append(_approved_comment(sha=new_head, task="rev-b", verdict="APPROVED"))
    p1.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(new_head)
    r_resumed = release_advance.advance_release(p1, state_dir=s1, environ=env, resume=True)
    assert (r_resumed.status, r_resumed.step) == ("advanced", "adopt_queue")
    assert len(p1.messages) == 1

    # Scenario 2: rejected at head A (CF-stale on GitHub), fix pushed as head B with settled unrecorded APPROVE ->
    # --resume records head B review, then next tick queues head B.
    s2 = tmp_path / "state-resume-2"
    t2 = tmp_path / "tasks-resume-2"
    p2 = ReplayPorts(task_root=t2, release=rel)
    p2.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    p2.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)
    p2.comments[(PRODUCT_REPO, 14041)] = [
        _approved_comment(sha=REL_134_ADOPT_HEAD, task="rev-a", verdict="CHANGES_REQUESTED")
    ]
    assert release_advance.advance_release(p2, state_dir=s2, environ=env).status == "stopped"

    p2.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, new_head)]
    p2.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(new_head)
    p2.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(new_head)
    p2.runs[(PRODUCT_REPO, 14041, branch)] = [
        _write_review_task(
            t2, task_id="rev-b", repository=PRODUCT_REPO,
            pr_number=14041, branch=branch, head=new_head, status="done", verdict="APPROVE",
        )
    ]
    r_rec = release_advance.advance_release(p2, state_dir=s2, environ=env, resume=True)
    assert (r_rec.status, r_rec.step) == ("advanced", "adopt_record_review")
    r_q = release_advance.advance_release(p2, state_dir=s2, environ=env)
    assert (r_q.status, r_q.step) == ("advanced", "adopt_queue")

    # Scenario 3: CF-stale on GitHub with NO review run for the new head still stops cleanly.
    s3 = tmp_path / "state-stale-only"
    p3 = ReplayPorts(task_root=tmp_path / "tasks-stale-only", release=rel)
    p3.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, new_head)]
    p3.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(new_head)
    p3.comments[(PRODUCT_REPO, 14041)] = [
        _approved_comment(sha=REL_134_ADOPT_HEAD, task="rev-a", verdict="APPROVED")
    ]
    r_stale = release_advance.advance_release(p3, state_dir=s3, environ=env)
    assert (r_stale.status, r_stale.step) == ("stopped", "adopt_review")
    assert "stale review verdict" in r_stale.detail


def test_merge_state_reread_after_ci_rollup_avoids_halting_healthy_release(tmp_path: Path) -> None:
    """Defect class: stale BLOCKED merge_state_status read before CI finishes permanently halting a green PR."""
    env = {release_advance.CONFIG_ENV: str(tmp_path / "missing-config.json")}
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    branch = "release/lu-machinery-0.1.134"

    # Case A: CI Gate finishes between initial queue_status (BLOCKED) and post-rollup re-read (CLEAN) -> queues cleanly.
    class RacingPorts(ReplayPorts):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.q_calls = 0

        def queue_status(self, repository: str, pr_number: int, branch_name: str) -> release_advance.QueueStatus:
            self.q_calls += 1
            if self.q_calls == 1:
                return _qstatus(REL_134_ADOPT_HEAD, merge_state="BLOCKED")
            return _qstatus(REL_134_ADOPT_HEAD, merge_state="CLEAN")

    p_race = RacingPorts(task_root=tmp_path / "tasks-race", release=rel)
    p_race.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    p_race.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD, merge_state="CLEAN")
    p_race.comments[(PRODUCT_REPO, 14041)] = [_approved_comment(sha=REL_134_ADOPT_HEAD, task="rev-ok")]
    p_race.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(REL_134_ADOPT_HEAD)

    r_race = release_advance.advance_release(p_race, state_dir=tmp_path / "state-race", environ=env)
    assert (r_race.status, r_race.step) == ("advanced", "adopt_queue")
    assert p_race.messages == []

    # Case B: BLOCKED persists across two ticks -> first waits, second stops with one message.
    s_persist = tmp_path / "state-persist"
    p_persist = ReplayPorts(task_root=tmp_path / "tasks-persist", release=rel)
    p_persist.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    p_persist.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD, merge_state="BLOCKED")
    p_persist.comments[(PRODUCT_REPO, 14041)] = [_approved_comment(sha=REL_134_ADOPT_HEAD, task="rev-ok")]
    p_persist.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(REL_134_ADOPT_HEAD)

    r_first = release_advance.advance_release(p_persist, state_dir=s_persist, environ=env)
    assert (r_first.status, r_first.step) == ("waiting", "adopt_ci")
    assert p_persist.messages == []
    r_second = release_advance.advance_release(p_persist, state_dir=s_persist, environ=env)
    assert (r_second.status, r_second.step, r_second.notified) == ("stopped", "adopt_queue", True)
    assert len(p_persist.messages) == 1


def test_fork_pr_using_release_branch_name_does_not_block_post_release(tmp_path: Path) -> None:
    """Defect class: unrelated cross-repository fork PR on release branch name blocking start_post_release."""
    env = {release_advance.CONFIG_ENV: str(tmp_path / "missing-config.json")}
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    ports = ReplayPorts(task_root=tmp_path / "tasks-fork", release=rel)
    ports.prs[(PRODUCT_REPO, "release/lu-machinery-0.1.134")] = [
        _adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="MERGED")
    ]
    ports.prs[(MACHINERY_REPO, "release/start-0.1.135")] = [
        release_advance.PullRequestInfo(
            number=9999,
            title="unrelated fork PR",
            state="CLOSED",
            draft=False,
            head_ref_name="release/start-0.1.135",
            head_sha="c" * 40,
            base_ref_name="main",
            cross_repository=True,
        )
    ]
    report = release_advance.advance_release(ports, state_dir=tmp_path / "state-fork", environ=env)
    assert (report.status, report.step) == ("advanced", "post_release_start")
    assert ports.events == [("start_post_release", ("claude/claude-opus-5-5", REL_134_ADOPT_MERGE, 14041))]


def _machinery_history(repo: Path) -> dict[str, str]:
    """A real ``main`` with two direct commits and one merged PR branch, plus an unmerged branch."""
    repo.mkdir()
    _git(repo, "init", "--quiet", "--initial-branch=main")

    def commit(subject: str) -> str:
        _git(repo, "commit", "--quiet", "--allow-empty", "-m", subject)
        return _git(repo, "rev-parse", "HEAD")

    commits = {"release": commit("release")}
    _git(repo, "switch", "--quiet", "-c", "pr")
    commits["merged_pr_branch"] = commit("PR-branch commit that was never main")
    _git(repo, "switch", "--quiet", "main")
    _git(repo, "merge", "--quiet", "--no-ff", "-m", "merge PR", "pr")
    commits["later_main"] = commit("later main commit")
    _git(repo, "switch", "--quiet", "-c", "unmerged")
    commits["unmerged_branch"] = commit("never merged")
    _git(repo, "switch", "--quiet", "main")
    return commits


def _release_134(commit: str) -> release_advance.ReleaseInfo:
    return _make_release("0.1.134", commit=commit, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS)


def _ports_at_stage(root: Path, stage: str, release: release_advance.ReleaseInfo, remote: Path) -> ReplayPorts:
    """Ports whose next step, when provenance holds, is ``dispatch_review``, ``queue_pr`` or the ready message."""
    ports = ReplayPorts(task_root=root / f"tasks-{stage}", release=release, installed="0.1.133")
    ports.machinery_remote = remote
    state = "MERGED" if stage == "ready" else "OPEN"
    ports.prs[(PRODUCT_REPO, "release/lu-machinery-0.1.134")] = [
        _adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state=state)
    ]
    ports.prs[(MACHINERY_REPO, "release/start-0.1.135")] = [
        _post_pr("0.1.134", 2904, REL_134_POST_HEAD, state=state)
    ]
    ports.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)
    ports.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(REL_134_ADOPT_HEAD)
    if stage == "queue_pr":
        ports.comments[(PRODUCT_REPO, 14041)] = [_approved_comment(sha=REL_134_ADOPT_HEAD, task="rev-ok")]
    return ports


def _advance_at_stage(ports: ReplayPorts, root: Path, stage: str) -> release_advance.AdvanceReport:
    env = {release_advance.CONFIG_ENV: str(root / "missing-config.json")}
    return release_advance.advance_release(ports, state_dir=root / f"state-{stage}", environ=env)


STAGES = ("dispatch_review", "queue_pr", "ready")


@pytest.mark.parametrize("annotated", [True, False], ids=["annotated", "lightweight"])
def test_tag_on_main_first_parent_history_advances_every_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, annotated: bool,
) -> None:
    """Defect class: a valid tag refused, an annotated tag compared unpeeled, or scratch repositories left behind."""
    remote = tmp_path / "machinery"
    commits = _machinery_history(remote)
    _git(remote, "tag", *(("-a", "-m", "release") if annotated else ()), "v0.1.134", commits["release"])
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))

    for stage in STAGES:
        ports = _ports_at_stage(tmp_path, stage, _release_134(commits["release"]), remote)
        report = _advance_at_stage(ports, tmp_path, stage)
        assert [kind for kind, _ in ports.events] == ["notify" if stage == "ready" else stage], report
    assert f"release commit: {commits['release']}" in ports.messages[0][1]
    assert list(scratch.iterdir()) == []


@pytest.mark.parametrize(
    ("case", "detail"),
    [
        ("unmerged_branch", "first-parent"),
        ("merged_pr_branch", "first-parent"),
        ("moved_tag", "must name tag"),
        ("missing_tag", "is missing"),
        ("tag_on_tree", "does not name a commit"),
        ("notes_without_commit", "found none"),
        ("notes_with_two_commits", "must name tag"),
        ("notes_without_identity", "no Identity section"),
        ("identity_without_wheel", "no digest for lu_machinery-0.1.134-py3-none-any.whl"),
        ("identity_without_sdist", "no digest for lu_machinery-0.1.134.tar.gz"),
    ],
)
def test_unproven_release_stops_before_review_enqueue_or_ready(tmp_path: Path, case: str, detail: str) -> None:
    """Defect class: advancing a release whose tag, notes commit or noted digests do not prove it came from main."""
    remote = tmp_path / "machinery"
    commits = _machinery_history(remote)
    tagged = {
        "unmerged_branch": commits["unmerged_branch"],
        "merged_pr_branch": commits["merged_pr_branch"],
        "moved_tag": commits["later_main"],
        "tag_on_tree": "main^{tree}",
    }.get(case, commits["release"])
    if case != "missing_tag":
        _git(remote, "tag", "v0.1.134", tagged)
    # Only the named defect is present: a branch case has matching notes, a moved tag keeps the old ones.
    release = _release_134(commits.get(case, commits["release"]))
    commit_line = f"- Commit: `{commits['release']}`\n"
    notes = {
        "notes_without_commit": release.body.replace(commit_line, ""),
        "notes_with_two_commits": f"- Commit: `{commits['later_main']}`\n{release.body}",
        "notes_without_identity": release.body.partition("## Identity")[0],
        "identity_without_wheel": release.body.replace(f"{REL_134_WHEEL}  ", ""),
        "identity_without_sdist": release.body.replace(f"{REL_134_SDIST}  ", ""),
    }.get(case, release.body)
    release = dataclasses.replace(release, body=notes)

    for stage in STAGES:
        ports = _ports_at_stage(tmp_path, stage, release, remote)
        report = _advance_at_stage(ports, tmp_path, stage)
        assert (report.status, report.step) == ("stopped", "release_provenance")
        assert detail in report.detail
        assert [kind for kind, _ in ports.events] == ["notify"]
        assert "stopped on lu-machinery 0.1.134" in ports.messages[0][1]


def test_tag_fetch_failure_retries_on_the_next_tick_without_halting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a network failure halting the release, or being taken as proof of provenance."""
    remote = tmp_path / "machinery"
    commits = _machinery_history(remote)
    _git(remote, "tag", "v0.1.134", commits["release"])
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    ports = _ports_at_stage(tmp_path, "ready", _release_134(commits["release"]), tmp_path / "unreachable")

    with pytest.raises(release_advance.AdvanceProbeError, match="cannot fetch main and release tag"):
        _advance_at_stage(ports, tmp_path, "ready")
    assert ports.events == []
    assert list(scratch.iterdir()) == []

    ports.machinery_remote = remote
    assert _advance_at_stage(ports, tmp_path, "ready").status == "ready"


@pytest.mark.parametrize(
    ("lock", "detail"),
    [
        (_lock_text("0.1.134"), None),
        (_lock_text("0.1.134", url=_wheel_url("0.1.134").replace(MACHINERY_REPO, "someone/fork")), "wheel URL"),
        (_lock_text("0.1.134").replace('version = "0.1.134"', 'version = "0.1.133"'), "pins lu-machinery 0.1.133"),
        (_lock_text("0.1.134", wheel="0" * 64), "wheel hash"),
        (_lock_text("0.1.134").replace('name = "lu-machinery"', 'name = "other"'), "0 lu-machinery entries"),
        ("not [toml", "not valid TOML"),
    ],
    ids=["match", "url", "version", "sha256", "missing", "malformed"],
)
def test_ready_message_requires_the_product_lock_to_pin_the_release_wheel(
    tmp_path: Path, lock: str, detail: str | None,
) -> None:
    """Defect class: "ready to install" for a wheel that the adopted product main does not pin."""
    remote = tmp_path / "machinery"
    commits = _machinery_history(remote)
    _git(remote, "tag", "v0.1.134", commits["release"])
    product = tmp_path / "product"
    product.mkdir()
    _git(product, "init", "--quiet", "--initial-branch=main")
    (product / "uv.lock").write_text(lock, encoding="utf-8")
    _git(product, "add", "uv.lock")
    _git(product, "commit", "--quiet", "-m", "adopt")
    ports = _ports_at_stage(tmp_path, "ready", _release_134(commits["release"]), remote)
    ports.product_checkout = product

    report = _advance_at_stage(ports, tmp_path, "ready")
    assert len(ports.messages) == 1
    if detail is None:
        assert report.status == "ready"
    else:
        assert (report.status, report.step) == ("stopped", "product_pin")
        assert detail in report.detail
        assert "ready to install" not in ports.messages[0][1]


@pytest.mark.parametrize(
    ("stderr", "error"),
    [
        ("gh: Not Found (HTTP 404)", release_advance.AdvanceStopError),
        ("gh: Bad Gateway (HTTP 502)", release_advance.AdvanceProbeError),
    ],
)
def test_live_product_lock_read_stops_when_absent_and_retries_when_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stderr: str, error: type[Exception],
) -> None:
    """Defect class: a GitHub outage halting the release, or a missing product lock retried forever."""
    ports = _live_ports(tmp_path)
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 1, "", stderr),
    )
    with pytest.raises(error):
        ports.product_uv_lock()


def test_resume_adopts_replacement_release_pr_and_stops_when_no_open_pr_exists(tmp_path: Path) -> None:
    """Defect class (#2921): --resume looping on 'release PR changed from #X to #Y' after close + replace on same branch."""
    env = {release_advance.CONFIG_ENV: str(tmp_path / "missing-config.json")}
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    adopt_branch = "release/lu-machinery-0.1.134"
    post_branch = "release/start-0.1.135"
    head_a = REL_134_ADOPT_HEAD
    head_b = "d" * 40

    # 1. Close adopt PR #14041 unmerged -> replace with open #14050 on same branch -> stop -> one --resume continues.
    s1 = tmp_path / "state-replace-adopt"
    p1 = ReplayPorts(task_root=tmp_path / "tasks-replace-adopt", release=rel)
    p1.prs[(PRODUCT_REPO, adopt_branch)] = [_adopt_pr("0.1.134", 14041, head_a)]
    p1.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(head_a)
    p1.comments[(PRODUCT_REPO, 14041)] = [_approved_comment(sha=head_a, task="rev-14041")]
    p1.rollups[(PRODUCT_REPO, 14041)] = _pending_rollup(head_a)
    assert release_advance.advance_release(p1, state_dir=s1, environ=env).status == "waiting"

    p1.prs[(PRODUCT_REPO, adopt_branch)] = [
        _adopt_pr("0.1.134", 14041, head_a, state="CLOSED"),
        _adopt_pr("0.1.134", 14050, head_b, state="OPEN"),
    ]
    p1.qstatus[(PRODUCT_REPO, 14050)] = _qstatus(head_b)
    p1.comments[(PRODUCT_REPO, 14050)] = [_approved_comment(sha=head_b, task="rev-14050")]
    p1.rollups[(PRODUCT_REPO, 14050)] = _green_rollup(head_b)

    r_stopped = release_advance.advance_release(p1, state_dir=s1, environ=env)
    assert (r_stopped.status, r_stopped.step) == ("stopped", "adopt_pr")
    assert "release PR changed from #14041 to #14050" in r_stopped.detail

    r_resumed = release_advance.advance_release(p1, state_dir=s1, environ=env, resume=True)
    assert (r_resumed.status, r_resumed.step) == ("advanced", "adopt_queue")
    assert "#14050" in r_resumed.detail
    saved_state = json.loads((s1 / "state.json").read_text(encoding="utf-8"))
    assert saved_state["releases"]["0.1.134"]["adopt"]["pr"] == 14050
    assert saved_state["releases"]["0.1.134"]["adopt"]["head"] == head_b

    # 2. Proactive --resume right after close + replace (before a halt tick) also updates tracking in one shot.
    s2 = tmp_path / "state-proactive-replace"
    p2 = ReplayPorts(task_root=tmp_path / "tasks-proactive-replace", release=rel)
    p2.prs[(PRODUCT_REPO, adopt_branch)] = [_adopt_pr("0.1.134", 14041, head_a)]
    p2.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(head_a)
    p2.comments[(PRODUCT_REPO, 14041)] = [_approved_comment(sha=head_a, task="rev-14041")]
    p2.rollups[(PRODUCT_REPO, 14041)] = _pending_rollup(head_a)
    assert release_advance.advance_release(p2, state_dir=s2, environ=env).status == "waiting"

    p2.prs[(PRODUCT_REPO, adopt_branch)] = [
        _adopt_pr("0.1.134", 14041, head_a, state="CLOSED"),
        _adopt_pr("0.1.134", 14051, head_b, state="OPEN"),
    ]
    p2.qstatus[(PRODUCT_REPO, 14051)] = _qstatus(head_b)
    p2.comments[(PRODUCT_REPO, 14051)] = [_approved_comment(sha=head_b, task="rev-14051")]
    p2.rollups[(PRODUCT_REPO, 14051)] = _green_rollup(head_b)
    r_proactive = release_advance.advance_release(p2, state_dir=s2, environ=env, resume=True)
    assert (r_proactive.status, r_proactive.step) == ("advanced", "adopt_queue")
    assert "#14051" in r_proactive.detail

    # 3. Post-release replacement PR after adopt is already merged preserves adopt tracking and advances replacement.
    s3 = tmp_path / "state-replace-post"
    p3 = ReplayPorts(task_root=tmp_path / "tasks-replace-post", release=rel)
    p3.prs[(PRODUCT_REPO, adopt_branch)] = [_adopt_pr("0.1.134", 14041, head_a, state="MERGED")]
    p3.prs[(MACHINERY_REPO, post_branch)] = [_post_pr("0.1.134", 200, REL_134_POST_HEAD)]
    p3.qstatus[(MACHINERY_REPO, 200)] = _qstatus(REL_134_POST_HEAD)
    p3.comments[(MACHINERY_REPO, 200)] = [_approved_comment(sha=REL_134_POST_HEAD, task="rev-200")]
    p3.rollups[(MACHINERY_REPO, 200)] = _pending_rollup(REL_134_POST_HEAD)
    assert release_advance.advance_release(p3, state_dir=s3, environ=env).status == "waiting"

    p3.prs[(MACHINERY_REPO, post_branch)] = [
        _post_pr("0.1.134", 200, REL_134_POST_HEAD, state="CLOSED"),
        _post_pr("0.1.134", 205, head_b, state="OPEN"),
    ]
    p3.qstatus[(MACHINERY_REPO, 205)] = _qstatus(head_b)
    p3.comments[(MACHINERY_REPO, 205)] = [_approved_comment(sha=head_b, task="rev-205")]
    p3.rollups[(MACHINERY_REPO, 205)] = _green_rollup(head_b)
    assert release_advance.advance_release(p3, state_dir=s3, environ=env).status == "stopped"
    r_post = release_advance.advance_release(p3, state_dir=s3, environ=env, resume=True)
    assert (r_post.status, r_post.step) == ("advanced", "post_release_queue")
    assert "#205" in r_post.detail

    # 4. AC-02: --resume when NO open release PR exists still stops with a clear reason (both closed-only and absent).
    s4 = tmp_path / "state-no-open-closed"
    p4 = ReplayPorts(task_root=tmp_path / "tasks-no-open-closed", release=rel)
    p4.prs[(PRODUCT_REPO, adopt_branch)] = [_adopt_pr("0.1.134", 14041, head_a, state="CLOSED")]
    r_closed = release_advance.advance_release(p4, state_dir=s4, environ=env)
    assert (r_closed.status, r_closed.step) == ("stopped", "adopt_pr")
    r_closed_resume = release_advance.advance_release(p4, state_dir=s4, environ=env, resume=True)
    assert (r_closed_resume.status, r_closed_resume.step) == ("stopped", "adopt_pr")
    assert "CLOSED without merging" in r_closed_resume.detail

    s5 = tmp_path / "state-no-open-absent"
    p5 = ReplayPorts(task_root=tmp_path / "tasks-no-open-absent", release=rel)
    p5.prs[(PRODUCT_REPO, adopt_branch)] = []
    r_absent = release_advance.advance_release(p5, state_dir=s5, environ=env)
    assert (r_absent.status, r_absent.step) == ("stopped", "adopt_pr")
    r_absent_resume = release_advance.advance_release(p5, state_dir=s5, environ=env, resume=True)
    assert (r_absent_resume.status, r_absent_resume.step) == ("stopped", "adopt_pr")
    assert "no adoption PR found" in r_absent_resume.detail


def test_repeated_identical_stop_after_resume_uses_new_idempotency_key_while_retry_deduplicates(tmp_path: Path) -> None:
    """Defect class (#2922): repeated identical stop after --resume reusing the old Fleet Comms idempotency key."""

    class IdempotentFleetPorts(ReplayPorts):
        """Enforces real Fleet Comms idempotency-key deduplication (not a naive append counter)."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.fail_after_accept = False
            self.by_key: dict[str, str] = {}
            self.delivered: list[tuple[str, str]] = []

        def notify(self, body: str, idempotency_key: str) -> bool:
            if idempotency_key in self.by_key:
                assert self.by_key[idempotency_key] == body, "idempotency_key_reused_with_different_payload"
            else:
                self.by_key[idempotency_key] = body
                self.delivered.append((idempotency_key, body))
            self.events.append(("notify", idempotency_key))
            if self.fail_after_accept:
                raise release_advance.AdvanceProbeError("transient timeout after Fleet Comms persisted message")
            return True

    env = {release_advance.CONFIG_ENV: str(tmp_path / "missing-config.json")}
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    branch = "release/lu-machinery-0.1.134"
    head = REL_134_ADOPT_HEAD
    state_dir = tmp_path / "state-idempotency"
    ports = IdempotentFleetPorts(task_root=tmp_path / "tasks-idempotency", release=rel)
    ports.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, head)]
    ports.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(head)
    ports.comments[(PRODUCT_REPO, 14041)] = [_approved_comment(sha=head, task="rev-ok")]
    ports.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(head)

    # Queue head, then simulate merge-queue ejection -> stop #1 (with simulated transport drop after accept).
    assert (release_advance.advance_release(ports, state_dir=state_dir, environ=env).step) == "adopt_queue"
    ports.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(head, in_queue=False)
    ports.fail_after_accept = True
    r_stop1 = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r_stop1.status, r_stop1.step, r_stop1.notified) == ("stopped", "adopt_merge_queue", False)
    assert len(ports.delivered) == 1

    # Retry the SAME stop without --resume: must reuse the exact same key (generation 0) and deduplicate to 1 delivery.
    ports.fail_after_accept = False
    r_retry = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r_retry.status, r_retry.step, r_retry.notified) == ("stopped", "adopt_merge_queue", True)
    assert len(ports.delivered) == 1
    key_0, body_0 = ports.delivered[0]
    assert key_0 == release_advance._message_idempotency_key("0.1.134", "stopped", body_0, generation=0)

    # Subsequent tick without --resume sends nothing new.
    r_still_stopped = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r_still_stopped.status, r_still_stopped.notified) == ("stopped", False)
    assert len(ports.delivered) == 1

    # Now --resume re-queues the exact same PR and head, and a second ejection triggers the exact same stop message.
    r_requeue = release_advance.advance_release(ports, state_dir=state_dir, environ=env, resume=True)
    assert (r_requeue.status, r_requeue.step) == ("advanced", "adopt_queue")
    ports.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(head, in_queue=False)
    r_stop2 = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r_stop2.status, r_stop2.step, r_stop2.notified) == ("stopped", "adopt_merge_queue", True)

    assert len(ports.delivered) == 2
    key_1, body_1 = ports.delivered[1]
    assert body_1 == body_0
    assert key_1 == release_advance._message_idempotency_key("0.1.134", "stopped", body_1, generation=1)
    assert key_1 != key_0


def test_lock_starvation_and_premature_version_bump_before_adoption_merges(tmp_path: Path) -> None:
    """Defect class: lock starvation and premature version bump before adoption merges."""
    env = {release_advance.CONFIG_ENV: str(tmp_path / "missing-config.json")}
    state_dir = tmp_path / "state"
    task_root = tmp_path / "tasks"
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    adopt_branch = "release/lu-machinery-0.1.134"
    ports = ReplayPorts(task_root=task_root, release=rel, installed="0.1.133")
    ports.prs[(PRODUCT_REPO, adopt_branch)] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    ports.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)
    ports.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(REL_134_ADOPT_HEAD)
    ports.runs[(PRODUCT_REPO, 14041, adopt_branch)] = [
        _write_review_task(
            task_root, task_id="relrev-public-pr14041-2a662543", repository=PRODUCT_REPO,
            pr_number=14041, branch=adopt_branch, head=REL_134_ADOPT_HEAD, status="done",
        )
    ]

    # While release-cut.lock is held, release_advance skips without mutating anything.
    ports.cut_busy = True
    r_busy = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r_busy.status, r_busy.step) == ("busy", "release_cut_lock")
    assert ports.events == []

    # Once release_cut releases release-cut.lock, Stage 1 advances without opening post-release before MERGED.
    ports.cut_busy = False
    assert release_advance.advance_release(ports, state_dir=state_dir, environ=env).step == "adopt_record_review"
    assert release_advance.advance_release(ports, state_dir=state_dir, environ=env).step == "adopt_queue"
    assert release_advance.advance_release(ports, state_dir=state_dir, environ=env).step == "adopt_merge_queue"
    assert all(kind != "start_post_release" for kind, _ in ports.events)

    # Mid-tick merge race (list_prs still shows OPEN while queue_status already reports MERGED): waits cleanly.
    ports.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD, state="MERGED", merged=True)
    r_race = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r_race.status, r_race.step) == ("waiting", "adopt_merged")
    assert all(kind != "start_post_release" for kind, _ in ports.events)

    # Once adoption PR is settled MERGED with verified merge_commit_sha, Stage 2 opens post-release.
    ports.prs[(PRODUCT_REPO, adopt_branch)] = [
        _adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="MERGED", merge_commit_sha=REL_134_ADOPT_MERGE)
    ]
    r_post = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (r_post.status, r_post.step) == ("advanced", "post_release_start")
    assert ("start_post_release", ("claude/claude-opus-5-5", REL_134_ADOPT_MERGE, 14041)) in ports.events


def test_silent_loss_of_product_consumer_pin_update_in_standalone_advance_post_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: silent loss of product-consumer.pin update in standalone advance post-release."""
    import sys

    env = {release_advance.CONFIG_ENV: str(tmp_path / "missing-config.json")}
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    adopt_branch = "release/lu-machinery-0.1.134"
    pin_name = ".github/product-consumer.pin"
    initial_pin = (
        "# General header.\n"
        "#\n"
        "# Pinned 2026-12-16 by release cut v0.1.133 (verified product base for learn-ukrainian/learn-ukrainian.github.io#14037).\n"
        f"commit {'a' * 40}\n"
        "test tests/api/test_installed_monitor_drill_routes.py\n"
    )

    # 1. Fail closed when merged adoption PR omits or drops mergeCommit SHA -> never calls start_post_release.
    p_missing = ReplayPorts(task_root=tmp_path / "tasks-missing", release=rel)
    p_missing.prs[(PRODUCT_REPO, adopt_branch)] = [
        _adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="MERGED", merge_commit_sha=None)
    ]
    r_missing = release_advance.advance_release(p_missing, state_dir=tmp_path / "state-missing", environ=env)
    assert (r_missing.status, r_missing.step, r_missing.notified) == ("stopped", "post_release_start", True)
    assert "merge commit SHA" in r_missing.detail
    assert all(kind != "start_post_release" for kind, _ in p_missing.events)

    # 2. Fail closed when uv.lock at merge_commit_sha does NOT pin the verified release wheel -> never calls start_post_release.
    p_bad_pin = ReplayPorts(task_root=tmp_path / "tasks-bad-pin", release=rel)
    p_bad_pin.prs[(PRODUCT_REPO, adopt_branch)] = [
        _adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="MERGED", merge_commit_sha=REL_134_ADOPT_MERGE)
    ]
    p_bad_pin.product_locks_by_ref[REL_134_ADOPT_MERGE] = _lock_text("0.1.134", wheel="0" * 64)
    r_bad_pin = release_advance.advance_release(p_bad_pin, state_dir=tmp_path / "state-bad-pin", environ=env)
    assert (r_bad_pin.status, r_bad_pin.step, r_bad_pin.notified) == ("stopped", "product_pin", True)
    assert "wheel hash" in r_bad_pin.detail
    assert all(kind != "start_post_release" for kind, _ in p_bad_pin.events)

    # 3. End-to-end: LiveAdvancePorts.list_prs parses mergeCommit.oid, advance verifies uv.lock at that commit,
    #    and hands off to real release_cut.open_post_release updating product-consumer.pin identically to Cut.execute.
    live = _live_ports(tmp_path / "live")
    with monkeypatch.context() as mp:
        mp.setattr(
            subprocess, "run",
            lambda cmd, **_kw: subprocess.CompletedProcess(
                cmd, 0,
                json.dumps([{
                    "number": 14041, "title": "chore(deps): adopt lu-machinery 0.1.134", "state": "MERGED",
                    "isDraft": False, "headRefName": adopt_branch, "headRefOid": REL_134_ADOPT_HEAD,
                    "baseRefName": "main", "isCrossRepository": False, "labels": [], "url": "",
                    "commits": [{"messageBody": "X-Agent: claude/claude-opus-5-5\nX-Verified: cut"}],
                    "mergeCommit": {"oid": REL_134_ADOPT_MERGE},
                }]),
                "",
            ),
        )
        parsed_prs = live.list_prs(PRODUCT_REPO, adopt_branch)
    assert len(parsed_prs) == 1 and parsed_prs[0].merge_commit_sha == REL_134_ADOPT_MERGE

    seed = tmp_path / "machinery-seed"
    seed.mkdir()
    _git(seed, "init", "--quiet", "--initial-branch=main")
    (seed / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [Unreleased]\n\n"
        f"[Unreleased]: https://github.com/{MACHINERY_REPO}/compare/v0.1.133...HEAD\n",
        encoding="utf-8",
    )
    (seed / "pyproject.toml").write_text('[project]\nname = "lu-machinery"\nversion = "0.1.134"\n', encoding="utf-8")
    (seed / "package.json").write_text(
        json.dumps({"name": "lu-machinery-acp", "version": "0.1.134"}, indent=2) + "\n", encoding="utf-8",
    )
    (seed / "package-lock.json").write_text(
        json.dumps({"name": "lu-machinery-acp", "version": "0.1.134", "packages": {"": {"version": "0.1.134"}}}, indent=2) + "\n",
        encoding="utf-8",
    )
    (seed / pin_name).parent.mkdir(parents=True)
    (seed / pin_name).write_text(initial_pin, encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "--quiet", "-m", "v0.1.133 base")
    _git(seed, "tag", "v0.1.133")
    (seed / "README.md").write_text("shipped\n", encoding="utf-8")
    _git(seed, "add", "README.md")
    _git(seed, "commit", "--quiet", "-m", "fix(release): advance post-release pin (#2915)")
    _git(seed, "tag", "-a", "-m", "v0.1.134", "v0.1.134")
    bare = tmp_path / "machinery.git"
    subprocess.run(["git", "clone", "--quiet", "--bare", str(seed), str(bare)], check=True)

    work = tmp_path / "post-work"
    (work / "home").mkdir(parents=True)
    (work / "tmp").mkdir(parents=True)

    def _run_real_open_post_release(x_agent: str, product_commit: str, adopt_pr_num: int) -> None:
        cut = release_cut.Cut(
            work=work, dry_run=False, machinery_remote=str(bare), product_remote="",
            machinery_repo=MACHINERY_REPO, product_repo=PRODUCT_REPO,
            host_python=Path(sys.executable), primary=tmp_path, alert=False,
            x_agent=x_agent, adopt_pr=adopt_pr_num, product_commit=product_commit,
            git_identity=("-c", "user.name=Test", "-c", "user.email=test@example.invalid"),
        )
        tag_sha = _git(seed, "rev-parse", "v0.1.134^{commit}")
        rel_json = json.dumps({
            "tagName": "v0.1.134",
            "isPrerelease": False,
            "isDraft": False,
            "body": (
                f"## Build\n\n- Commit: `{tag_sha}`\n\n## Identity\n\n```text\n"
                f"{REL_134_WHEEL}  lu_machinery-0.1.134-py3-none-any.whl\n"
                f"{REL_134_SDIST}  lu_machinery-0.1.134.tar.gz\n```\n"
            ),
            "assets": [
                {"name": "lu_machinery-0.1.134-py3-none-any.whl", "digest": f"sha256:{REL_134_WHEEL}", "state": "uploaded"},
                {"name": "lu_machinery-0.1.134.tar.gz", "digest": f"sha256:{REL_134_SDIST}", "state": "uploaded"},
                {"name": "SHA256SUMS", "digest": f"sha256:{REL_134_SUMS}", "state": "uploaded"},
            ],
        })
        pr_json = json.dumps([{
            "number": 14041, "title": "chore(deps): adopt lu-machinery 0.1.134", "state": "MERGED",
            "isDraft": False, "headRefName": adopt_branch, "headRefOid": REL_134_ADOPT_HEAD,
            "baseRefName": "main", "isCrossRepository": False,
            "mergeCommit": {"oid": REL_134_ADOPT_MERGE},
        }])
        real_run = cut.run

        def _fake_cut_run(argv: Any, **kw: Any) -> subprocess.CompletedProcess[str]:
            cmd = [str(part) for part in argv]
            if cmd[:3] == ["gh", "release", "view"]:
                return subprocess.CompletedProcess(cmd, 0, rel_json, "")
            if cmd[:3] == ["gh", "pr", "list"]:
                return subprocess.CompletedProcess(cmd, 0, pr_json, "")
            if cmd[:2] == ["gh", "api"] and "contents/uv.lock" in " ".join(cmd):
                return subprocess.CompletedProcess(cmd, 0, _lock_text("0.1.134"), "")
            if "push" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real_run(argv, **kw)

        cut.run = _fake_cut_run  # type: ignore[method-assign]
        cut.release_duplicate_conflicts = lambda *_a: []  # type: ignore[method-assign]
        cut.publisher = lambda *_a: f"https://github.com/{MACHINERY_REPO}/pull/2999\n"  # type: ignore[method-assign]
        cut.last_full_release = lambda _clone, tag: tag  # type: ignore[method-assign]
        monkeypatch.setattr(cut, "_dispatch_cut_pr_review", lambda **_k: None)
        assert release_cut.open_post_release(cut) == 0

    monkeypatch.setattr(release_cut, "utc_date", lambda: "2026-12-18")
    p_ok = ReplayPorts(task_root=tmp_path / "tasks-ok", release=rel)
    p_ok.prs[(PRODUCT_REPO, adopt_branch)] = parsed_prs
    p_ok.product_locks_by_ref[REL_134_ADOPT_MERGE] = _lock_text("0.1.134")
    p_ok.on_start_post_release = _run_real_open_post_release

    r_ok = release_advance.advance_release(p_ok, state_dir=tmp_path / "state-ok", environ=env)
    assert (r_ok.status, r_ok.step) == ("advanced", "post_release_start")
    expected_pin = release_cut.update_product_consumer_pin(
        initial_pin,
        product_commit=REL_134_ADOPT_MERGE,
        date="2026-12-18",
        version="0.1.134",
        product_repo=PRODUCT_REPO,
        adopt_pr=14041,
        commit_kind="merged_adoption",
    )
    assert (work / "machinery" / pin_name).read_text(encoding="utf-8") == expected_pin
    changed_files = _git(work / "machinery", "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD").splitlines()
    assert pin_name in changed_files


def test_source_transition_advance_invokes_same_source_post_release_not_stale_installed_wheel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: source or newer-venv advance launching stale installed runtime that rejects --product-commit/--adopt-pr."""
    import sys

    import lu_machinery

    stale_runtime = tmp_path / "stale-installed-venv/bin/python"
    stale_runtime.parent.mkdir(parents=True)
    stale_runtime.write_text(
        "#!/bin/sh\n"
        'printf "unrecognized arguments: --product-commit --adopt-pr\\n" >&2\n'
        "exit 2\n",
        encoding="utf-8",
    )
    stale_runtime.chmod(0o755)
    ports = release_advance.LiveAdvancePorts(
        machinery_repo=MACHINERY_REPO,
        product_repo=PRODUCT_REPO,
        machinery_checkout=tmp_path,
        primary=tmp_path,
        runtime_python=stale_runtime,
        task_root=tmp_path / "tasks",
        alert=False,
    )

    # 1. Source checkout (outside site-packages): launches matching source package via -P -s + PYTHONPATH,
    #    working identically whether pytest itself runs from source or an installed wheel.
    source_root = tmp_path / "source-checkout"
    fake_pkg_init = source_root / "lu_machinery" / "__init__.py"
    fake_pkg_init.parent.mkdir(parents=True)
    fake_pkg_init.write_text("", encoding="utf-8")
    seen_source: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run_source(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_source.append((cmd, kwargs.get("env")))
        assert cmd[0] != str(stale_runtime), "source advance must not invoke stale installed runtime_python"
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with monkeypatch.context() as mp:
        mp.setattr(lu_machinery, "__file__", str(fake_pkg_init))
        mp.setattr(subprocess, "run", fake_run_source)
        ports.start_post_release("claude/claude-opus-5-5", product_commit=REL_134_ADOPT_MERGE, adopt_pr=14041)
    assert len(seen_source) == 1
    cmd_src, env_src = seen_source[0]
    assert cmd_src == [
        str(Path(sys.executable).absolute()), "-P", "-s", "-m", "lu_machinery.release_cut",
        "post-release", "--x-agent", "claude/claude-opus-5-5",
        "--product-commit", REL_134_ADOPT_MERGE, "--adopt-pr", "14041", "--no-alert",
    ]
    assert env_src is not None and env_src["PYTHONPATH"] == str(source_root.resolve())

    # 2. Newer installed wheel venv (package_root is None): invokes that running interpreter, never stale_runtime.
    newer_venv_py = tmp_path / "newer-venv/bin/python"
    seen_venv: list[tuple[list[str], dict[str, str] | None]] = []

    def fake_run_venv(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_venv.append((cmd, kwargs.get("env")))
        assert cmd[0] != str(stale_runtime), "installed advance must use its own interpreter, not stale runtime_python"
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with monkeypatch.context() as mp:
        mp.setattr(
            release_cut, "_running_module_base",
            lambda module: ([newer_venv_py, "-I", "-m", module], None),
        )
        mp.setattr(subprocess, "run", fake_run_venv)
        ports.start_post_release("claude/claude-opus-5-5", product_commit=REL_134_ADOPT_MERGE, adopt_pr=14041)
    assert len(seen_venv) == 1
    cmd_venv, env_venv = seen_venv[0]
    assert cmd_venv == [
        str(newer_venv_py), "-I", "-m", "lu_machinery.release_cut",
        "post-release", "--x-agent", "claude/claude-opus-5-5",
        "--product-commit", REL_134_ADOPT_MERGE, "--adopt-pr", "14041", "--no-alert",
    ]
    assert env_venv is None


def test_promoted_recovery_advance_runs_on_host_runtime_not_candidate_accept_venv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: recovery advance emitted by Cut.clean_up running in work/accept candidate venv and exiting idle/already_installed."""
    import re
    import shlex

    host_runtime = tmp_path / "host-runtime/bin/python"
    accept_venv = tmp_path / "work/accept/bin/python"
    cut = release_cut.Cut(
        work=tmp_path / "work", dry_run=False, machinery_remote="", product_remote="",
        machinery_repo=MACHINERY_REPO, product_repo=PRODUCT_REPO,
        host_python=host_runtime, runtime_python=host_runtime, primary=tmp_path,
        alert=False, x_agent="claude/claude-opus-5-5", version="0.1.134",
        publisher_python=accept_venv,
    )
    monkeypatch.setattr(cut, "remote_state", lambda: (True, "released", [14041]))
    notice = cut.clean_up("mark adopt PR ready")
    cmd_match = re.search(r"\benv\s+.*?-m\s+lu_machinery\.release_cut\s+advance(?:\s+--[a-z-]+(?:\s+\S+)?)*", notice)
    assert cmd_match is not None, f"no advance recovery command in {notice!r}"
    tokens = shlex.split(cmd_match.group(0))
    interpreter = tokens[tokens.index("-I") - 1]
    assert interpreter == str(host_runtime.absolute())
    assert interpreter != str(accept_venv.absolute())


def test_live_ports_record_verdict_uses_git_checkout_when_primary_is_non_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: non-repo primary directory breaking record_cf_verdict in LiveAdvancePorts."""
    non_repo_primary = tmp_path / "state-dir"
    non_repo_primary.mkdir()
    product_checkout = tmp_path / "product-checkout"
    product_checkout.mkdir()
    _git(product_checkout, "init", "--quiet", "--initial-branch=main")
    machinery_checkout = tmp_path / "machinery-checkout"
    machinery_checkout.mkdir()
    _git(machinery_checkout, "init", "--quiet", "--initial-branch=main")
    task_root = tmp_path / "tasks"
    adopt_run = _write_review_task(
        task_root, task_id="rev-adopt", repository=PRODUCT_REPO,
        pr_number=14041, branch="release/lu-machinery-0.1.134", head=REL_134_ADOPT_HEAD, status="done",
    )
    post_run = _write_review_task(
        task_root, task_id="rev-post", repository=MACHINERY_REPO,
        pr_number=2904, branch="release/start-0.1.135", head=REL_134_POST_HEAD, status="done",
    )
    ports = release_advance.LiveAdvancePorts(
        machinery_repo=MACHINERY_REPO,
        product_repo=PRODUCT_REPO,
        machinery_checkout=machinery_checkout,
        product_checkout=product_checkout,
        primary=non_repo_primary,
        runtime_python=tmp_path / "venv/bin/python",
        task_root=task_root,
        alert=False,
    )
    cwds: list[Path | None] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        cwds.append(kwargs.get("cwd"))
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"verdict": "APPROVED"}), "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    ports.record_verdict(
        adopt_run.task_id, adopt_run.record["run_nonce"], 14041, PRODUCT_REPO,
        REL_134_ADOPT_HEAD, "release/lu-machinery-0.1.134", adopt_run.record["result_sha256"],
    )
    ports.record_verdict(
        post_run.task_id, post_run.record["run_nonce"], 2904, MACHINERY_REPO,
        REL_134_POST_HEAD, "release/start-0.1.135", post_run.record["result_sha256"],
    )
    assert cwds == [product_checkout, machinery_checkout]


def _rollout_config_payload(*, enabled: bool = True) -> dict[str, Any]:
    """Generic, OPSEC-clean rollout target config using role names only."""
    return {
        "enabled": True,
        "rollout": {
            "enabled": enabled,
            "canary": {
                "name": "canary",
                "install_command": ["/usr/bin/env", "true", "install-canary", "{version}", "{wheel_sha256}"],
                "health_command": ["/usr/bin/env", "true", "health-canary"],
                "version_command": ["/usr/bin/env", "true", "version-canary"],
                "rollback_command": ["/usr/bin/env", "true", "rollback-canary", "{previous_version}"],
            },
            "main": {
                "name": "primary",
                "install_command": ["/usr/bin/env", "true", "install-main", "{version}", "{wheel_sha256}"],
                "health_command": ["/usr/bin/env", "true", "health-main"],
                "version_command": ["/usr/bin/env", "true", "version-main"],
                "rollback_command": ["/usr/bin/env", "true", "rollback-main", "{previous_version}"],
            },
        },
    }


class RolloutReplayPorts(ReplayPorts):
    """ReplayPorts extended with controllable canary/main rollout and scheduled-window hooks."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.prev_version: str | None = self.installed
        self.fail_install_stages: set[str] = set()
        self.verify_overrides: dict[str, release_advance.TargetHealthResult] = {}
        self.fail_rollback_stages: set[str] = set()
        self.candidate: release_advance.ScheduledCutCandidate | None = None
        self.fail_scheduled_cut: str | None = None
        self.scheduled_cut_error: release_advance.AdvanceError | None = None
        self.scheduled_cut_skip: str | None = None
        # Like LiveAdvancePorts: main is the runtime advance runs from, so installing or restoring main
        # changes installed_version() and previous_verified_version().
        self.main_is_runtime = False
        self.kill_after_install: str | None = None

    def previous_verified_version(self) -> str | None:
        return self.installed if self.main_is_runtime else self.prev_version

    def install_target(
        self, stage: str, digests: release_advance.ReleaseDigests, *, previous_version: str,
    ) -> None:
        self.events.append(("install_target", (stage, digests.version, previous_version)))
        if stage in self.fail_install_stages:
            raise release_advance.AdvanceStopError(f"{stage}_install", f"simulated {stage} install error")
        if stage == "main" and self.main_is_runtime:
            self.installed = digests.version
        if stage == self.kill_after_install:
            raise _ProcessKilled(stage)

    def verify_target(self, stage: str, expected_version: str) -> release_advance.TargetHealthResult:
        self.events.append(("verify_target", (stage, expected_version)))
        if stage in self.verify_overrides:
            return self.verify_overrides[stage]
        return release_advance.TargetHealthResult(
            healthy=True, observed_version=expected_version, detail=f"{stage} healthy on {expected_version}",
        )

    def rollback_target(
        self, stage: str, previous_version: str, *, failed_version: str,
    ) -> release_advance.TargetHealthResult:
        self.events.append(("rollback_target", (stage, previous_version, failed_version)))
        if stage in self.fail_rollback_stages:
            return release_advance.TargetHealthResult(
                healthy=False, observed_version=failed_version, detail=f"simulated {stage} rollback error",
            )
        if stage == "main" and self.main_is_runtime:
            self.installed = previous_version
        return release_advance.TargetHealthResult(
            healthy=True, observed_version=previous_version, detail=f"{stage} restored to {previous_version}",
        )

    def scheduled_cut_candidate(self) -> release_advance.ScheduledCutCandidate:
        assert self.candidate is not None
        return self.candidate

    def start_scheduled_cut(self, x_agent: str, *, window_slot: str) -> str | None:
        self.events.append(("start_scheduled_cut", (x_agent, window_slot)))
        if self.fail_scheduled_cut is not None:
            raise release_advance.AdvanceStopError("scheduled_cut_start", self.fail_scheduled_cut)
        if self.scheduled_cut_error is not None:
            raise self.scheduled_cut_error
        return self.scheduled_cut_skip


class _ProcessKilled(BaseException):
    """Stands in for the advance process being killed between two rollout steps."""


def _sample_candidate(
    *,
    changed_paths: tuple[str, ...],
    runs: tuple[dict[str, object], ...],
    titles: tuple[str, ...] = ("feat(release): runtime improvement (#3012)",),
) -> release_advance.ScheduledCutCandidate:
    head = "e" * 40
    return release_advance.ScheduledCutCandidate(
        head=head,
        last_tag="v0.1.134",
        last_tag_commit=REL_134_COMMIT,
        baseline="v0.1.134",
        titles=titles,
        changed_paths=changed_paths,
        versions={
            "pyproject.toml": "0.1.135",
            "package.json": "0.1.135",
            "package-lock.json": "0.1.135",
            'package-lock.json packages[""]': "0.1.135",
        },
        tags=("v0.1.133", "v0.1.134"),
        runs=runs,
        changelog="# Changelog\n\n## [Unreleased]\n\n<a id=\"v0.1.134\"></a>\n## [0.1.134] - 2026-12-18\n",
    )


def test_scheduled_window_orchestration_skips_doc_only_waits_pending_halts_red_and_starts_once_when_eligible(
    tmp_path: Path,
) -> None:
    """Defect class (#3012 AC-01): scheduled advance cutting on doc-only/pending/red CI, spamming notices, or double-cutting in one window."""
    import datetime as dt

    cfg = tmp_path / "release_advance.json"
    cfg.write_text(
        json.dumps({"enabled": True, "scheduled_cut": True, "x_agent": "claude/claude-opus-5-5"}),
        encoding="utf-8",
    )
    env = {release_advance.CONFIG_ENV: str(cfg)}
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    head = "e" * 40
    green = ({"headSha": head, "event": "push", "status": "completed", "conclusion": "success", "databaseId": 50},)
    pending = ({"headSha": head, "event": "push", "status": "in_progress", "conclusion": "", "databaseId": 51},)
    red = ({"headSha": head, "event": "push", "status": "completed", "conclusion": "failure", "databaseId": 52},)

    # 1. Outside window (retired 06:00 UTC) -> idle/already_installed, zero cuts, zero notices.
    p_out = RolloutReplayPorts(task_root=tmp_path / "t-out", release=rel, installed="0.1.134")
    p_out.candidate = _sample_candidate(changed_paths=("lu_machinery/release_advance.py",), runs=green)
    r_out = release_advance.advance_release(
        p_out, state_dir=tmp_path / "s-out", environ=env, now=dt.datetime(2026, 12, 19, 6, 0, tzinfo=dt.UTC),
    )
    assert (r_out.status, r_out.step, r_out.notified) == ("idle", "already_installed", False)
    assert p_out.events == [] and p_out.messages == []

    # 2. Inside 04:00 UTC window with doc-only changes -> skips silently, zero cuts, zero notices.
    p_doc = RolloutReplayPorts(task_root=tmp_path / "t-doc", release=rel, installed="0.1.134")
    p_doc.candidate = _sample_candidate(changed_paths=("docs/release.md",), runs=green)
    r_doc = release_advance.advance_release(
        p_doc, state_dir=tmp_path / "s-doc", environ=env, now=dt.datetime(2026, 12, 19, 4, 5, tzinfo=dt.UTC),
    )
    assert (r_doc.status, r_doc.step, r_doc.notified) == ("idle", "window_no_runtime_changes", False)
    assert p_doc.events == [] and p_doc.messages == []

    # 3. Inside 17:00 UTC window: pending CI waits without cutting, then green CI triggers cut ONCE.
    s_win = tmp_path / "s-win"
    p_win = RolloutReplayPorts(task_root=tmp_path / "t-win", release=rel, installed="0.1.134")
    p_win.candidate = _sample_candidate(changed_paths=("lu_machinery/release_advance.py",), runs=pending)
    r_wait = release_advance.advance_release(
        p_win, state_dir=s_win, environ=env, now=dt.datetime(2026, 12, 19, 17, 5, tzinfo=dt.UTC),
    )
    assert (r_wait.status, r_wait.step, r_wait.notified) == ("waiting", "window_ci_pending", False)
    assert p_win.events == [] and p_win.messages == []

    p_win.candidate = _sample_candidate(changed_paths=("lu_machinery/release_advance.py",), runs=green)
    r_cut = release_advance.advance_release(
        p_win, state_dir=s_win, environ=env, now=dt.datetime(2026, 12, 19, 17, 10, tzinfo=dt.UTC),
    )
    assert (r_cut.status, r_cut.step, r_cut.notified) == ("advanced", "scheduled_cut_start", False)
    assert p_win.events == [("start_scheduled_cut", ("claude/claude-opus-5-5", "2026-12-19T17:00Z"))]
    assert p_win.messages == []

    # Repeat tick in same 17:00 UTC window never launches a second cut.
    r_dup = release_advance.advance_release(
        p_win, state_dir=s_win, environ=env, now=dt.datetime(2026, 12, 19, 17, 15, tzinfo=dt.UTC),
    )
    assert (r_dup.status, r_dup.step) == ("idle", "window_already_handled")
    assert len(p_win.events) == 1

    # 4. Inside 04:00 UTC window with red main CI -> never cuts, halts window, alerts claude-cto ONCE.
    s_red = tmp_path / "s-red"
    p_red = RolloutReplayPorts(task_root=tmp_path / "t-red", release=rel, installed="0.1.134")
    p_red.candidate = _sample_candidate(changed_paths=("lu_machinery/release_advance.py",), runs=red)
    r_red = release_advance.advance_release(
        p_red, state_dir=s_red, environ=env, now=dt.datetime(2026, 12, 19, 4, 5, tzinfo=dt.UTC),
    )
    assert (r_red.status, r_red.step, r_red.notified) == ("stopped", "scheduled_cut_gate", True)
    assert all(kind != "start_scheduled_cut" for kind, _ in p_red.events)
    assert len(p_red.messages) == 1
    assert "step: scheduled_cut_gate" in p_red.messages[0][1]
    r_red_again = release_advance.advance_release(
        p_red, state_dir=s_red, environ=env, now=dt.datetime(2026, 12, 19, 4, 10, tzinfo=dt.UTC),
    )
    assert (r_red_again.status, r_red_again.notified) == ("stopped", False)
    assert len(p_red.messages) == 1


def test_canary_first_rollout_verifies_canary_before_main_and_sends_one_concise_success_notice(
    tmp_path: Path,
) -> None:
    """Defect class (#3012 AC-03): promoting main before canary verification or emitting noisy intermediate chatter."""
    cfg = tmp_path / "release_advance.json"
    cfg.write_text(json.dumps(_rollout_config_payload(enabled=True)), encoding="utf-8")
    env = {release_advance.CONFIG_ENV: str(cfg)}
    state_dir = tmp_path / "state-rollout-ok"
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    ports = RolloutReplayPorts(task_root=tmp_path / "tasks-rollout-ok", release=rel, installed="0.1.133")
    ports.prs[(PRODUCT_REPO, "release/lu-machinery-0.1.134")] = [
        _adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="MERGED")
    ]
    ports.prs[(MACHINERY_REPO, "release/start-0.1.135")] = [
        _post_pr("0.1.134", 2904, REL_134_POST_HEAD, state="MERGED")
    ]

    report = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (report.status, report.step, report.notified) == ("ready", "rollout_complete", True)
    assert ports.events == [
        ("install_target", ("canary", "0.1.134", "0.1.133")),
        ("verify_target", ("canary", "0.1.134")),
        ("install_target", ("main", "0.1.134", "0.1.133")),
        ("verify_target", ("main", "0.1.134")),
        ("notify", ports.messages[0][0]),
    ]
    # Exactly one concise summary success notice; no intermediate chatter.
    assert len(ports.messages) == 1
    body = ports.messages[0][1]
    assert "rollout complete for lu-machinery 0.1.134 (from 0.1.133)" in body
    assert "canary verified (0.1.134), main verified (0.1.134)" in body
    assert REL_134_WHEEL in body

    # Repeated tick does nothing and sends no second notice.
    again = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (again.status, again.step, again.notified) == ("idle", "already_rolled_out", False)
    assert len(ports.messages) == 1


@pytest.mark.parametrize(
    ("mode", "expected_step"),
    [
        ("install_error", "canary_install"),
        ("health_fail", "canary_verify"),
        ("version_mismatch", "canary_verify"),
    ],
)
def test_canary_health_or_version_failure_rolls_back_canary_never_touches_main_and_alerts_cto(
    tmp_path: Path, mode: str, expected_step: str,
) -> None:
    """Defect class (#3012 AC-03): promoting to main after canary failure, skipping canary rollback, or omitting rollback status in CTO alert."""
    cfg = tmp_path / "release_advance.json"
    cfg.write_text(json.dumps(_rollout_config_payload(enabled=True)), encoding="utf-8")
    env = {release_advance.CONFIG_ENV: str(cfg)}
    state_dir = tmp_path / f"state-canary-{mode}"
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    ports = RolloutReplayPorts(task_root=tmp_path / f"tasks-canary-{mode}", release=rel, installed="0.1.133")
    ports.prs[(PRODUCT_REPO, "release/lu-machinery-0.1.134")] = [
        _adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="MERGED")
    ]
    ports.prs[(MACHINERY_REPO, "release/start-0.1.135")] = [
        _post_pr("0.1.134", 2904, REL_134_POST_HEAD, state="MERGED")
    ]
    if mode == "install_error":
        ports.fail_install_stages.add("canary")
    elif mode == "health_fail":
        ports.verify_overrides["canary"] = release_advance.TargetHealthResult(
            healthy=False, observed_version="0.1.134", detail="canary service unhealthy",
        )
    elif mode == "version_mismatch":
        ports.verify_overrides["canary"] = release_advance.TargetHealthResult(
            healthy=True, observed_version="0.1.133", detail="stale runtime version",
        )

    report = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (report.status, report.step, report.notified) == ("stopped", expected_step, True)
    assert report.rollback_status is not None and "succeeded to 0.1.133" in report.rollback_status
    # Main target must NEVER be installed or verified when canary fails.
    assert all(
        not (kind in ("install_target", "verify_target", "rollback_target") and payload[0] == "main")
        for kind, payload in ports.events
    )
    assert ("rollback_target", ("canary", "0.1.133", "0.1.134")) in ports.events
    assert len(ports.messages) == 1
    alert_body = ports.messages[0][1]
    assert f"step: {expected_step}" in alert_body
    assert "rollback: succeeded to 0.1.133" in alert_body
    assert "canary=restored(0.1.133)" in alert_body


@pytest.mark.parametrize(
    ("mode", "expected_step", "rollback_fails"),
    [
        ("install_error", "main_install", False),
        ("health_fail", "main_verify", False),
        ("version_mismatch", "main_verify", False),
        ("health_fail", "main_verify", True),
    ],
)
def test_main_stage_failure_rolls_back_main_and_canary_and_alerts_cto_with_rollback_status(
    tmp_path: Path, mode: str, expected_step: str, rollback_fails: bool,
) -> None:
    """Defect class (#3012 AC-03): failing to roll back both main and canary on main-stage failure, or hiding rollback failure from claude-cto."""
    cfg = tmp_path / "release_advance.json"
    cfg.write_text(json.dumps(_rollout_config_payload(enabled=True)), encoding="utf-8")
    env = {release_advance.CONFIG_ENV: str(cfg)}
    state_dir = tmp_path / f"state-main-{mode}-{rollback_fails}"
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    ports = RolloutReplayPorts(
        task_root=tmp_path / f"tasks-main-{mode}-{rollback_fails}", release=rel, installed="0.1.133",
    )
    ports.prs[(PRODUCT_REPO, "release/lu-machinery-0.1.134")] = [
        _adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="MERGED")
    ]
    ports.prs[(MACHINERY_REPO, "release/start-0.1.135")] = [
        _post_pr("0.1.134", 2904, REL_134_POST_HEAD, state="MERGED")
    ]
    if mode == "install_error":
        ports.fail_install_stages.add("main")
    elif mode == "health_fail":
        ports.verify_overrides["main"] = release_advance.TargetHealthResult(
            healthy=False, observed_version="0.1.134", detail="primary API probe failed",
        )
    elif mode == "version_mismatch":
        ports.verify_overrides["main"] = release_advance.TargetHealthResult(
            healthy=True, observed_version="0.1.133", detail="primary still running 0.1.133",
        )
    if rollback_fails:
        ports.fail_rollback_stages.add("main")

    report = release_advance.advance_release(ports, state_dir=state_dir, environ=env)
    assert (report.status, report.step, report.notified) == ("stopped", expected_step, True)
    # Canary ran and verified BEFORE main; after main failed, BOTH main and canary were rolled back.
    rollbacks = [payload for kind, payload in ports.events if kind == "rollback_target"]
    assert rollbacks == [
        ("main", "0.1.133", "0.1.134"),
        ("canary", "0.1.133", "0.1.134"),
    ]
    assert len(ports.messages) == 1
    alert_body = ports.messages[0][1]
    assert f"step: {expected_step}" in alert_body
    if rollback_fails:
        assert "rollback: FAILED restoring 0.1.133" in alert_body
        assert "main=FAILED" in alert_body
        assert "canary=restored(0.1.133)" in alert_body
    else:
        assert "rollback: succeeded to 0.1.133" in alert_body
        assert "main=restored(0.1.133); canary=restored(0.1.133)" in alert_body


def test_rollout_config_validation_and_live_ports_target_execution_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3012 AC-03): malformed rollout config silently accepted or LiveAdvancePorts mis-rendering argv / skipping version validation."""
    cfg = tmp_path / "release_advance.json"
    env = {release_advance.CONFIG_ENV: str(cfg)}

    # 1. rollout.enabled=True without canary or without main fails closed.
    bad_no_canary = _rollout_config_payload(enabled=True)
    bad_no_canary["rollout"].pop("canary")
    cfg.write_text(json.dumps(bad_no_canary), encoding="utf-8")
    with pytest.raises(release_advance.AdvanceConfigError, match="requires both 'canary' and 'main'"):
        release_advance.load_settings(env)

    # 2. Unknown placeholder fails closed.
    bad_placeholder = _rollout_config_payload(enabled=True)
    bad_placeholder["rollout"]["canary"]["install_command"] = ["/usr/bin/env", "{unknown_var}"]
    cfg.write_text(json.dumps(bad_placeholder), encoding="utf-8")
    with pytest.raises(release_advance.AdvanceConfigError, match="unknown placeholder"):
        release_advance.load_settings(env)

    # 3. Valid config loads and LiveAdvancePorts renders placeholders cleanly and checks live health + version.
    cfg.write_text(json.dumps(_rollout_config_payload(enabled=True)), encoding="utf-8")
    settings = release_advance.load_settings(env)
    assert settings.rollout.enabled is True
    assert settings.rollout.canary is not None and settings.rollout.main is not None

    ports = release_advance.LiveAdvancePorts(
        machinery_repo=MACHINERY_REPO, product_repo=PRODUCT_REPO,
        machinery_checkout=tmp_path, primary=tmp_path,
        runtime_python=tmp_path / "venv/bin/python", task_root=tmp_path / "tasks",
        alert=False, rollout_config=settings.rollout,
    )
    seen_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(cmd)
        if "version-canary" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "0.1.134\n", "")
        if "version-main" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "0.1.133\n", "")
        return subprocess.CompletedProcess(cmd, 0, "ok\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    digests = release_advance.ReleaseDigests(
        version="0.1.134", commit_sha=REL_134_COMMIT,
        wheel_sha256=REL_134_WHEEL, sdist_sha256=REL_134_SDIST, sums_sha256=REL_134_SUMS,
    )
    ports.install_target("canary", digests, previous_version="0.1.133")
    assert seen_cmds[-1] == ["/usr/bin/env", "true", "install-canary", "0.1.134", REL_134_WHEEL]
    canary_res = ports.verify_target("canary", "0.1.134")
    assert canary_res.healthy is True and canary_res.observed_version == "0.1.134"
    main_res = ports.verify_target("main", "0.1.134")
    assert main_res.healthy is True and main_res.observed_version == "0.1.133"
    rb_res = ports.rollback_target("main", "0.1.133", failed_version="0.1.134")
    assert rb_res.healthy is True and rb_res.observed_version == "0.1.133"
    assert ["/usr/bin/env", "true", "rollback-main", "0.1.133"] in seen_cmds


def _merged_rollout_ports(tmp_path: Path, name: str) -> RolloutReplayPorts:
    """Release 0.1.134 with both release PRs merged, main still on 0.1.133 and main as the advance runtime."""
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    ports = RolloutReplayPorts(task_root=tmp_path / f"tasks-{name}", release=rel, installed="0.1.133")
    ports.prs[(PRODUCT_REPO, "release/lu-machinery-0.1.134")] = [
        _adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="MERGED")
    ]
    ports.prs[(MACHINERY_REPO, "release/start-0.1.135")] = [
        _post_pr("0.1.134", 2904, REL_134_POST_HEAD, state="MERGED")
    ]
    ports.main_is_runtime = True
    ports.candidate = _sample_candidate(
        changed_paths=("lu_machinery/release_advance.py",),
        runs=({"headSha": "e" * 40, "event": "push", "status": "completed", "conclusion": "success", "databaseId": 50},),
    )
    return ports


def test_rollout_stopped_after_main_install_is_settled_before_already_installed_or_a_window_cut(
    tmp_path: Path,
) -> None:
    """Defect class (#3012 AC-03, review F1): once main runs the new version, a later tick treats a failed-and-not-rolled-back, interrupted or un-notified rollout as installed, drops the rollback, alert or notice, and lets a window cut on top of it."""
    import datetime as dt

    payload = _rollout_config_payload(enabled=True)
    payload.update({"scheduled_cut": True, "x_agent": "claude/claude-opus-5-5"})
    cfg = tmp_path / "release_advance.json"
    cfg.write_text(json.dumps(payload), encoding="utf-8")
    env = {release_advance.CONFIG_ENV: str(cfg)}
    before_window = dt.datetime(2026, 12, 19, 3, 0, tzinfo=dt.UTC)
    in_window = dt.datetime(2026, 12, 19, 4, 5, tzinfo=dt.UTC)

    # 1. Main fails verification and its rollback fails: main stays on 0.1.134. Later ticks report the
    #    halt, never "already installed", and the 04:00 window does not cut 0.1.135 on top of it.
    failed = _merged_rollout_ports(tmp_path, "failed")
    failed.verify_overrides["main"] = release_advance.TargetHealthResult(
        healthy=False, observed_version="0.1.134", detail="primary API probe failed",
    )
    failed.fail_rollback_stages.add("main")
    state_failed = tmp_path / "state-failed"
    first = release_advance.advance_release(failed, state_dir=state_failed, environ=env, now=before_window)
    assert (first.status, first.step, first.notified) == ("stopped", "main_verify", True)
    assert failed.installed == "0.1.134"
    later = release_advance.advance_release(failed, state_dir=state_failed, environ=env, now=in_window)
    assert (later.status, later.step) == ("stopped", "main_verify")
    assert later.rollback_status is not None and later.rollback_status.startswith("FAILED restoring 0.1.133")
    assert all(kind != "start_scheduled_cut" for kind, _ in failed.events)
    assert len(failed.messages) == 1

    # 2. The process dies after installing main and before verifying it. The next tick resumes from the
    #    recorded previous release (installed_version() already reads 0.1.134), verifies, notifies once.
    killed = _merged_rollout_ports(tmp_path, "killed")
    killed.kill_after_install = "main"
    state_killed = tmp_path / "state-killed"
    with pytest.raises(_ProcessKilled):
        release_advance.advance_release(killed, state_dir=state_killed, environ=env, now=before_window)
    assert killed.installed == "0.1.134" and killed.previous_verified_version() == "0.1.134"
    killed.kill_after_install = None
    killed.events.clear()
    resumed = release_advance.advance_release(killed, state_dir=state_killed, environ=env, now=in_window)
    assert (resumed.status, resumed.step, resumed.notified) == ("ready", "rollout_complete", True)
    assert [event for event in killed.events if event[0] != "notify"] == [
        ("install_target", ("canary", "0.1.134", "0.1.133")),
        ("verify_target", ("canary", "0.1.134")),
        ("install_target", ("main", "0.1.134", "0.1.133")),
        ("verify_target", ("main", "0.1.134")),
    ]
    assert len(killed.messages) == 1 and "(from 0.1.133)" in killed.messages[0][1]
    # Settled: the same window may now cut the next release.
    settled = release_advance.advance_release(killed, state_dir=state_killed, environ=env, now=in_window)
    assert (settled.status, settled.step) == ("advanced", "scheduled_cut_start")

    # 3. Both stages verify but the success notice cannot be published. The next tick only retries the
    #    notice: no target is touched again and the window does not cut first.
    unsent = _merged_rollout_ports(tmp_path, "unsent")
    unsent.fail_notify = True
    state_unsent = tmp_path / "state-unsent"
    with pytest.raises(release_advance.AdvanceProbeError):
        release_advance.advance_release(unsent, state_dir=state_unsent, environ=env, now=before_window)
    assert unsent.installed == "0.1.134" and unsent.messages == []
    unsent.fail_notify = False
    unsent.events.clear()
    retried = release_advance.advance_release(unsent, state_dir=state_unsent, environ=env, now=in_window)
    assert (retried.status, retried.step, retried.notified) == ("ready", "rollout_complete", True)
    assert [kind for kind, _ in unsent.events] == ["notify"]
    assert len(unsent.messages) == 1 and "rollout complete for lu-machinery 0.1.134 (from 0.1.133)" in unsent.messages[0][1]


def test_failed_scheduled_cut_names_its_step_and_every_failed_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3170): the state, alert or report of a failed cut losing the failed step, a test name or the exit code."""
    import datetime as dt

    from lu_machinery.ci.junit_results import SUMMARY_ROW_CAP

    nodes = [
        f"tests/test_ignored_task_output.py::test_10303_abandon_preserves_present_hidden_tracked_bytes[True-case-{n:02d}]"
        for n in range(SUMMARY_ROW_CAP)
    ]
    cause = f"product tests the release changes: {len(nodes)} product test node(s) failed: {', '.join(nodes)}"
    output = (
        "[00:00] work directory /w\n" + "[00:41] an early step passed\n" * 400
        + f"[41:07] FAILED at {cause}\n[41:08] alert suppressed (--no-alert): release-cut FAILED (cut) at {cause}\n"
    )
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 1, output, "late warning\n" * 1000),
    )
    with pytest.raises(release_advance.AdvanceStopError) as stop:
        _live_ports(tmp_path).start_scheduled_cut("claude/claude-opus-5-5", window_slot="2026-12-19T05:00Z")

    cfg = tmp_path / "release_advance.json"
    cfg.write_text(
        json.dumps({
            "scheduled_cut": True, "x_agent": "claude/claude-opus-5-5",
            "windows_utc": ["05:00"], "window_grace_minutes": 60,
        }),
        encoding="utf-8",
    )
    ports = RolloutReplayPorts(
        task_root=tmp_path / "t",
        release=_make_release(
            "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
        ),
        installed="0.1.134",
    )
    ports.candidate = _sample_candidate(
        changed_paths=("lu_machinery/release_advance.py",),
        runs=({"headSha": "e" * 40, "event": "push", "status": "completed", "conclusion": "success", "databaseId": 50},),
    )
    ports.fail_scheduled_cut = stop.value.reason
    report = release_advance.advance_release(
        ports, state_dir=tmp_path / "s", environ={release_advance.CONFIG_ENV: str(cfg)},
        now=dt.datetime(2026, 12, 19, 5, 10, tzinfo=dt.UTC),
    )
    record = json.loads((tmp_path / "s/state.json").read_text(encoding="utf-8"))["windows"]["2026-12-19T05:00Z"]
    for text in (record["reason"], ports.messages[0][1], report.detail):
        assert "exited 1 in window 2026-12-19T05:00Z" in text
        assert text.count(f"FAILED at {cause}") == 1
        assert "work directory /w" not in text and "late warning" not in text


def test_cut_that_dies_without_a_stop_record_reports_the_end_of_its_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3170): a crashed cut, which prints no stop record, reported by its first lines."""
    monkeypatch.setattr(subprocess, "run", lambda cmd, **_kwargs: subprocess.CompletedProcess(
        cmd, 1, "[00:00] work directory /w\n" + "[00:41] passed\n" * 900, "Traceback\nMemoryError: no memory\n"))
    with pytest.raises(release_advance.AdvanceStopError) as stop:
        _live_ports(tmp_path).start_scheduled_cut("claude/claude-opus-5-5", window_slot="2026-12-19T05:00Z")
    assert stop.value.reason.endswith("MemoryError: no memory") and "work directory /w" not in stop.value.reason


_LOAD_REFUSAL = (
    "[00:00] work directory /w\n[00:52] DEFERRED at preflight: contract canary cannot be admitted: "
    "load_defer=above_limit: load 1.63187 per CPU exceeds the limit of 1.5\n"
)


def _window_ports(root: Path, monkeypatch: pytest.MonkeyPatch, answers: list[tuple[int, str]]) -> RolloutReplayPorts:
    """An idle fleet on 0.1.134 with 0.1.135 due, whose live cut command answers in turn with an exit code and output."""
    ports = RolloutReplayPorts(task_root=root / "tasks", release=_release_134(REL_134_COMMIT), installed="0.1.134")
    ports.candidate = _sample_candidate(
        changed_paths=("lu_machinery/release_advance.py",),
        runs=({"headSha": "e" * 40, "event": "push", "status": "completed", "conclusion": "success", "databaseId": 50},),
    )
    live = _live_ports(ports.task_root)

    def run(cmd: list[Any], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        ports.events.append(("cut", None))
        code, output = answers.pop(0)
        return subprocess.CompletedProcess(cmd, code, output, "")

    monkeypatch.setattr(live, "_run", run)
    monkeypatch.setattr(ports, "start_scheduled_cut", live.start_scheduled_cut)
    return ports


def _advance_at(ports: ReplayPorts, root: Path, hour: int, minute: int, **config: Any) -> release_advance.AdvanceReport:
    import datetime as dt

    cfg = root / "release_advance.json"
    cfg.write_text(json.dumps({"scheduled_cut": True, "x_agent": "claude/claude-opus-5-6", **config}), encoding="utf-8")
    return release_advance.advance_release(
        ports, state_dir=root / "state", environ={release_advance.CONFIG_ENV: str(cfg)},
        now=dt.datetime(2026, 12, 25, hour, minute, tzinfo=dt.UTC),
    )


def _window_record(root: Path) -> dict[str, Any]:
    return json.loads((root / "state/state.json").read_text(encoding="utf-8"))["windows"]["2026-12-25T17:00Z"]


def test_cut_refused_for_load_is_tried_again_until_it_is_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3191): a load refusal of seconds ends the release window, as on 25 December at 17:03."""
    refused = (release_cut.EXIT_NOT_ADMITTED, _LOAD_REFUSAL)
    ports = _window_ports(tmp_path, monkeypatch, [refused, refused, (0, "[41:07] done: v0.1.135 released\n")])
    first = _advance_at(ports, tmp_path, 17, 3)
    record = _window_record(tmp_path)
    assert (first.status, first.step) == ("waiting", "scheduled_cut_start") and "load 1.63187 per CPU" in first.detail
    assert (record["status"], record["tries"]) == ("waiting", 1) and "load 1.63187 per CPU" in record["reason"]
    later = [_advance_at(ports, tmp_path, 17, minute) for minute in (7, 12, 17)]
    assert [report.status for report in later] == ["waiting", "advanced", "idle"]
    assert _window_record(tmp_path)["status"] == "cut_started"
    assert (len(ports.events), ports.messages) == (3, [])


def test_second_driver_run_during_a_repeated_try_starts_no_second_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3191): a waiting window lets two driver runs start two releases."""
    refused = (release_cut.EXIT_NOT_ADMITTED, _LOAD_REFUSAL)
    ports = _window_ports(tmp_path, monkeypatch, [refused, (0, "[41:07] done: v0.1.135 released\n")])
    assert _advance_at(ports, tmp_path, 17, 3).status == "waiting"
    start, overlapping = ports.start_scheduled_cut, []

    def start_while_another_run_comes(x_agent: str, *, window_slot: str) -> str | None:
        overlapping.append(_advance_at(ports, tmp_path, 17, 9).status)
        return start(x_agent, window_slot=window_slot)

    monkeypatch.setattr(ports, "start_scheduled_cut", start_while_another_run_comes)
    assert _advance_at(ports, tmp_path, 17, 7).status == "advanced"
    assert overlapping == ["busy"] and len(ports.events) == 2


@pytest.mark.parametrize("github_unreadable", [False, True])
def test_window_that_closes_while_waiting_sends_one_notice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, github_unreadable: bool,
) -> None:
    """Defect class (#3191): a release that was never admitted ends in silence, or with a notice on every run."""
    ports = _window_ports(tmp_path, monkeypatch, [(release_cut.EXIT_NOT_ADMITTED, _LOAD_REFUSAL)] * 2)
    assert [_advance_at(ports, tmp_path, 17, minute).status for minute in (22, 27)] == ["waiting", "waiting"]
    if github_unreadable:
        limited = release_advance.AdvanceProbeError("gh release view failed: rate limit")
        monkeypatch.setattr(ports, "latest_release", lambda _repo: (_ for _ in ()).throw(limited))
    for minute in (32, 37):
        with pytest.raises(release_advance.AdvanceProbeError) if github_unreadable else contextlib.nullcontext():
            _advance_at(ports, tmp_path, 17, minute)
    assert sum(kind == "cut" for kind, _ in ports.events) == 2
    assert (_window_record(tmp_path)["status"], len(ports.messages)) == ("stopped", 1)
    assert "2 refused tries" in ports.messages[0][1] and "load 1.63187 per CPU" in ports.messages[0][1]


@pytest.mark.parametrize("minute", [12, 32])
def test_waiting_window_whose_version_was_released_by_hand_cuts_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, minute: int,
) -> None:
    """Defect class (#3191): the window cuts a second release after a cut by hand, or reports the released one as stopped."""
    ports = _window_ports(tmp_path, monkeypatch, [(release_cut.EXIT_NOT_ADMITTED, _LOAD_REFUSAL), (0, "")])
    assert _advance_at(ports, tmp_path, 17, 3).status == "waiting"
    ports.release = _make_release("0.1.135", commit="e" * 40, wheel="a" * 64, sdist="b" * 64, sums="c" * 64)
    ports.installed = "0.1.135"
    ports.candidate = dataclasses.replace(
        ports.candidate, head="f" * 40, last_tag="v0.1.135", baseline="v0.1.135", tags=("v0.1.134", "v0.1.135"),
        versions=dict.fromkeys(ports.candidate.versions, "0.1.136"),
        runs=({**ports.candidate.runs[0], "headSha": "f" * 40},),
    )
    _advance_at(ports, tmp_path, 17, minute)
    assert sum(kind == "cut" for kind, _ in ports.events) == 1
    assert (_window_record(tmp_path)["status"], ports.messages) == ("cut_skipped", [])


def test_new_window_is_tried_in_the_run_that_closes_a_waiting_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3191): the stop of an old window uses up the only run inside the next one."""
    ports = _window_ports(tmp_path, monkeypatch, [(release_cut.EXIT_NOT_ADMITTED, _LOAD_REFUSAL), (0, "")])
    windows = {"windows_utc": ["17:00", "17:05"], "window_grace_minutes": 5}
    assert _advance_at(ports, tmp_path, 17, 3, **windows).status == "waiting"
    assert _advance_at(ports, tmp_path, 17, 8, **windows).status == "advanced"
    assert (_window_record(tmp_path)["status"], len(ports.messages)) == ("stopped", 1)


@pytest.mark.parametrize("code", [1, 2, os.EX_TEMPFAIL, -9, 99])
def test_any_other_cut_failure_ends_the_window_whatever_its_text_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int,
) -> None:
    """Defect class (#3191): a failure that needs a person is retried, because of its wording or an unknown exit code."""
    ports = _window_ports(tmp_path, monkeypatch, [(code, _LOAD_REFUSAL)])
    assert [_advance_at(ports, tmp_path, 17, minute).status for minute in (3, 7)] == ["stopped", "stopped"]
    assert sum(kind == "cut" for kind, _ in ports.events) == 1 and len(ports.messages) == 1


def test_window_history_stays_loadable_and_keeps_unsent_alerts(tmp_path: Path) -> None:
    """Defect class (#3314 F1): failure texts piling up until state.json exceeds its read limit, or pruning an unsent alert."""
    state = release_advance._load_state(tmp_path / "s")
    state["windows"] = {"2020-01-01T04:00Z": {"status": "stopped", "notified": False, "body": "b", "key": "k"}}
    ports = RolloutReplayPorts(task_root=tmp_path / "t", release=None, installed=None)
    slots = [f"20{year:02d}-{month:02d}-01T04:00Z" for year in range(26, 52) for month in range(1, 13)]
    for slot in slots:
        release_advance._halt_window_and_notify(
            ports, tmp_path / "s", state, state["windows"],
            window_slot=slot, version="0.1.134", step="scheduled_cut_start", reason="x" * 8300,
        )
    kept = release_advance._load_state(tmp_path / "s")["windows"]
    assert set(kept) == {"2020-01-01T04:00Z", *slots[-60:]}


def test_scheduled_cut_uses_the_admitted_window_and_records_skips_and_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3012 review F2, F4): a configured window or grace not reaching the cut, a cut skip recorded as cut_started, or a timed-out cut neither recorded nor alerted, including an alert stranded after its window closed."""
    import datetime as dt

    # Live ports pin the cut to the admitted slot and read the cut's own skip line.
    ports = release_advance.LiveAdvancePorts(
        machinery_repo=MACHINERY_REPO, product_repo=PRODUCT_REPO,
        machinery_checkout=tmp_path, primary=tmp_path,
        runtime_python=tmp_path / "venv/bin/python", task_root=tmp_path / "tasks", alert=False,
    )
    outputs = iter([
        "[00:00] work directory /w\n[00:41] preflight: skip: unchanged: HEAD is v0.1.134\n",
        "[00:00] work directory /w\n[00:41] preflight: cut: CI Gate run 9 succeeded\n[09:12] released\n",
    ])
    seen: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, next(outputs), "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert ports.start_scheduled_cut("claude/claude-opus-5-5", window_slot="2026-12-19T05:00Z") == (
        "unchanged: HEAD is v0.1.134"
    )
    assert seen[-1][-4:] == ["--now", "2026-12-19T05:00:00+00:00", "--windows-utc", "05:00"]
    assert ports.start_scheduled_cut("claude/claude-opus-5-5", window_slot="2026-12-19T05:00Z") is None
    assert release_cut._utc_timestamp_value(seen[-1][-3]) == dt.datetime(2026, 12, 19, 5, 0, tzinfo=dt.UTC)

    cfg = tmp_path / "release_advance.json"
    cfg.write_text(
        json.dumps({
            "scheduled_cut": True, "x_agent": "claude/claude-opus-5-5",
            "windows_utc": ["05:00"], "window_grace_minutes": 60,
        }),
        encoding="utf-8",
    )
    env = {release_advance.CONFIG_ENV: str(cfg)}
    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    green = ({"headSha": "e" * 40, "event": "push", "status": "completed", "conclusion": "success", "databaseId": 50},)
    late_in_window = dt.datetime(2026, 12, 19, 5, 50, tzinfo=dt.UTC)

    # A cut that skips is recorded as a skip, not as a started cut, and the window is not cut twice.
    skipping = RolloutReplayPorts(task_root=tmp_path / "t-skip", release=rel, installed="0.1.134")
    skipping.candidate = _sample_candidate(changed_paths=("lu_machinery/release_advance.py",), runs=green)
    skipping.scheduled_cut_skip = "unchanged: HEAD is v0.1.134"
    state_skip = tmp_path / "s-skip"
    skipped = release_advance.advance_release(skipping, state_dir=state_skip, environ=env, now=late_in_window)
    assert (skipped.status, skipped.step) == ("idle", "window_cut_skipped")
    assert skipping.events == [("start_scheduled_cut", ("claude/claude-opus-5-5", "2026-12-19T05:00Z"))]
    window_record = json.loads((state_skip / "state.json").read_text(encoding="utf-8"))["windows"]["2026-12-19T05:00Z"]
    assert window_record["status"] == "cut_skipped"
    again = release_advance.advance_release(skipping, state_dir=state_skip, environ=env, now=late_in_window)
    assert (again.status, again.step) == ("idle", "window_already_handled")
    assert skipping.messages == []

    # A cut killed at its time limit halts the window and alerts claude-cto once.
    timing_out = RolloutReplayPorts(task_root=tmp_path / "t-timeout", release=rel, installed="0.1.134")
    timing_out.candidate = _sample_candidate(changed_paths=("lu_machinery/release_advance.py",), runs=green)
    timing_out.scheduled_cut_error = release_advance.AdvanceProbeError("command failed (python): timed out after 3600 seconds")
    state_timeout = tmp_path / "s-timeout"
    stopped = release_advance.advance_release(timing_out, state_dir=state_timeout, environ=env, now=late_in_window)
    assert (stopped.status, stopped.step, stopped.notified) == ("stopped", "scheduled_cut_start", True)
    assert len(timing_out.messages) == 1 and "timed out after 3600 seconds" in timing_out.messages[0][1]
    repeat = release_advance.advance_release(timing_out, state_dir=state_timeout, environ=env, now=late_in_window)
    assert (repeat.status, repeat.notified) == ("stopped", False)
    assert len(timing_out.messages) == 1

    # The alert for a cut that timed out cannot be published; it is resent after the window has closed.
    stranded = RolloutReplayPorts(task_root=tmp_path / "t-stranded", release=rel, installed="0.1.134")
    stranded.candidate = _sample_candidate(changed_paths=("lu_machinery/release_advance.py",), runs=green)
    stranded.scheduled_cut_error = release_advance.AdvanceProbeError("command failed (python): timed out after 3600 seconds")
    stranded.fail_notify = True
    state_stranded = tmp_path / "s-stranded"
    unsent = release_advance.advance_release(stranded, state_dir=state_stranded, environ=env, now=late_in_window)
    assert (unsent.status, unsent.notified) == ("stopped", False)
    stranded.fail_notify = False
    after_window = dt.datetime(2026, 12, 19, 7, 0, tzinfo=dt.UTC)
    # A manual --no-alert tick prints the stranded notice. The next timer still owes the delivery.
    with monkeypatch.context() as manual:
        manual.setattr(stranded, "notify", ports.notify)
        release_advance.advance_release(stranded, state_dir=state_stranded, environ=env, now=after_window)
    assert not stranded.messages
    for _ in range(2):
        release_advance.advance_release(stranded, state_dir=state_stranded, environ=env, now=after_window)
    assert len(stranded.messages) == 1 and "step: scheduled_cut_start" in stranded.messages[0][1]


@pytest.mark.parametrize(
    ("command", "placeholder", "accepted"),
    [
        ("install_command", "{commit_sha}", True),
        ("install_command", "{wheel_sha256}", True),
        ("rollback_command", "{wheel_sha256}", False),
        ("rollback_command", "{previous_version}", True),
        ("health_command", "{commit_sha}", False),
        ("version_command", "{wheel_sha256}", False),
        ("version_command", "{version}", True),
    ],
)
def test_rollout_placeholder_a_command_cannot_render_is_refused_at_load(
    tmp_path: Path, command: str, placeholder: str, accepted: bool,
) -> None:
    """Defect class (#3012 review F3): a placeholder accepted at load that verify or rollback cannot supply, so the check or the rollback fails only after a target was modified."""
    payload = _rollout_config_payload(enabled=True)
    payload["rollout"]["main"][command] = ["/usr/bin/env", "true", placeholder]
    cfg = tmp_path / "release_advance.json"
    cfg.write_text(json.dumps(payload), encoding="utf-8")
    env = {release_advance.CONFIG_ENV: str(cfg)}
    if accepted:
        assert release_advance.load_settings(env).rollout.main is not None
    else:
        with pytest.raises(release_advance.AdvanceConfigError, match=rf"rollout\.main\.{command}\[2\] uses unknown placeholder"):
            release_advance.load_settings(env)


def test_interrupted_main_rollout_stays_blocked_when_disabled_and_rolls_main_back_on_a_later_canary_failure(
    tmp_path: Path,
) -> None:
    """Defect class (#3012 AC-03, review r2 F1 and F5): disabling rollout clears the guard on an unverified main so a window cuts on top of it, or a retry that fails on canary restores canary only and reports success while main still runs the failed release."""
    import datetime as dt

    payload = _rollout_config_payload(enabled=True)
    payload.update({"scheduled_cut": True, "x_agent": "claude/claude-opus-5-5"})
    cfg = tmp_path / "release_advance.json"
    env = {release_advance.CONFIG_ENV: str(cfg)}
    before_window = dt.datetime(2026, 12, 19, 3, 0, tzinfo=dt.UTC)
    in_window = dt.datetime(2026, 12, 19, 4, 5, tzinfo=dt.UTC)

    # F1: interrupted after main install, then rollout is disabled. Every later tick stays stopped, sends one
    # alert, never sends ready-to-install and never cuts; re-enabling with --resume verifies and finishes.
    cfg.write_text(json.dumps(payload), encoding="utf-8")
    disabled = _merged_rollout_ports(tmp_path, "disabled")
    disabled.kill_after_install = "main"
    state_disabled = tmp_path / "state-disabled"
    with pytest.raises(_ProcessKilled):
        release_advance.advance_release(disabled, state_dir=state_disabled, environ=env, now=before_window)
    disabled.kill_after_install = None
    payload["rollout"]["enabled"] = False
    cfg.write_text(json.dumps(payload), encoding="utf-8")
    for tick in (before_window, in_window, in_window):
        report = release_advance.advance_release(disabled, state_dir=state_disabled, environ=env, now=tick)
        assert (report.status, report.step) == ("stopped", "rollout_resume")
    assert all(kind != "start_scheduled_cut" for kind, _ in disabled.events)
    assert len(disabled.messages) == 1 and "reached the main target unverified" in disabled.messages[0][1]
    payload["rollout"]["enabled"] = True
    cfg.write_text(json.dumps(payload), encoding="utf-8")
    finished = release_advance.advance_release(
        disabled, state_dir=state_disabled, environ=env, now=in_window, resume=True,
    )
    assert (finished.status, finished.step) == ("ready", "rollout_complete")
    assert ("install_target", ("canary", "0.1.134", "0.1.133")) in disabled.events

    # F5: interrupted after main install; the retry fails on canary. Rollback restores main and canary,
    # and the record keeps the main stage for the next attempt.
    cfg.write_text(json.dumps(payload), encoding="utf-8")
    retried = _merged_rollout_ports(tmp_path, "retried")
    retried.kill_after_install = "main"
    state_retried = tmp_path / "state-retried"
    with pytest.raises(_ProcessKilled):
        release_advance.advance_release(retried, state_dir=state_retried, environ=env, now=before_window)
    retried.kill_after_install = None
    retried.verify_overrides["canary"] = release_advance.TargetHealthResult(
        healthy=False, observed_version="0.1.134", detail="canary service unhealthy",
    )
    retried.events.clear()
    stopped = release_advance.advance_release(retried, state_dir=state_retried, environ=env, now=before_window)
    assert (stopped.status, stopped.step) == ("stopped", "canary_verify")
    assert [payload_ for kind, payload_ in retried.events if kind == "rollback_target"] == [
        ("main", "0.1.133", "0.1.134"),
        ("canary", "0.1.133", "0.1.134"),
    ]
    assert retried.installed == "0.1.133"
    assert stopped.rollback_status is not None and "main=restored(0.1.133); canary=restored(0.1.133)" in stopped.rollback_status
    saved = json.loads((state_retried / "state.json").read_text(encoding="utf-8"))["releases"]["0.1.134"]["rollout"]
    assert saved == {"status": "in_progress", "stage": "main", "previous_version": "0.1.133"}


@pytest.mark.parametrize("post", [False, True])
@pytest.mark.parametrize("ci", ["missing", "pending", "green", "red"])
def test_release_review_never_starts_or_queues_without_a_green_gate(tmp_path: Path, post: bool, ci: str) -> None:
    """A missing or pending gate must not spend a review attempt or strand the next green head."""
    ports = ReplayPorts(task_root=tmp_path / "tasks", release=_release_134(REL_134_COMMIT))
    ports.prs[(PRODUCT_REPO, "release/lu-machinery-0.1.134")] = [
        _adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="MERGED" if post else "OPEN")
    ]
    if post:
        ports.prs[(MACHINERY_REPO, "release/start-0.1.135")] = [_post_pr("0.1.134", 2904, REL_134_POST_HEAD)]
        key, head, stage = (MACHINERY_REPO, 2904), REL_134_POST_HEAD, "post_release"
    else:
        key, head, stage = (PRODUCT_REPO, 14041), REL_134_ADOPT_HEAD, "adopt"
    ports.qstatus[key] = _qstatus(head)
    missing = _green_rollup(head)
    missing["statusCheckRollup"][0]["name"] = "lint"
    ports.rollups[key] = {"missing": missing, "pending": _pending_rollup(head),
                          "green": _green_rollup(head), "red": _failing_rollup(head)}[ci]
    report = _advance_at_stage(ports, tmp_path, stage)
    if ci == "red":
        assert (report.status, report.step) == ("stopped", f"{stage}_ci")
        assert not any(event == "dispatch_review" for event, _ in ports.events)
        return
    if ci != "green":
        assert (report.status, report.step) == ("waiting", f"{stage}_ci")
        assert ports.events == []
        ports.rollups[key] = _green_rollup(head)
        report = _advance_at_stage(ports, tmp_path, stage)
    assert (report.status, report.step) == ("advanced", f"{stage}_dispatch_review")
    assert [event for event, _ in ports.events] == ["dispatch_review"]
    if ci != "green":
        # Checks can restart after dispatch. Approval alone still cannot enqueue.
        ports.rollups[key] = _pending_rollup(head)
        ports.comments[key] = [_approved_comment(sha=head, task="early-review")]
        waiting = _advance_at_stage(ports, tmp_path, stage)
        assert (waiting.status, waiting.step) == ("waiting", f"{stage}_ci")
        assert [event for event, _ in ports.events] == ["dispatch_review"]
        # An early approval is insufficient. The later CI result decides whether we can queue.
        if ci == "pending":
            ports.rollups[key] = _failing_rollup(head)
            stopped = _advance_at_stage(ports, tmp_path, stage)
            assert (stopped.status, stopped.step) == ("stopped", f"{stage}_ci")
            assert not any(event == "queue_pr" for event, _ in ports.events)
        else:
            ports.rollups[key] = _green_rollup(head)
            _advance_at_stage(ports, tmp_path, stage)
            assert [event for event, _ in ports.events] == ["dispatch_review", "queue_pr"]


@pytest.mark.parametrize(
    "first,second,admitted",
    [("success", "skipped", False), ("success", "neutral", False), ("skipped", "success", True)],
)
def test_required_check_is_judged_on_the_rebound_latest_run(first: str, second: str, admitted: bool) -> None:
    """Defect class (#3042): an earlier success of an anonymous duplicate run hides that the latest run was skipped."""
    head, repo = REL_134_ADOPT_HEAD, PRODUCT_REPO
    runs = [
        {
            "id": number, "name": "CI Gate", "head_sha": head, "status": "completed", "conclusion": conclusion,
            "started_at": f"2026-12-17T12:0{number}:00Z", "completed_at": f"2026-12-17T12:0{number}:30Z",
            "app": {"id": 15368, "slug": "github-actions"}, "check_suite": {"id": number},
            "html_url": f"https://github.com/{repo}/runs/{number}",
            "details_url": f"https://github.com/{repo}/actions/runs/{number}/job/{number}",
        }
        for number, conclusion in ((1, first), (2, second))
    ]
    documents: dict[str, object] = {
        f"repos/{repo}/commits/{head}/check-runs?filter=all&per_page=100": {"total_count": 2, "check_runs": runs},
        **{
            f"repos/{repo}/actions/runs/{number}": {
                "id": number, "head_sha": head, "check_suite_id": number, "workflow_id": 7, "name": "CI Gate",
            }
            for number in (1, 2)
        },
    }
    # GitHub's rollup names neither row's workflow, so only the REST reads order the two runs.
    bound = {"headRefOid": head, "statusCheckRollup": [
        {
            "__typename": "CheckRun", "name": run["name"], "status": "COMPLETED",
            "conclusion": str(run["conclusion"]).upper(), "detailsUrl": run["details_url"],
            "startedAt": run["started_at"], "completedAt": run["completed_at"],
        }
        for run in runs
    ]}
    waiting = release_advance.release_ci_wait(bound, documents.get, repo, 14041, head, "adopt", "0.1.134")
    if admitted:
        assert waiting is None
    else:
        assert waiting is not None
        assert (waiting.status, waiting.step) == ("waiting", "adopt_ci")
        assert "waiting for required check(s) CI Gate" in waiting.detail


def test_incomplete_release_attempt_neither_loops_nor_masks_same_head_verdict(tmp_path: Path) -> None:
    """Defect class: recording the unfinished run ahead of a completed retry or retrying without a bound."""
    ports = ReplayPorts(task_root=tmp_path / "tasks", release=_release_134(REL_134_COMMIT))
    branch = "release/lu-machinery-0.1.134"
    head = REL_134_ADOPT_HEAD
    ports.prs[(PRODUCT_REPO, branch)] = [_adopt_pr("0.1.134", 14041, head)]
    ports.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(head)
    ports.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(head)
    payload = json.loads(_review_reply(head=head))
    payload["overall"].update(correctness="uncertain", review_complete=False, explanation="Could not read CI.")
    runs = ports.runs[(PRODUCT_REPO, 14041, branch)] = [_write_review_task(
        ports.task_root, task_id="incomplete", repository=PRODUCT_REPO, pr_number=14041,
        branch=branch, head=head, reply_override=json.dumps(payload),
    )]
    # Do not consume the sole retry on the same missing CI evidence (#3039).
    ports.rollups[(PRODUCT_REPO, 14041)] = _pending_rollup(head)
    assert _advance_at_stage(ports, tmp_path, "retry").step == "adopt_ci"
    assert ports.events == []
    ports.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(head)
    assert _advance_at_stage(ports, tmp_path, "retry").step == "adopt_dispatch_review"
    assert [event for event, _ in ports.events] == ["dispatch_review"]
    runs.append(_write_review_task(
        ports.task_root, task_id="complete", repository=PRODUCT_REPO, pr_number=14041, branch=branch, head=head,
    ))
    assert _advance_at_stage(ports, tmp_path, "retry").step == "adopt_record_review"
    assert ports.events[-1] == ("record_verdict", ("complete", 14041, PRODUCT_REPO, head))
    ports.comments.clear()
    runs[1] = _write_review_task(
        ports.task_root, task_id="unfinished", repository=PRODUCT_REPO, pr_number=14041,
        branch=branch, head=head, reply_override=json.dumps(payload),
    )
    stopped = _advance_at_stage(ports, tmp_path, "second")
    assert stopped.status == "stopped" and stopped.notified
    assert "14041" in ports.messages[-1][1] and head[:12] in ports.messages[-1][1]
    _advance_at_stage(ports, tmp_path, "second")
    assert len(ports.messages) == 1
    assert sum(event == "dispatch_review" for event, _ in ports.events) == 1


def test_ci_rerun_at_dispatch_never_strands_head_or_accepts_unbound_receipt(tmp_path, monkeypatch):
    """Defect class: CI restarted during dispatch and a reservation persisted without a review."""
    head = REL_134_ADOPT_HEAD
    ports = ReplayPorts(task_root=tmp_path / "tasks", release=_release_134(REL_134_COMMIT))
    ports.prs[(PRODUCT_REPO, "release/lu-machinery-0.1.134")] = [_adopt_pr("0.1.134", 14041, head)]
    ports.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(head)
    ports.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(head)
    live = _live_ports(tmp_path / "live")
    monkeypatch.setattr(ports, "dispatch_review", live.dispatch_review)
    receipt = {"head": head, "review_status": "waiting_ci"}
    code = 3

    def run(cmd, **kwargs):
        assert cmd[cmd.index("--expected-head") + 1] == head
        return subprocess.CompletedProcess(cmd, code, json.dumps(receipt), "")

    monkeypatch.setattr(live, "_run", run)
    assert _advance_at_stage(ports, tmp_path, "race").status == "waiting"
    receipt["review_status"] = "dispatched"
    with pytest.raises(release_advance.AdvanceStopError):
        live.dispatch_review("public", 14041, "adopt", head)
    code = 0  # An older command can return the same waiting receipt with success.
    receipt["review_status"] = "waiting_ci"
    assert _advance_at_stage(ports, tmp_path, "race").status == "waiting"
    receipt["review_status"] = "dispatched"
    assert _advance_at_stage(ports, tmp_path, "race").step == "adopt_dispatch_review"
    receipt["review_status"] = "unknown"
    with pytest.raises(release_advance.AdvanceStopError, match="unexpected release review status"):
        live.dispatch_review("public", 14041, "adopt", head)
    receipt["head"] = REL_134_POST_HEAD
    with pytest.raises(release_advance.AdvanceStopError, match="mismatched release review receipt"):
        live.dispatch_review("public", 14041, "adopt", head)


def _review_ports(root: Path, monkeypatch: pytest.MonkeyPatch, stage: str, answers: list[tuple[int, str]]) -> ReplayPorts:
    """Ports at a review step of ``stage`` whose live command answers in turn with an exit code and a refusal line."""
    ports = ReplayPorts(task_root=root / "tasks", release=_release_134(REL_134_COMMIT))
    post = stage == "post_release"
    ports.prs[(PRODUCT_REPO, "release/lu-machinery-0.1.134")] = [
        _adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="MERGED" if post else "OPEN")
    ]
    ports.prs[(MACHINERY_REPO, "release/start-0.1.135")] = [_post_pr("0.1.134", 2904, REL_134_POST_HEAD)]
    for repo, number, head in ((PRODUCT_REPO, 14041, REL_134_ADOPT_HEAD), (MACHINERY_REPO, 2904, REL_134_POST_HEAD)):
        ports.qstatus[(repo, number)] = _qstatus(head)
        ports.rollups[(repo, number)] = _green_rollup(head)
    live = _live_ports(ports.task_root)
    head, number = (REL_134_POST_HEAD, 2904) if post else (REL_134_ADOPT_HEAD, 14041)
    receipt = {
        "head": head, "review_status": "dispatched", "task": "rev", "pr": number, "review_mode": "cross_family",
        "comment": "posted", "status": "posted", "publication_marker": "stored", "verdict": "APPROVED",
    }

    def run(cmd: list[Any], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        code, line = answers.pop(0)
        recorder = "lu_machinery.review.record_cf_verdict" in cmd  # it prints its refusals on stdout
        out = json.dumps(receipt) if code == 0 else line if recorder else ""
        return subprocess.CompletedProcess(cmd, code, out, "" if recorder else line)

    monkeypatch.setattr(live, "_run", run)
    monkeypatch.setattr(ports, "dispatch_review", live.dispatch_review)
    monkeypatch.setattr(ports, "record_verdict", live.record_verdict)
    return ports


def _advance_after(ports: ReplayPorts, root: Path, minutes: int) -> release_advance.AdvanceReport:
    import datetime as dt

    return release_advance.advance_release(
        ports, state_dir=root / "state", environ={release_advance.CONFIG_ENV: str(root / "missing.json")},
        now=dt.datetime(2026, 12, 23, 8, 12, tzinfo=dt.UTC) + dt.timedelta(minutes=minutes),
    )


@pytest.mark.parametrize("stage", ["adopt", "post_release"])
def test_deferred_review_start_waits_for_the_next_run_up_to_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    """Defect class (#3357): a review start that admission deferred for seconds stops the release, or waits for ever."""
    from lu_machinery.orchestration.dispatch_admission import limits_section

    deferred = (os.EX_TEMPFAIL, "dispatch-review deferred: dispatch exited 3: dispatch admission deferred (retry in 12.00s)")
    ports = _review_ports(tmp_path / "clears", monkeypatch, stage, [deferred, (0, "")])
    first, second = (_advance_after(ports, tmp_path / "clears", minutes) for minutes in (0, 5))
    assert (first.status, first.step) == ("waiting", f"{stage}_dispatch_review") and "retry in 12.00s" in first.detail
    assert (second.status, second.step) == ("advanced", f"{stage}_dispatch_review")
    state = json.loads((tmp_path / "clears/state/state.json").read_text(encoding="utf-8"))["releases"]["0.1.134"]
    assert "retry" not in state and ports.messages == []  # a later deferral starts its own limit

    ports = _review_ports(tmp_path / "stays", monkeypatch, stage, [deferred] * 3)
    limit = int(limits_section(None)["release_wait_s"] // 60)
    reports = [_advance_after(ports, tmp_path / "stays", minutes) for minutes in (0, limit - 1, limit)]
    assert [report.status for report in reports] == ["waiting", "waiting", "stopped"]
    assert len(ports.messages) == 1 and "retry in 12.00s" in ports.messages[0][1]


@pytest.mark.parametrize("stage", ["adopt", "post_release"])
def test_zero_admission_wait_stops_on_first_deferral_without_scheduling_a_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    from lu_machinery.orchestration import dispatch_admission

    monkeypatch.setattr(dispatch_admission, "limits_section", lambda _env: {"release_wait_s": 0.0})
    ports = _review_ports(tmp_path, monkeypatch, stage, [(os.EX_TEMPFAIL, "dispatch admission deferred")])
    first = _advance_after(ports, tmp_path, 0)
    assert (first.status, first.step, first.notified) == ("stopped", f"{stage}_dispatch_review", True)
    state = json.loads((tmp_path / "state/state.json").read_text(encoding="utf-8"))["releases"]["0.1.134"]
    assert "retry" not in state
    second = _advance_after(ports, tmp_path, 5)
    assert (second.status, second.notified, len(ports.messages)) == ("stopped", False, 1)


def test_unreadable_review_checkout_is_tried_once_more_before_the_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3357): one failed read of the review checkout stops the release, or is retried for ever."""
    from lu_machinery.review import record_cf_verdict

    with pytest.raises(record_cf_verdict.RecordError) as refusal:
        record_cf_verdict._review_repository_root(PRODUCT_REPO, tmp_path / "gone")
    unreadable = (1, f"CF verdict refused: {refusal.value}")
    for name, answers, second_status in (
        ("clears", [unreadable, (0, "")], "advanced"), ("stays", [unreadable, unreadable], "stopped"),
    ):
        root = tmp_path / name
        ports = _review_ports(root, monkeypatch, "adopt", answers)
        ports.runs[(PRODUCT_REPO, 14041, "release/lu-machinery-0.1.134")] = [_write_review_task(
            ports.task_root, task_id="rev", repository=PRODUCT_REPO, pr_number=14041,
            branch="release/lu-machinery-0.1.134", head=REL_134_ADOPT_HEAD,
        )]
        reports = [_advance_after(ports, root, minutes) for minutes in (0, 5)]
        assert [(report.status, report.step) for report in reports] == [
            ("waiting", "adopt_record_review"), (second_status, "adopt_record_review"),
        ]
        assert len(ports.messages) == (second_status == "stopped")


def test_real_review_refusal_still_stops_the_release_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class (#3357): the retry of a deferred start also hiding a refusal that no wait can clear."""
    ports = _review_ports(tmp_path, monkeypatch, "adopt", [(1, "dispatch-review failed: REVIEW_BUDGET_EXHAUSTED")])
    report = _advance_after(ports, tmp_path, 0)
    assert (report.status, report.step, len(ports.messages)) == ("stopped", "adopt_dispatch_review", 1)


def _red_adoption_stop(root: Path) -> tuple[ReplayPorts, tuple[str, str]]:
    """Ports whose release has stopped once on the adoption pull request's red CI."""
    ports = ReplayPorts(task_root=root / "tasks", release=_release_134(REL_134_COMMIT))
    key = (PRODUCT_REPO, "release/lu-machinery-0.1.134")
    ports.prs[key] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD)]
    ports.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)
    ports.rollups[(PRODUCT_REPO, 14041)] = _failing_rollup(REL_134_ADOPT_HEAD)
    report = _advance_after(ports, root, 0)
    assert (report.status, report.step, len(ports.messages)) == ("stopped", "adopt_ci", 1)
    return ports, key


@pytest.mark.parametrize("stage", ["adopt", "post_release"])
@pytest.mark.parametrize("early", ["none", "running", "done", "approved", "late_rejection"])
def test_red_ci_stop_stays_after_a_new_head_of_the_same_pr_is_green(tmp_path: Path, stage: str, early: str) -> None:
    """Defect class (#3357): a repaired release pull request waits for a person to type ``advance --resume``."""
    ports = ReplayPorts(task_root=tmp_path / "tasks", release=_release_134(REL_134_COMMIT))
    post, new_head = stage == "post_release", "b" * 40
    adopt_key, post_key = (PRODUCT_REPO, "release/lu-machinery-0.1.134"), (MACHINERY_REPO, "release/start-0.1.135")
    ports.prs[adopt_key] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="MERGED" if post else "OPEN")]
    ports.prs[post_key] = [_post_pr("0.1.134", 2904, REL_134_POST_HEAD)]
    pr_key, list_key, head = (
        ((MACHINERY_REPO, 2904), post_key, REL_134_POST_HEAD) if post
        else ((PRODUCT_REPO, 14041), adopt_key, REL_134_ADOPT_HEAD)
    )
    ports.qstatus[pr_key], ports.rollups[pr_key] = _qstatus(head), _pending_rollup(head)
    if early != "none":
        # A check can be rerun and fail after the original green dispatch.
        assert _advance_after(ports, tmp_path, 0).step == f"{stage}_ci"
        ports.rollups[pr_key] = _green_rollup(head)
        assert _advance_after(ports, tmp_path, 0).step == f"{stage}_dispatch_review"
        ports.runs[(*pr_key, list_key[1])] = [_write_review_task(
            ports.task_root, task_id="early", repository=pr_key[0], pr_number=pr_key[1], branch=list_key[1],
            head=head, status="running" if early in {"running", "late_rejection"} else "done",
        )]
        if early == "approved":
            ports.comments[pr_key] = [_approved_comment(sha=head, task="early")]
        elif early == "done":
            assert _advance_after(ports, tmp_path, 1).step == f"{stage}_record_review"
    ports.rollups[pr_key] = _failing_rollup(head)
    assert _advance_after(ports, tmp_path, 2).step == f"{stage}_ci"
    if early == "done":
        ports.comments.clear()  # The old run is visible but its comment is not.
    if early == "late_rejection":
        ports.comments[pr_key] = [_approved_comment(sha=head, task="early", verdict="CHANGES_REQUESTED")]
    ports.events.clear()

    ports.prs[list_key] = [dataclasses.replace(ports.prs[list_key][0], head_sha=new_head)]
    ports.qstatus[pr_key] = _qstatus(new_head)
    for rollup in (_pending_rollup(new_head), _failing_rollup(new_head)):
        ports.rollups[pr_key] = rollup
        assert _advance_after(ports, tmp_path, 5).status == "stopped"
    ports.rollups[pr_key] = _green_rollup(new_head)
    report = _advance_after(ports, tmp_path, 10)
    if early == "late_rejection":
        assert (report.status, report.step) == ("stopped", f"{stage}_review")
        assert [event for event, _ in ports.events] == ["notify"]
        return
    assert [event for event, _ in ports.events] == ["dispatch_review"]
    assert (report.status, report.step) == ("advanced", f"{stage}_dispatch_review")
    assert len(ports.messages) == 1


@pytest.mark.parametrize("stage", ["adopt", "post_release"])
@pytest.mark.parametrize("replacement_ci", ["moved_before_red", "pending", "red", "pending_then_fix", "red_then_fix"])
def test_resume_supersedes_old_review_and_waits_for_replacement_ci(
    tmp_path: Path, stage: str, replacement_ci: str,
) -> None:
    """A rerun can fail after dispatch, with the replacement arriving before the next tick."""
    ports = ReplayPorts(task_root=tmp_path / "tasks", release=_release_134(REL_134_COMMIT))
    post = stage == "post_release"
    adopt_key = (PRODUCT_REPO, "release/lu-machinery-0.1.134")
    ports.prs[adopt_key] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="MERGED" if post else "OPEN")]
    key = (MACHINERY_REPO, "release/start-0.1.135") if post else adopt_key
    if post:
        ports.prs[key] = [_post_pr("0.1.134", 2904, REL_134_POST_HEAD)]
    pr = ports.prs[key][0]
    pr_key = (key[0], pr.number)
    ports.qstatus[pr_key] = _qstatus(pr.head_sha)
    ports.rollups[pr_key] = _green_rollup(pr.head_sha)
    assert _advance_after(ports, tmp_path, 0).step == f"{stage}_dispatch_review"
    ports.runs[(*pr_key, key[1])] = [_write_review_task(
        ports.task_root, task_id="early", repository=key[0], pr_number=pr.number, branch=key[1],
        head=pr.head_sha, status="running",
    )]
    ports.rollups[pr_key] = _failing_rollup(pr.head_sha)
    if replacement_ci != "moved_before_red":
        assert _advance_after(ports, tmp_path, 1).step == f"{stage}_ci"

    new_head = "b" * 40
    ports.prs[key] = [dataclasses.replace(pr, head_sha=new_head)]
    ports.qstatus[pr_key] = _qstatus(new_head)
    if replacement_ci == "moved_before_red":
        ports.rollups[pr_key] = _green_rollup(new_head)
        assert _advance_after(ports, tmp_path, 2).step == f"{stage}_head"
    else:
        pending = replacement_ci.startswith("pending")
        ports.rollups[pr_key] = (_pending_rollup if pending else _failing_rollup)(new_head)
    ports.events.clear()

    def resume() -> release_advance.AdvanceReport:
        return release_advance.advance_release(
            ports, state_dir=tmp_path / "state", environ={release_advance.CONFIG_ENV: str(tmp_path / "missing.json")},
            resume=True,
        )

    report = resume()
    if replacement_ci != "moved_before_red":
        assert (report.status, report.step) == ("waiting" if pending else "stopped", f"{stage}_ci")
        assert all(event == "notify" for event, _ in ports.events)
        if replacement_ci.endswith("_then_fix"):
            new_head = "c" * 40
            ports.prs[key] = [dataclasses.replace(pr, head_sha=new_head)]
            ports.qstatus[pr_key] = _qstatus(new_head)
        ports.rollups[pr_key] = _green_rollup(new_head)
        report = resume() if replacement_ci in {"red", "pending_then_fix"} else _advance_after(ports, tmp_path, 3)
    assert (report.status, report.step) == ("advanced", f"{stage}_dispatch_review")
    assert [event for event, _ in ports.events if event != "notify"] == ["dispatch_review"]


@pytest.mark.parametrize("case", ["rejected_review", "wrong_digest", "closed_pr", "closed_after_red_ci", "replaced_after_red_ci"])
def test_stop_that_green_ci_does_not_repair_clears_itself(tmp_path: Path, case: str) -> None:
    """Defect class (#3357): a new green head lifts a stop whose cause was not red CI on that open pull request."""
    if case.endswith("after_red_ci"):
        ports, key = _red_adoption_stop(tmp_path)
    else:
        ports, key = ReplayPorts(task_root=tmp_path / "tasks", release=_release_134(REL_134_COMMIT)), (
            PRODUCT_REPO, "release/lu-machinery-0.1.134")
        ports.prs[key] = [_adopt_pr("0.1.134", 14041, REL_134_ADOPT_HEAD, state="CLOSED" if case == "closed_pr" else "OPEN")]
        ports.qstatus[(PRODUCT_REPO, 14041)] = _qstatus(REL_134_ADOPT_HEAD)
        ports.rollups[(PRODUCT_REPO, 14041)] = _green_rollup(REL_134_ADOPT_HEAD)
        if case == "rejected_review":
            ports.comments[(PRODUCT_REPO, 14041)] = [
                _approved_comment(sha=REL_134_ADOPT_HEAD, task="rev-a", verdict="CHANGES_REQUESTED")
            ]
        elif case == "wrong_digest":
            ports.release = _make_release(
                "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
                notes_wheel_override="0" * 64,
            )
        assert _advance_after(ports, tmp_path, 0).status == "stopped"
    stopped = (tmp_path / "state/state.json").read_bytes()

    number = 14099 if case == "replaced_after_red_ci" else 14041
    ports.prs[key] = [_adopt_pr("0.1.134", number, "b" * 40, state="CLOSED" if "closed" in case else "OPEN")]
    ports.qstatus[(PRODUCT_REPO, number)] = _qstatus("b" * 40)
    ports.rollups[(PRODUCT_REPO, number)] = _green_rollup("b" * 40)
    assert _advance_after(ports, tmp_path, 5).status == "stopped"
    assert (tmp_path / "state/state.json").read_bytes() == stopped and len(ports.messages) == 1


def test_routing_note_above_the_receipt_stops_a_review_that_has_just_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class (#3357): ``dispatch-review`` names its reviewer first, so its receipt counts as missing."""
    ports = _review_ports(tmp_path, monkeypatch, "adopt", [])
    live = _live_ports(ports.task_root)
    cut = object.__new__(release_cut.Cut)
    cut.started = 0.0
    cut.say("adoption review routed to gemini-4-neon-high (agy:b)")
    output = capsys.readouterr().out + json.dumps({"head": REL_134_ADOPT_HEAD, "review_status": "dispatched"}) + "\n"
    monkeypatch.setattr(live, "_run", lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 0, output, ""))
    monkeypatch.setattr(ports, "dispatch_review", live.dispatch_review)
    started = _advance_after(ports, tmp_path, 0)
    assert (started.status, started.step) == ("advanced", "adopt_dispatch_review")
    ports.runs[(PRODUCT_REPO, 14041, "release/lu-machinery-0.1.134")] = [_write_review_task(
        ports.task_root, task_id="rev", repository=PRODUCT_REPO, pr_number=14041,
        branch="release/lu-machinery-0.1.134", head=REL_134_ADOPT_HEAD, status="running",
    )]
    running = _advance_after(ports, tmp_path, 5)
    assert (running.status, running.step, ports.messages) == ("waiting", "adopt_review", [])


def test_product_review_is_refused_when_recorded_from_the_machinery_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class (#3357): the product's checkout is taken to be the one the recorder starts in, whatever that is."""
    from lu_machinery.review import record_cf_verdict

    checkouts = {MACHINERY_REPO: tmp_path / "machinery", PRODUCT_REPO: tmp_path / "product"}
    for repository, checkout in checkouts.items():
        checkout.mkdir()
        _git(checkout, "init", "--quiet", "--initial-branch=main")
        _git(checkout, "remote", "add", "origin", f"https://github.com/{repository}.git")
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(checkouts[PRODUCT_REPO]))
    for start in checkouts.values():
        assert record_cf_verdict._review_repository_root(PRODUCT_REPO, start) == checkouts[PRODUCT_REPO]

    # A configured product that is another repository is still refused.
    monkeypatch.setenv("LU_PRODUCT_ROOT", str(checkouts[MACHINERY_REPO]))
    with pytest.raises(record_cf_verdict.RecordError, match="review repository checkout unavailable"):
        record_cf_verdict._review_repository_root(PRODUCT_REPO, checkouts[MACHINERY_REPO])


def test_trailing_output_after_placed_review_receipt_does_not_stop_advance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class (#3494): lines printed after the dispatch-review JSON receipt cause a false stop."""
    ports = _review_ports(tmp_path, monkeypatch, "adopt", [])
    live = _live_ports(ports.task_root)
    cut = object.__new__(release_cut.Cut)
    cut.started = 0.0
    cut.say("adoption review routed to gemini-4-neon-high (agy:a)")
    receipt = json.dumps({
        "base": "main",
        "branch": "release/lu-machinery-0.1.134",
        "custody_status": "recorded",
        "decision_owner": "claude-cto",
        "fleet_repo": "public",
        "head": REL_134_ADOPT_HEAD,
        "kind": "adopt",
        "pr": 14041,
        "repository": PRODUCT_REPO,
        "review_profile": "infra",
        "review_status": "dispatched",
        "reviewer_agent": "agy",
        "reviewer_family": "google",
        "reviewer_model": "gemini-4-neon",
        "risk": "medium",
        "run_nonce": "06757701866b41af86c05ce270b4fa63",
        "task_id": "relrev-public-pr14041-a1b2c3d4",
        "tier": "medium",
    }, sort_keys=True)
    output = (
        capsys.readouterr().out
        + receipt
        + "\nplacement: started on host-peer (relrev-public-pr14041-a1b2c3d4)\n"
    )
    monkeypatch.setattr(live, "_run", lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 0, output, ""))
    monkeypatch.setattr(ports, "dispatch_review", live.dispatch_review)
    started = _advance_after(ports, tmp_path, 0)
    assert (started.status, started.step) == ("advanced", "adopt_dispatch_review")

    # Duplicate/conflicting receipts or mismatched heads still fail closed.
    dup = receipt + "\n" + json.dumps({"head": "0" * 40, "review_status": "waiting_ci"}) + "\n"
    monkeypatch.setattr(live, "_run", lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 0, dup, ""))
    with pytest.raises(release_advance.AdvanceStopError, match="missing or mismatched release review receipt"):
        live.dispatch_review("public", 14041, "adopt", REL_134_ADOPT_HEAD)

    wrong_head = json.dumps({"head": "0" * 40, "review_status": "dispatched"}) + "\ntrailing line\n"
    monkeypatch.setattr(live, "_run", lambda cmd, **_kwargs: subprocess.CompletedProcess(cmd, 0, wrong_head, ""))
    with pytest.raises(release_advance.AdvanceStopError, match="missing or mismatched release review receipt"):
        live.dispatch_review("public", 14041, "adopt", REL_134_ADOPT_HEAD)


def test_post_release_queue_ejection_is_detected_even_after_release_is_installed(tmp_path: Path) -> None:
    """Defect class (#3593): once the cut wheel is installed on the host, advance_release short-circuits to
    already_installed and misses an ejected post-release PR whose queued_head is still in state.json."""
    import datetime as dt

    payload = _rollout_config_payload(enabled=True)
    payload.update({"scheduled_cut": True, "x_agent": "claude/claude-opus-5-5"})
    cfg = tmp_path / "release_advance.json"
    cfg.write_text(json.dumps(payload), encoding="utf-8")
    env = {release_advance.CONFIG_ENV: str(cfg)}
    state_dir = tmp_path / "state"
    before_window = dt.datetime(2026, 12, 28, 17, 21, tzinfo=dt.UTC)
    in_window = dt.datetime(2026, 12, 28, 17, 27, tzinfo=dt.UTC)

    rel = _make_release(
        "0.1.134", commit=REL_134_COMMIT, wheel=REL_134_WHEEL, sdist=REL_134_SDIST, sums=REL_134_SUMS,
    )
    post_branch = "release/start-0.1.135"
    ports = _merged_rollout_ports(tmp_path, "post-eject")
    ports.release = rel
    ports.prs[(MACHINERY_REPO, post_branch)] = [_post_pr("0.1.134", 2904, REL_134_POST_HEAD, state="OPEN")]
    ports.qstatus[(MACHINERY_REPO, 2904)] = _qstatus(REL_134_POST_HEAD, in_queue=False)
    ports.comments[(MACHINERY_REPO, 2904)] = [_approved_comment(sha=REL_134_POST_HEAD, task="rev-post")]
    ports.rollups[(MACHINERY_REPO, 2904)] = _green_rollup(REL_134_POST_HEAD)

    # 1. Enqueue the post-release PR; state.json now holds post_release.queued_head.
    queued = release_advance.advance_release(ports, state_dir=state_dir, environ=env, now=before_window)
    assert (queued.status, queued.step) == ("advanced", "post_release_queue")

    # 2. The wheel is installed on the host before the post-release PR merges, and the PR is then ejected.
    ports.installed = "0.1.134"
    ports.qstatus[(MACHINERY_REPO, 2904)] = _qstatus(REL_134_POST_HEAD, in_queue=False)
    ejected = release_advance.advance_release(ports, state_dir=state_dir, environ=env, now=in_window)
    assert (ejected.status, ejected.step, ejected.notified) == ("stopped", "post_release_merge_queue", True)
    assert "ejected" in ejected.detail
    assert len(ports.messages) == 1
    assert all(kind != "start_scheduled_cut" for kind, _ in ports.events)

    # 3. Subsequent ticks stay stopped with no duplicate alert and no scheduled cut on top of the unfinished release.
    again = release_advance.advance_release(ports, state_dir=state_dir, environ=env, now=in_window)
    assert (again.status, again.step, again.notified) == ("stopped", "post_release_merge_queue", False)
    assert len(ports.messages) == 1
    assert all(kind != "start_scheduled_cut" for kind, _ in ports.events)

    # 4. Once the post-release PR merges, --resume verifies the pin and settles as already_installed without
    #    running rollout_preflight against the already-installed version or sending a duplicate ready message.
    ports.prs[(MACHINERY_REPO, post_branch)] = [_post_pr("0.1.134", 2904, REL_134_POST_HEAD, state="MERGED")]
    ports.qstatus[(MACHINERY_REPO, 2904)] = _qstatus(REL_134_POST_HEAD, state="MERGED", merged=True, in_queue=False)
    resumed = release_advance.advance_release(ports, state_dir=state_dir, environ=env, resume=True, now=in_window)
    assert (resumed.status, resumed.step, resumed.notified) == ("idle", "already_installed", False)
    assert len(ports.messages) == 1

    # 5. Now settled, the next window tick may trigger the next scheduled cut.
    next_cut = release_advance.advance_release(ports, state_dir=state_dir, environ=env, now=in_window)
    assert (next_cut.status, next_cut.step) == ("advanced", "scheduled_cut_start")
