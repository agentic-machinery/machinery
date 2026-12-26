"""Run release affected product tests in parallel on GitHub Actions with exact wheel binding.

``release_cut`` builds the candidate wheel deterministically once (``SOURCE_DATE_EPOCH`` set to the
candidate commit timestamp, ``umask 022``, ``PYTHONHASHSEED=0``) and computes its SHA-256 before
anything is tagged or published. This module dispatches ``.github/workflows/release-proof.yml`` on
GitHub's free standard runners, binds the run by a fresh random nonce and exact wheel SHA-256,
verifies every shard's receipt and exact file-set coverage, and falls back cleanly to the local
sandboxed runner if GitHub cannot start the run within the 60-second startup budget.

A real test failure, wheel SHA-256 mismatch, missing shard, dropped file, or receipt mismatch
raises :class:`GitHubProofFailure` and stops the release without falling back.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lu_machinery import state_paths
from lu_machinery.ci import junit_results, split_tests
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import product_tree_path

PROOF_WORKFLOW_FILE = "release-proof.yml"
PROOF_WORKFLOW_PATH = f".github/workflows/{PROOF_WORKFLOW_FILE}"
RECEIPT_SCHEMA = "release-proof-receipt.v1"
SHARD_RECEIPT_SCHEMA = "release-proof-shard.v1"
SHARD_PLAN_SCHEMA = "release-proof-plan.v1"
CONSUMER_RECEIPT_SCHEMA = "release-proof-consumer.v1"
PRE_CUT_PROOF_SCHEMA = "release-pre-cut.v1"
SNAPSHOT_CACHE_SCHEMA = "release-snapshot-cache.v1"
RECEIPT_ARTIFACT = "release-proof-receipt"
PRODUCT_TESTS_MODES: tuple[str, ...] = ("auto", "github", "local")

DEFAULT_SHARDS = 8  # not-a-parameter: balanced shard count for 84-file release selection on 4-core runners
MAX_SHARDS = 12  # not-a-parameter: upper bound keeping a release well inside the 60-runner Team pool
STARTUP_TIMEOUT_S = 60.0  # not-a-parameter: AC-05 one-minute startup budget before local fallback
RUN_TIMEOUT_S = 900.0  # not-a-parameter: outer wall-clock ceiling for one sharded GitHub proof run
DEFAULT_PROOF_MAX_AGE_S = 6 * 3600.0  # not-a-parameter: six-hour freshness bound for reusing pre-cut proofs
POLL_INTERVAL_S = 5.0  # not-a-parameter: REST polling interval for workflow run state
_CANCEL_CONFIRM_TIMEOUT_S = 15.0  # not-a-parameter: short bounded window to confirm gh run cancel took effect
_GH_COMMAND_TIMEOUT_S = 60  # not-a-parameter: single gh CLI call timeout
_GH_DOWNLOAD_TIMEOUT_S = 120  # not-a-parameter: single artifact download timeout
_DISPATCH_CLOCK_SKEW_S = 120.0  # not-a-parameter: tolerance for host-vs-GitHub clock skew on run matching
_PRE_CUT_MAX_BYTES = 64 * 1024  # not-a-parameter: size cap on local pre-cut hint JSON
_SNAPSHOT_CACHE_MAX_BYTES = 4 * 1024 * 1024  # not-a-parameter: size cap on cached adoption snapshot JSON
_JSON_DEPTH = 64  # not-a-parameter: receipt payloads are flat JSON objects

_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_NONCE = re.compile(r"[0-9a-f]{16,64}")
_TAG = re.compile(r"v[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*")
_GITHUB_REMOTE = re.compile(r"^(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")
_QUEUED_STATUSES = frozenset({"queued", "waiting", "requested", "pending"})
_INFRA_CONCLUSIONS = frozenset({"cancelled", "timed_out", "startup_failure", "stale", "action_required"})


class GitHubProofFallback(Exception):
    """GitHub could not start or complete the proof due to availability or queue delay; caller may fall back."""

    def __init__(self, message: str, *, reason: str, run_id: int | None = None, waited_s: float = 0.0) -> None:
        super().__init__(message)
        self.reason = reason
        self.run_id = run_id
        self.waited_s = waited_s


class GitHubProofFailure(Exception):
    """A release gate failed (failing test, wheel mismatch, missing coverage, tampered receipt); never fall back."""

    def __init__(self, message: str, *, reason: str, run_id: int | None = None, failed_nodes: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.reason = reason
        self.run_id = run_id
        self.failed_nodes = tuple(failed_nodes)


@dataclass(frozen=True)
class ConsumerAcceptanceProof:
    """Verified consumer acceptance outcome (collection, key tests, Verify Agent Deployment) from GitHub."""

    commit_sha: str
    product_commit: str
    wheel_sha256: str
    snapshot_sha256: str
    collection_summary: str
    key_tests_passed: int
    key_tests_skipped: int
    key_tests_skipped_nodes: tuple[str, ...] = ()
    key_tests_files: tuple[str, ...] = ()
    agent_deploy_ok: bool = True

    def key_tests_summary(self) -> str:
        text = f"{self.key_tests_passed} case(s) passed, {self.key_tests_skipped} skipped"
        if self.key_tests_skipped_nodes:
            cap = junit_results.SUMMARY_ROW_CAP
            more = (
                f"; {len(self.key_tests_skipped_nodes) - cap} more in GitHub receipt"
                if len(self.key_tests_skipped_nodes) > cap
                else ""
            )
            text += ": " + ", ".join(f"`{node}`" for node in self.key_tests_skipped_nodes[:cap]) + more
        return text


@dataclass(frozen=True)
class GitHubProofResult:
    """Verified outcome of one GitHub parallel product-test run."""

    run_id: int
    run_url: str
    shards: int
    selected_files: tuple[str, ...]
    passed_cases: int
    skipped_cases: int
    wall_seconds: float
    runner_minutes: int
    wheel_sha256: str
    commit_sha: str
    product_commit: str
    baseline_tag: str
    proof_nonce: str
    run_attempt: int = 1
    run_head_sha: str = ""
    snapshot_sha256: str = ""
    skipped_nodes: tuple[str, ...] = ()
    reused: bool = False
    consumer_acceptance: ConsumerAcceptanceProof | None = None

    def summary(self) -> str:
        origin = "pre-cut reused, " if self.reused else ""
        return (
            f"{len(self.selected_files)} file(s), {self.passed_cases} case(s) passed with the candidate "
            f"(GitHub run {self.run_id} attempt {self.run_attempt}, {origin}{self.shards} shard(s), "
            f"{self.wall_seconds:.0f}s wall, {self.runner_minutes} free runner-min)"
        )


def is_github_remote(remote: str) -> bool:
    """Whether ``remote`` points to a github.com repository rather than a local fixture checkout."""
    return bool(remote and _GITHUB_REMOTE.fullmatch(remote.strip()))


def _require_pattern(value: object, pattern: re.Pattern[str], label: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError(f"invalid {label}: {value!r}")
    return value


def _parse_iso_utc(raw: object) -> dt.datetime | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(dt.UTC)


def compute_job_runner_minutes(jobs: Sequence[Mapping[str, object]]) -> int:
    """Sum GitHub billing-rounded runner minutes (each non-zero job rounded up to whole minutes)."""
    total = 0
    for job in jobs:
        started = _parse_iso_utc(job.get("startedAt") or job.get("started_at"))
        completed = _parse_iso_utc(job.get("completedAt") or job.get("completed_at"))
        if started is None or completed is None:
            continue
        seconds = max(0.0, (completed - started).total_seconds())
        if seconds > 0:
            total += max(1, math.ceil(seconds / 60.0))
    return total


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def build_shard_plan(
    *,
    selection: Mapping[str, object],
    product_root: Path,
    requested_shards: int,
    commit_sha: str,
    baseline_tag: str,
    product_commit: str,
    wheel_sha256: str,
    proof_nonce: str,
) -> dict[str, Any]:
    """Partition selected product tests into balanced non-empty shards, pinning history tests to shard 1."""
    _require_pattern(commit_sha, _HEX40, "commit_sha")
    _require_pattern(baseline_tag, _TAG, "baseline_tag")
    _require_pattern(product_commit, _HEX40, "product_commit")
    _require_pattern(wheel_sha256, _HEX64, "wheel_sha256")
    _require_pattern(proof_nonce, _NONCE, "proof_nonce")
    if not isinstance(requested_shards, int) or isinstance(requested_shards, bool) or not 1 <= requested_shards <= MAX_SHARDS:
        raise ValueError(f"shards must be an integer in 1..{MAX_SHARDS}")

    raw_tests = selection.get("tests")
    marker = selection.get("marker")
    if not isinstance(raw_tests, list) or not all(isinstance(p, str) and p for p in raw_tests):
        raise ValueError("selection.tests must be a list of non-empty test paths")
    if not isinstance(marker, str) or not marker.strip():
        raise ValueError("selection.marker must be a non-empty pytest marker expression")
    selected = sorted(dict.fromkeys(raw_tests))
    if len(selected) != len(raw_tests):
        raise ValueError("selection.tests contains duplicate paths")

    if not selected:
        return {
            "schema": SHARD_PLAN_SCHEMA,
            "commit_sha": commit_sha,
            "baseline_tag": baseline_tag,
            "product_commit": product_commit,
            "wheel_sha256": wheel_sha256,
            "proof_nonce": proof_nonce,
            "marker": marker,
            "needs_history": False,
            "selected_files": [],
            "shard_count": 0,
            "matrix": [],
            "shards": {},
        }

    shard_count = min(requested_shards, len(selected))
    durations_path = product_tree_path(*split_tests.DEFAULT_DURATIONS.parts, root=product_root)
    durations: dict[str, float] = {}
    if durations_path.is_file():
        loaded = json_depth.loads(durations_path.read_text(encoding="utf-8"), max_depth=_JSON_DEPTH)
        durations = split_tests.validate_durations(loaded)

    history_path = product_tree_path(*split_tests.DEFAULT_HISTORY.parts, root=product_root)
    history_set: set[str] = set()
    if history_path.is_file():
        history_set = set(split_tests.read_list(history_path))
    selected_history = sorted(path for path in selected if path in history_set)
    needs_history = bool(selected_history) or bool(selection.get("needs_history"))

    # Longest Processing Time (LPT) placement: pin history tests to shard 1, then assign the rest
    # longest-first to the least-loaded shard. Reserve one slot per non-history shard so no shard is empty.
    known_weights = [durations[p] for p in selected if p in durations]
    default_weight = sorted(known_weights)[len(known_weights) // 2] if known_weights else 1.0
    weights = {path: float(durations.get(path, default_weight)) for path in selected}

    buckets: list[list[str]] = [[] for _ in range(shard_count)]
    loads: list[float] = [0.0] * shard_count

    for path in selected_history:
        buckets[0].append(path)
        loads[0] += weights[path]

    remaining = sorted(
        (path for path in selected if path not in history_set),
        key=lambda path: (-weights[path], path),
    )

    # Guarantee every shard receives at least one file before greedy LPT balancing.
    empty_indices = [idx for idx in range(shard_count) if not buckets[idx]]
    if len(remaining) < len(empty_indices):
        # All (or almost all) selected files require history; collapse to only non-empty shards.
        shard_count = max(1, (1 if buckets[0] else 0) + len(remaining))
        buckets = [buckets[0]] + [[] for _ in range(shard_count - 1)]
        loads = [loads[0]] + [0.0] * (shard_count - 1)
        empty_indices = [idx for idx in range(shard_count) if not buckets[idx]]

    for idx in empty_indices:
        path = remaining.pop(0)
        buckets[idx].append(path)
        loads[idx] += weights[path]

    for path in remaining:
        target = min(range(shard_count), key=lambda idx: (loads[idx], len(buckets[idx]), idx))
        buckets[target].append(path)
        loads[target] += weights[path]

    shards_map = {str(idx + 1): sorted(bucket) for idx, bucket in enumerate(buckets)}
    assigned = [path for bucket in shards_map.values() for path in bucket]
    if sorted(assigned) != selected or len(assigned) != len(selected) or any(not b for b in shards_map.values()):
        raise AssertionError("shard plan did not form an exact non-empty partition of selected tests")

    return {
        "schema": SHARD_PLAN_SCHEMA,
        "commit_sha": commit_sha,
        "baseline_tag": baseline_tag,
        "product_commit": product_commit,
        "wheel_sha256": wheel_sha256,
        "proof_nonce": proof_nonce,
        "marker": marker,
        "needs_history": needs_history,
        "selected_files": selected,
        "shard_count": shard_count,
        "matrix": list(range(1, shard_count + 1)),
        "shards": shards_map,
    }


def build_shard_receipt(
    *,
    plan: Mapping[str, object],
    shard: int,
    junit_path: Path,
    exit_code: int,
    elapsed_s: float,
    observed_wheel_sha256: str,
    snapshot_sha256: str = "",
) -> dict[str, Any]:
    """Build one shard's proof receipt from its JUnit XML and verified wheel digest."""
    expected_wheel = _require_pattern(plan.get("wheel_sha256"), _HEX64, "plan.wheel_sha256")
    observed_wheel = _require_pattern(observed_wheel_sha256, _HEX64, "observed_wheel_sha256")
    if snapshot_sha256:
        _require_pattern(snapshot_sha256, _HEX64, "snapshot_sha256")
    shards_map = plan.get("shards")
    if not isinstance(shards_map, Mapping) or str(shard) not in shards_map:
        raise ValueError(f"shard {shard} is not defined in shard plan")
    assigned_files = list(shards_map[str(shard)])

    parse_error: str | None = None
    cases: list[Any] = []
    if junit_path.is_file():
        try:
            cases = junit_results.parse_junit([junit_path])
        except (junit_results.ElementTree.ParseError, ValueError, OSError) as exc:
            parse_error = f"unreadable JUnit report: {exc}"
    else:
        parse_error = f"missing JUnit report: {junit_path.name}"

    passed = sum(1 for case in cases if case.outcome == "passed")
    skipped_nodes = sorted(case.node_id for case in cases if case.outcome == "skipped")
    skipped = len(skipped_nodes)
    failed_nodes = [case.node_id for case in cases if case.outcome == "failed"]
    error_nodes = [case.node_id for case in cases if case.outcome == "error"]
    all_bad = failed_nodes + error_nodes

    failure_reasons: list[str] = []
    if observed_wheel != expected_wheel:
        failure_reasons.append(f"wheel SHA-256 mismatch: observed {observed_wheel}, expected {expected_wheel}")
    if parse_error is not None:
        failure_reasons.append(parse_error)
    if all_bad:
        failure_reasons.append(f"{len(all_bad)} failing/erroring test node(s)")
    if exit_code != 0:
        failure_reasons.append(f"pytest exited {exit_code}")
    if assigned_files and passed == 0 and not all_bad and parse_error is None:
        failure_reasons.append("zero passed test cases reported for non-empty shard")

    return {
        "schema": SHARD_RECEIPT_SCHEMA,
        "shard": shard,
        "commit_sha": plan["commit_sha"],
        "baseline_tag": plan["baseline_tag"],
        "product_commit": plan["product_commit"],
        "wheel_sha256": observed_wheel,
        "snapshot_sha256": snapshot_sha256,
        "proof_nonce": plan["proof_nonce"],
        "files": assigned_files,
        "exit_code": int(exit_code),
        "elapsed_s": round(max(0.0, float(elapsed_s)), 3),
        "passed": passed,
        "skipped": skipped,
        "skipped_nodes": skipped_nodes,
        "failed": len(failed_nodes),
        "errors": len(error_nodes),
        "failed_nodes": all_bad[:junit_results.SUMMARY_ROW_CAP],
        "failed_node_count": len(all_bad),
        "ok": not failure_reasons,
        "failure_reason": "; ".join(failure_reasons) if failure_reasons else None,
    }


def build_consumer_receipt(
    *, plan: Mapping[str, object], observed_wheel_sha256: str, snapshot_sha256: str,
    collection_exit_code: int, collection_summary: str, key_tests_junit: Path,
    key_tests_exit_code: int, key_tests_files: Sequence[str], agent_deploy_exit_code: int,
    elapsed_s: float = 0.0,
) -> dict[str, Any]:
    """Build the consumer-acceptance receipt (collection, pinned key tests, Verify Agent Deployment)."""
    expected_wheel = _require_pattern(plan.get("wheel_sha256"), _HEX64, "plan.wheel_sha256")
    observed_wheel = _require_pattern(observed_wheel_sha256, _HEX64, "observed_wheel_sha256")
    if snapshot_sha256:
        _require_pattern(snapshot_sha256, _HEX64, "snapshot_sha256")
    pinned_files = sorted(dict.fromkeys(str(p) for p in key_tests_files if str(p).strip()))
    parse_error: str | None = None
    cases: list[Any] = []
    if key_tests_junit.is_file():
        try:
            cases = junit_results.parse_junit([key_tests_junit])
        except (junit_results.ElementTree.ParseError, ValueError, OSError) as exc:
            parse_error = f"unreadable key-tests JUnit report: {exc}"
    else:
        parse_error = f"missing key-tests JUnit report: {key_tests_junit.name}"
    passed = sum(1 for c in cases if c.outcome == "passed")
    skipped_nodes = sorted(c.node_id for c in cases if c.outcome == "skipped")
    failed_nodes = [c.node_id for c in cases if c.outcome in {"failed", "error"}]
    passed_files = {c.node_id.split("::", 1)[0] for c in cases if c.outcome == "passed"}
    unpassed_files = [path for path in pinned_files if path not in passed_files]
    reasons: list[str] = []
    if observed_wheel != expected_wheel:
        reasons.append(f"wheel SHA-256 mismatch: observed {observed_wheel}, expected {expected_wheel}")
    if int(collection_exit_code) != 0 or not collection_summary.strip():
        reasons.append(f"consumer test collection failed (exit {collection_exit_code})")
    if parse_error is not None:
        reasons.append(parse_error)
    if failed_nodes:
        reasons.append(f"{len(failed_nodes)} failing/erroring key test node(s)")
    if int(key_tests_exit_code) != 0:
        reasons.append(f"product key tests exited {key_tests_exit_code}")
    if pinned_files and not passed and not failed_nodes and parse_error is None:
        reasons.append("zero passed product key test cases")
    if unpassed_files:
        reasons.append(f"pinned guard file(s) had no passing case: {', '.join(unpassed_files)}")
    if int(agent_deploy_exit_code) != 0:
        reasons.append(f"Verify Agent Deployment exited {agent_deploy_exit_code}")
    return {
        "schema": CONSUMER_RECEIPT_SCHEMA, "commit_sha": plan["commit_sha"], "baseline_tag": plan["baseline_tag"],
        "product_commit": plan["product_commit"], "wheel_sha256": observed_wheel, "snapshot_sha256": snapshot_sha256,
        "proof_nonce": plan["proof_nonce"], "elapsed_s": round(max(0.0, float(elapsed_s)), 3),
        "collection_ok": int(collection_exit_code) == 0 and bool(collection_summary.strip()),
        "collection_summary": collection_summary.strip(),
        "key_tests_ok": (
            parse_error is None and not failed_nodes and int(key_tests_exit_code) == 0
            and not unpassed_files and (not pinned_files or passed > 0)
        ),
        "key_tests_files": pinned_files, "key_tests_passed": passed, "key_tests_skipped": len(skipped_nodes),
        "key_tests_skipped_nodes": skipped_nodes, "key_tests_failed_nodes": failed_nodes[:junit_results.SUMMARY_ROW_CAP],
        "agent_deploy_ok": int(agent_deploy_exit_code) == 0,
        "ok": not reasons, "failure_reason": "; ".join(reasons) if reasons else None,
    }


def _parse_consumer_acceptance(
    raw: object, *, expected_commit: str, expected_baseline: str, expected_product_commit: str,
    expected_wheel_sha256: str, expected_nonce: str, expected_snapshot_sha256: str, run_id: int,
) -> ConsumerAcceptanceProof:
    if not isinstance(raw, Mapping) or raw.get("schema") != CONSUMER_RECEIPT_SCHEMA:
        raise GitHubProofFailure("consumer acceptance receipt is missing or malformed", reason="invalid_consumer_receipt", run_id=run_id)
    for key, expected in (
        ("commit_sha", expected_commit), ("baseline_tag", expected_baseline),
        ("product_commit", expected_product_commit), ("wheel_sha256", expected_wheel_sha256), ("proof_nonce", expected_nonce),
    ):
        if raw.get(key) != expected:
            raise GitHubProofFailure(
                f"consumer acceptance {key} mismatch: got {raw.get(key)!r}, expected {expected!r}",
                reason=f"consumer_{key}_mismatch", run_id=run_id,
            )
    snap = str(raw.get("snapshot_sha256") or "")
    if snap and _HEX64.fullmatch(snap) is None:
        raise GitHubProofFailure("consumer acceptance snapshot_sha256 is invalid", reason="invalid_consumer_receipt", run_id=run_id)
    if expected_snapshot_sha256 and snap != expected_snapshot_sha256:
        raise GitHubProofFailure(
            f"consumer acceptance snapshot_sha256 mismatch: {snap} != {expected_snapshot_sha256}",
            reason="consumer_snapshot_mismatch", run_id=run_id,
        )
    if any(raw.get(flag) is not True for flag in ("ok", "collection_ok", "key_tests_ok", "agent_deploy_ok")):
        failed = raw.get("key_tests_failed_nodes")
        failed_nodes = [n for n in failed if isinstance(n, str)] if isinstance(failed, list) else []
        raise GitHubProofFailure(
            f"consumer acceptance failed: {raw.get('failure_reason') or 'unverified'}",
            reason="consumer_acceptance_failed", run_id=run_id, failed_nodes=failed_nodes,
        )
    collection_summary = str(raw.get("collection_summary") or "").strip()
    passed, skipped = raw.get("key_tests_passed"), raw.get("key_tests_skipped")
    if (
        not collection_summary
        or not isinstance(passed, int) or isinstance(passed, bool) or passed < 0
        or not isinstance(skipped, int) or isinstance(skipped, bool) or skipped < 0
    ):
        raise GitHubProofFailure("consumer acceptance counts or summary malformed", reason="invalid_consumer_receipt", run_id=run_id)
    raw_skip, raw_files = raw.get("key_tests_skipped_nodes"), raw.get("key_tests_files")
    return ConsumerAcceptanceProof(
        commit_sha=expected_commit, product_commit=expected_product_commit, wheel_sha256=expected_wheel_sha256,
        snapshot_sha256=snap, collection_summary=collection_summary,
        key_tests_passed=passed, key_tests_skipped=skipped,
        key_tests_skipped_nodes=tuple(n for n in raw_skip if isinstance(n, str)) if isinstance(raw_skip, list) else (),
        key_tests_files=tuple(p for p in raw_files if isinstance(p, str)) if isinstance(raw_files, list) else (),
        agent_deploy_ok=True,
    )


def aggregate_and_verify_receipts(
    *,
    plan: Mapping[str, object],
    shard_receipts: Sequence[Mapping[str, object]],
    repository: str,
    run_id: int,
    run_attempt: int = 1,
    run_head_sha: str = "",
    workflow_ref: str = "refs/heads/main",
    workflow: str = PROOF_WORKFLOW_PATH,
    prepare_elapsed_s: float = 0.0,
    consumer_receipt: Mapping[str, object] | None = None,
    require_consumer: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Verify all shard receipts against the plan and produce the aggregate proof receipt.

    Returns ``(receipt_dict, passed)``. The receipt is always structured so callers can inspect exact
    failure reasons and failing node IDs even when ``passed`` is ``False``.
    """
    _require_pattern(repository, _REPO, "repository")
    if not isinstance(run_id, int) or isinstance(run_id, bool) or run_id < 1:
        raise ValueError("run_id must be a positive integer")
    if not isinstance(run_attempt, int) or isinstance(run_attempt, bool) or run_attempt < 1:
        raise ValueError("run_attempt must be a positive integer")
    if run_head_sha:
        _require_pattern(run_head_sha, _HEX40, "run_head_sha")

    expected_commit = _require_pattern(plan.get("commit_sha"), _HEX40, "plan.commit_sha")
    expected_baseline = _require_pattern(plan.get("baseline_tag"), _TAG, "plan.baseline_tag")
    expected_product = _require_pattern(plan.get("product_commit"), _HEX40, "plan.product_commit")
    expected_wheel = _require_pattern(plan.get("wheel_sha256"), _HEX64, "plan.wheel_sha256")
    expected_nonce = _require_pattern(plan.get("proof_nonce"), _NONCE, "plan.proof_nonce")
    selected_raw = plan.get("selected_files")
    if not isinstance(selected_raw, list) or not all(isinstance(p, str) for p in selected_raw):
        raise ValueError("plan.selected_files must be a list of strings")
    selected_files = sorted(selected_raw)
    shard_count = plan.get("shard_count")
    if not isinstance(shard_count, int) or isinstance(shard_count, bool) or shard_count < 0:
        raise ValueError("plan.shard_count must be a non-negative integer")

    errors: list[str] = []
    if run_attempt != 1:
        errors.append(f"run_attempt must be 1 (reruns cannot clear a release failure), got {run_attempt}")
    if workflow_ref != "refs/heads/main":
        errors.append(f"workflow_ref must be 'refs/heads/main', got {workflow_ref!r}")
    failed_nodes: list[str] = []
    skipped_nodes: list[str] = []
    snapshot_digests: set[str] = set()
    seen_shards: set[int] = set()
    covered_files: list[str] = []
    total_passed = 0
    total_skipped = 0
    total_failed = 0
    total_errors = 0
    runner_minutes = max(1, math.ceil(max(0.0, prepare_elapsed_s) / 60.0)) if prepare_elapsed_s > 0 else 1

    for item in shard_receipts:
        if item.get("schema") != SHARD_RECEIPT_SCHEMA:
            errors.append(f"unexpected shard receipt schema: {item.get('schema')!r}")
            continue
        shard_num = item.get("shard")
        if not isinstance(shard_num, int) or isinstance(shard_num, bool) or not 1 <= shard_num <= max(1, shard_count):
            errors.append(f"invalid shard number: {shard_num!r}")
            continue
        if shard_num in seen_shards:
            errors.append(f"duplicate receipt for shard {shard_num}")
            continue
        seen_shards.add(shard_num)

        for field_name, expected_val in (
            ("commit_sha", expected_commit),
            ("baseline_tag", expected_baseline),
            ("product_commit", expected_product),
            ("wheel_sha256", expected_wheel),
            ("proof_nonce", expected_nonce),
        ):
            if item.get(field_name) != expected_val:
                errors.append(f"shard {shard_num} {field_name} mismatch: {item.get(field_name)!r} != {expected_val!r}")

        snap = item.get("snapshot_sha256", "")
        if not isinstance(snap, str) or (snap and _HEX64.fullmatch(snap) is None):
            errors.append(f"shard {shard_num} snapshot_sha256 is invalid")
        else:
            snapshot_digests.add(snap)

        files = item.get("files")
        if not isinstance(files, list) or not all(isinstance(p, str) for p in files):
            errors.append(f"shard {shard_num} files list is invalid")
        else:
            covered_files.extend(files)

        passed_n = item.get("passed", 0)
        skipped_n = item.get("skipped", 0)
        failed_n = item.get("failed", 0)
        error_n = item.get("errors", 0)
        exit_rc = item.get("exit_code", 1)
        elapsed_raw = item.get("elapsed_s", 0.0)
        if (
            not isinstance(passed_n, int) or isinstance(passed_n, bool) or passed_n < 0
            or not isinstance(skipped_n, int) or isinstance(skipped_n, bool) or skipped_n < 0
            or not isinstance(failed_n, int) or isinstance(failed_n, bool) or failed_n < 0
            or not isinstance(error_n, int) or isinstance(error_n, bool) or error_n < 0
        ):
            errors.append(f"shard {shard_num} counts are invalid")
            continue
        total_passed += passed_n
        total_skipped += skipped_n
        total_failed += failed_n
        total_errors += error_n
        if isinstance(elapsed_raw, (int, float)) and not isinstance(elapsed_raw, bool) and elapsed_raw >= 0:
            runner_minutes += max(1, math.ceil(float(elapsed_raw) / 60.0)) if elapsed_raw > 0 else 1

        raw_skipped = item.get("skipped_nodes")
        if isinstance(raw_skipped, list):
            skipped_nodes.extend(n for n in raw_skipped if isinstance(n, str) and n)

        nodes = item.get("failed_nodes")
        if isinstance(nodes, list):
            for node in nodes:
                if isinstance(node, str) and node and len(failed_nodes) < junit_results.SUMMARY_ROW_CAP:
                    failed_nodes.append(node)

        if exit_rc != 0 or item.get("ok") is not True or failed_n > 0 or error_n > 0:
            reason = item.get("failure_reason") or f"exit {exit_rc}"
            errors.append(f"shard {shard_num} failed: {reason}")

    if len(snapshot_digests) > 1:
        errors.append(f"shards produced inconsistent adoption snapshot SHA-256 values: {sorted(snapshot_digests)}")
    snapshot_sha256 = next(iter(snapshot_digests), "")

    expected_shards = set(range(1, shard_count + 1))
    missing_shards = sorted(expected_shards - seen_shards)
    if missing_shards:
        errors.append(f"missing shard receipt(s): {missing_shards}")

    if sorted(covered_files) != selected_files or len(covered_files) != len(selected_files):
        missing_files = sorted(set(selected_files) - set(covered_files))
        extra_files = sorted(set(covered_files) - set(selected_files))
        dup_count = len(covered_files) - len(set(covered_files))
        errors.append(
            f"file coverage mismatch (missing={len(missing_files)}, extra={len(extra_files)}, duplicates={dup_count})"
        )

    if selected_files and total_passed == 0 and not errors:
        errors.append("zero passed test cases across non-empty selection")

    consumer_payload: dict[str, Any] | None = None
    if consumer_receipt is not None:
        consumer_payload = dict(consumer_receipt)
        elapsed_c = consumer_receipt.get("elapsed_s", 0.0)
        if isinstance(elapsed_c, (int, float)) and not isinstance(elapsed_c, bool) and elapsed_c > 0:
            runner_minutes += max(1, math.ceil(float(elapsed_c) / 60.0))
        try:
            parsed_consumer = _parse_consumer_acceptance(
                consumer_receipt,
                expected_commit=expected_commit,
                expected_baseline=expected_baseline,
                expected_product_commit=expected_product,
                expected_wheel_sha256=expected_wheel,
                expected_nonce=expected_nonce,
                expected_snapshot_sha256=snapshot_sha256,
                run_id=run_id,
            )
            if not snapshot_sha256 and parsed_consumer.snapshot_sha256:
                snapshot_sha256 = parsed_consumer.snapshot_sha256
        except GitHubProofFailure as exc:
            errors.append(str(exc))
            for node in exc.failed_nodes:
                if len(failed_nodes) < junit_results.SUMMARY_ROW_CAP:
                    failed_nodes.append(node)
    elif require_consumer:
        errors.append("missing consumer-acceptance receipt")

    ok = not errors
    receipt: dict[str, Any] = {
        "schema": RECEIPT_SCHEMA,
        "repository": repository,
        "workflow": workflow,
        "workflow_ref": workflow_ref,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "run_head_sha": run_head_sha,
        "commit_sha": expected_commit,
        "baseline_tag": expected_baseline,
        "product_commit": expected_product,
        "wheel_sha256": expected_wheel,
        "snapshot_sha256": snapshot_sha256,
        "proof_nonce": expected_nonce,
        "shard_count": shard_count,
        "shards_verified": sorted(seen_shards),
        "selected_files": selected_files,
        "passed": total_passed,
        "skipped": total_skipped,
        "skipped_nodes": sorted(set(skipped_nodes)),
        "failed": total_failed,
        "errors": total_errors,
        "failed_nodes": failed_nodes,
        "runner_minutes": runner_minutes,
        "consumer_acceptance": consumer_payload,
        "ok": ok,
        "failure_reason": "; ".join(errors) if errors else None,
    }
    return receipt, ok


def validate_proof_receipt(
    receipt: Mapping[str, object],
    *,
    repository: str,
    run_id: int,
    run_event: str,
    run_conclusion: str,
    expected_commit: str,
    expected_baseline: str,
    expected_product_commit: str,
    expected_wheel_sha256: str,
    expected_nonce: str,
    expected_files: Sequence[str],
    run_attempt: int = 1,
    run_workflow_path: str = PROOF_WORKFLOW_PATH,
    run_head_sha: str = "",
    workflow: str = PROOF_WORKFLOW_PATH,
    run_created_at: dt.datetime | None = None,
    max_age_s: float | None = None,
    now: dt.datetime | None = None,
) -> tuple[int, int, int]:
    """Independently verify a downloaded GitHub proof receipt against host-side cut facts.

    Returns ``(passed_cases, skipped_cases, runner_minutes)`` or raises :class:`GitHubProofFailure`.
    """
    if max_age_s is not None:
        if max_age_s <= 0:
            raise ValueError(f"max_age_s must be positive, got {max_age_s!r}")
        if run_created_at is None:
            raise GitHubProofFailure(
                f"release proof run {run_id} is missing created_at timestamp for freshness check",
                reason="proof_stale",
                run_id=run_id,
            )
        ref_now = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)
        age_s = (ref_now - run_created_at.astimezone(dt.UTC)).total_seconds()
        if age_s > max_age_s or age_s < -_DISPATCH_CLOCK_SKEW_S:
            raise GitHubProofFailure(
                f"release proof run {run_id} age {age_s:.0f}s is outside freshness bound ({max_age_s:g}s)",
                reason="proof_stale",
                run_id=run_id,
            )
    if run_event != "workflow_dispatch":
        raise GitHubProofFailure(
            f"release proof run {run_id} event was {run_event!r}, expected 'workflow_dispatch'",
            reason="wrong_event",
            run_id=run_id,
        )
    if run_attempt != 1:
        raise GitHubProofFailure(
            f"release proof run {run_id} was attempt {run_attempt}, expected attempt 1 (reruns are not accepted)",
            reason="wrong_attempt",
            run_id=run_id,
        )
    if run_workflow_path != workflow:
        raise GitHubProofFailure(
            f"release proof run {run_id} workflow path was {run_workflow_path!r}, expected {workflow!r}",
            reason="wrong_workflow",
            run_id=run_id,
        )
    if receipt.get("schema") != RECEIPT_SCHEMA:
        raise GitHubProofFailure(
            f"release proof receipt schema {receipt.get('schema')!r} != {RECEIPT_SCHEMA!r}",
            reason="invalid_schema",
            run_id=run_id,
        )
    expected_fields: list[tuple[str, object]] = [
        ("repository", repository),
        ("workflow", workflow),
        ("workflow_ref", "refs/heads/main"),
        ("run_id", run_id),
        ("run_attempt", 1),
        ("commit_sha", expected_commit),
        ("baseline_tag", expected_baseline),
        ("product_commit", expected_product_commit),
        ("wheel_sha256", expected_wheel_sha256),
        ("proof_nonce", expected_nonce),
    ]
    if run_head_sha:
        expected_fields.append(("run_head_sha", run_head_sha))
    for key, expected in expected_fields:
        if receipt.get(key) != expected:
            raise GitHubProofFailure(
                f"release proof receipt {key} mismatch: got {receipt.get(key)!r}, expected {expected!r}",
                reason=f"{key}_mismatch",
                run_id=run_id,
            )

    failed_nodes_raw = receipt.get("failed_nodes")
    failed_nodes = [n for n in failed_nodes_raw if isinstance(n, str)] if isinstance(failed_nodes_raw, list) else []

    if receipt.get("ok") is not True or run_conclusion != "success":
        detail = str(receipt.get("failure_reason") or f"workflow conclusion={run_conclusion}")
        if failed_nodes:
            detail += ": " + ", ".join(failed_nodes[:junit_results.SUMMARY_ROW_CAP])
        raise GitHubProofFailure(
            f"GitHub release proof run {run_id} failed: {detail}",
            reason="proof_failed",
            run_id=run_id,
            failed_nodes=failed_nodes,
        )

    actual_files = receipt.get("selected_files")
    expected_sorted = sorted(expected_files)
    if not isinstance(actual_files, list) or sorted(actual_files) != expected_sorted or len(actual_files) != len(expected_sorted):
        raise GitHubProofFailure(
            f"release proof receipt selected_files does not match local selection "
            f"(receipt={len(actual_files) if isinstance(actual_files, list) else 'invalid'}, local={len(expected_sorted)})",
            reason="selection_mismatch",
            run_id=run_id,
        )

    shard_count = receipt.get("shard_count")
    shards_verified = receipt.get("shards_verified")
    if (
        not isinstance(shard_count, int)
        or isinstance(shard_count, bool)
        or shard_count < (1 if expected_sorted else 0)
        or shards_verified != list(range(1, shard_count + 1))
    ):
        raise GitHubProofFailure(
            f"release proof receipt shard verification incomplete: count={shard_count!r}, verified={shards_verified!r}",
            reason="incomplete_shards",
            run_id=run_id,
        )

    passed = receipt.get("passed")
    skipped = receipt.get("skipped")
    failed = receipt.get("failed")
    errors = receipt.get("errors")
    runner_minutes = receipt.get("runner_minutes")
    if (
        not isinstance(passed, int) or isinstance(passed, bool) or passed < 0
        or not isinstance(skipped, int) or isinstance(skipped, bool) or skipped < 0
        or not isinstance(failed, int) or isinstance(failed, bool) or failed < 0
        or not isinstance(errors, int) or isinstance(errors, bool) or errors < 0
        or not isinstance(runner_minutes, int) or isinstance(runner_minutes, bool) or runner_minutes < 0
    ):
        raise GitHubProofFailure(
            "release proof receipt counts are malformed",
            reason="invalid_counts",
            run_id=run_id,
        )
    if failed > 0 or errors > 0:
        raise GitHubProofFailure(
            f"release proof receipt reports {failed} failure(s) and {errors} error(s)",
            reason="test_failures",
            run_id=run_id,
            failed_nodes=failed_nodes,
        )
    if expected_sorted and passed == 0:
        raise GitHubProofFailure(
            "release proof receipt reported zero passed test cases for non-empty selection",
            reason="zero_passed",
            run_id=run_id,
        )
    return passed, skipped, runner_minutes


def _default_run_gh(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        list(argv), capture_output=True, text=True, timeout=timeout, check=False,
    )


def _default_sleep(seconds: float) -> None:
    time.sleep(seconds)  # nosemgrep: python.lang.best-practice.arbitrary-sleep


def _any_test_shard_started(jobs: Sequence[Mapping[str, object]]) -> bool:
    """Whether any product-tests shard or consumer-acceptance job has started running (disallowing local fallback)."""
    for job in jobs:
        name = str(job.get("name") or "")
        if not (name.startswith("Product tests") or name.startswith("Consumer acceptance")):
            continue
        status = str(job.get("status") or "")
        conclusion = job.get("conclusion")
        if conclusion == "skipped":
            continue
        if status == "in_progress" or (status == "completed" and conclusion != "skipped"):
            return True
    return False


def _cancel_and_confirm_no_shard_started(
    *,
    repository: str,
    run_id: int,
    run_gh: Callable[[Sequence[str], float], subprocess.CompletedProcess[str]],
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = _default_sleep,
    poll_interval_s: float = POLL_INTERVAL_S,
    confirm_timeout_s: float = _CANCEL_CONFIRM_TIMEOUT_S,
) -> tuple[bool, bool]:
    """Cancel ``run_id`` and poll until completed/cancelled. Returns ``(cancelled_confirmed, any_shard_started)``."""
    with suppress(subprocess.SubprocessError, OSError):
        run_gh(["gh", "run", "cancel", str(run_id), "-R", repository], _GH_COMMAND_TIMEOUT_S)
    deadline = monotonic() + float(confirm_timeout_s)
    shard_started = False
    while True:
        try:
            viewed = run_gh(
                ["gh", "run", "view", str(run_id), "-R", repository, "--json", "status,conclusion,jobs"],
                _GH_COMMAND_TIMEOUT_S,
            )
        except (subprocess.SubprocessError, OSError):
            viewed = None
        if viewed is not None and viewed.returncode == 0:
            try:
                data = json_depth.loads(viewed.stdout, max_depth=_JSON_DEPTH)
            except ValueError:
                data = None
            if isinstance(data, dict):
                raw_jobs = data.get("jobs")
                jobs = [j for j in raw_jobs if isinstance(j, Mapping)] if isinstance(raw_jobs, list) else []
                if _any_test_shard_started(jobs):
                    shard_started = True
                status = str(data.get("status") or "")
                conclusion = str(data.get("conclusion") or "")
                if status == "completed":
                    return conclusion == "cancelled", shard_started
        now_m = monotonic()
        if now_m >= deadline:
            return False, shard_started
        sleep(min(poll_interval_s, max(0.0, deadline - now_m)))


def parse_proof_title(title: str, *, expected_commit: str) -> str | None:
    """Extract the proof nonce from ``Release proof <commit_sha> (<nonce>)``, or ``None`` if foreign."""
    prefix = f"Release proof {expected_commit} ("
    if not title.startswith(prefix) or not title.endswith(")"):
        return None
    nonce = title[len(prefix):-1]
    return nonce if _NONCE.fullmatch(nonce) is not None else None


def pre_cut_record_path(commit_sha: str, *, state_root: Path) -> Path:
    """Path for the local pre-cut hint JSON for ``commit_sha`` under ``state_root``."""
    _require_pattern(commit_sha, _HEX40, "commit_sha")
    return state_paths.batch_state_path("release-pre-cut", root=state_root) / f"{commit_sha}.json"


def _write_private_json(path: Path, payload: Mapping[str, object], *, max_bytes: int, indent: int | None = None) -> Path:
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    parent_stat = os.lstat(parent)
    if not stat.S_ISDIR(parent_stat.st_mode) or parent_stat.st_uid != os.geteuid() or (stat.S_IMODE(parent_stat.st_mode) & 0o022):
        raise OSError(f"unsafe private state directory ownership or permissions: {parent}")
    encoded = (json.dumps(dict(payload), indent=indent, sort_keys=True) + "\n").encode("utf-8")
    if len(encoded) > max_bytes:
        raise ValueError(f"private JSON payload exceeds {max_bytes} bytes")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=parent)
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink()
        raise
    return path


def _read_private_json(path: Path, *, max_bytes: int) -> dict[str, Any] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return None
    fd_owned = True
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or (stat.S_IMODE(info.st_mode) & 0o077)
            or info.st_size > max_bytes
        ):
            return None
        fd_owned = False
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(max_bytes + 1)
    except OSError:
        return None
    finally:
        if fd_owned:
            with suppress(OSError):
                os.close(fd)
    if len(raw) > max_bytes:
        return None
    try:
        loaded = json_depth.loads(raw.decode("utf-8"), max_depth=_JSON_DEPTH)
    except (UnicodeDecodeError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def write_pre_cut_record(path: Path, payload: Mapping[str, object]) -> Path:
    """Atomically write a private (0600) local pre-cut hint record. Never trusted as proof alone."""
    return _write_private_json(path, payload, max_bytes=_PRE_CUT_MAX_BYTES, indent=2)


def read_pre_cut_record(
    commit_sha: str,
    *,
    state_root: Path,
    max_age_s: float = DEFAULT_PROOF_MAX_AGE_S,
    utc_now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
) -> dict[str, Any] | None:
    """Read a fresh, private local pre-cut hint for ``commit_sha``; return ``None`` if absent, unsafe, or stale."""
    try:
        path = pre_cut_record_path(commit_sha, state_root=state_root)
    except ValueError:
        return None
    loaded = _read_private_json(path, max_bytes=_PRE_CUT_MAX_BYTES)
    if not loaded or loaded.get("schema") != PRE_CUT_PROOF_SCHEMA or loaded.get("commit_sha") != commit_sha:
        return None
    recorded_at = _parse_iso_utc(loaded.get("updated_at") or loaded.get("created_at"))
    if recorded_at is None:
        return None
    age_s = (utc_now().astimezone(dt.UTC) - recorded_at).total_seconds()
    if age_s > max_age_s or age_s < -_DISPATCH_CLOCK_SKEW_S:
        return None
    return loaded


def snapshot_fingerprint(
    *, commit_sha: str, wheel_sha256: str, product_commit: str, pyproject_sha256: str,
) -> str:
    """Deterministic fingerprint keying a cached adoption snapshot to candidate wheel and product inputs."""
    _require_pattern(commit_sha, _HEX40, "commit_sha")
    _require_pattern(wheel_sha256, _HEX64, "wheel_sha256")
    _require_pattern(product_commit, _HEX40, "product_commit")
    _require_pattern(pyproject_sha256, _HEX64, "pyproject_sha256")
    material = f"{commit_sha}\n{wheel_sha256}\n{product_commit}\n{pyproject_sha256}\n".encode()
    return hashlib.sha256(material).hexdigest()


def snapshot_cache_path(fingerprint: str, *, state_root: Path) -> Path:
    _require_pattern(fingerprint, _HEX64, "snapshot_fingerprint")
    return state_paths.batch_state_path("release-cache", "snapshots", root=state_root) / f"{fingerprint}.json"


def write_snapshot_cache(
    *, fingerprint: str, output: str, rendered: str, state_root: Path,
) -> tuple[Path, str]:
    """Atomically store a private (0600) fingerprint-keyed adoption snapshot and return ``(path, sha256)``."""
    digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    path = snapshot_cache_path(fingerprint, state_root=state_root)
    _write_private_json(
        path,
        {
            "schema": SNAPSHOT_CACHE_SCHEMA,
            "fingerprint": fingerprint,
            "output": output,
            "snapshot_sha256": digest,
            "rendered": rendered,
        },
        max_bytes=_SNAPSHOT_CACHE_MAX_BYTES,
    )
    return path, digest


def read_snapshot_cache(
    *, fingerprint: str, expected_output: str, state_root: Path,
) -> tuple[str, str] | None:
    """Read and integrity-check a cached adoption snapshot; return ``(rendered, sha256)`` or ``None``."""
    try:
        path = snapshot_cache_path(fingerprint, state_root=state_root)
    except ValueError:
        return None
    loaded = _read_private_json(path, max_bytes=_SNAPSHOT_CACHE_MAX_BYTES)
    if (
        not loaded
        or loaded.get("schema") != SNAPSHOT_CACHE_SCHEMA
        or loaded.get("fingerprint") != fingerprint
        or loaded.get("output") != expected_output
    ):
        return None
    rendered = loaded.get("rendered")
    recorded_sha = loaded.get("snapshot_sha256")
    if not isinstance(rendered, str) or not isinstance(recorded_sha, str) or _HEX64.fullmatch(recorded_sha) is None:
        return None
    actual_sha = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    return (rendered, actual_sha) if actual_sha == recorded_sha else None


def _run_int_id(run: Mapping[str, object]) -> int | None:
    raw = run.get("id") or run.get("databaseId")
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else None


def _run_attempt(run: Mapping[str, object]) -> int:
    raw = run.get("run_attempt") or run.get("attempt")
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1 else 1


def _build_verified_result(
    *, receipt: Mapping[str, object], repository: str, run_id: int, run_url: str, run_event: str,
    run_conclusion: str, run_attempt: int, run_workflow_path: str, run_head_sha: str,
    run_created_at: dt.datetime | None, expected_commit: str, expected_baseline: str,
    expected_product_commit: str, expected_wheel_sha256: str, expected_nonce: str,
    expected_files: Sequence[str], jobs: Sequence[Mapping[str, object]], wall_seconds: float,
    reused: bool, max_age_s: float | None = None, now: dt.datetime | None = None,
) -> GitHubProofResult:
    passed_cases, skipped_cases, receipt_minutes = validate_proof_receipt(
        receipt, repository=repository, run_id=run_id, run_event=run_event, run_conclusion=run_conclusion,
        expected_commit=expected_commit, expected_baseline=expected_baseline,
        expected_product_commit=expected_product_commit, expected_wheel_sha256=expected_wheel_sha256,
        expected_nonce=expected_nonce, expected_files=expected_files, run_attempt=run_attempt,
        run_workflow_path=run_workflow_path, run_head_sha=run_head_sha, run_created_at=run_created_at,
        max_age_s=max_age_s, now=now,
    )
    job_minutes = compute_job_runner_minutes(jobs)
    raw_shards = receipt.get("shard_count")
    shards = raw_shards if isinstance(raw_shards, int) and not isinstance(raw_shards, bool) else 0
    raw_skipped = receipt.get("skipped_nodes")
    snapshot_sha = str(receipt.get("snapshot_sha256") or "")
    raw_consumer = receipt.get("consumer_acceptance")
    consumer_proof = (
        _parse_consumer_acceptance(
            raw_consumer,
            expected_commit=expected_commit,
            expected_baseline=expected_baseline,
            expected_product_commit=expected_product_commit,
            expected_wheel_sha256=expected_wheel_sha256,
            expected_nonce=expected_nonce,
            expected_snapshot_sha256=snapshot_sha,
            run_id=run_id,
        )
        if raw_consumer is not None
        else None
    )
    return GitHubProofResult(
        run_id=run_id, run_url=run_url, shards=shards,
        selected_files=tuple(sorted(expected_files)), passed_cases=passed_cases, skipped_cases=skipped_cases,
        wall_seconds=round(max(0.0, wall_seconds), 2),
        runner_minutes=job_minutes if job_minutes > 0 else receipt_minutes,
        wheel_sha256=expected_wheel_sha256, commit_sha=expected_commit,
        product_commit=expected_product_commit, baseline_tag=expected_baseline, proof_nonce=expected_nonce,
        run_attempt=run_attempt, run_head_sha=run_head_sha,
        snapshot_sha256=snapshot_sha,
        skipped_nodes=tuple(n for n in raw_skipped if isinstance(n, str)) if isinstance(raw_skipped, list) else (),
        reused=reused,
        consumer_acceptance=consumer_proof,
    )


def _gh_json_call(
    run_gh: Callable[[Sequence[str], float], subprocess.CompletedProcess[str]], argv: Sequence[str],
) -> object:
    try:
        proc = run_gh(argv, _GH_COMMAND_TIMEOUT_S)
    except (subprocess.SubprocessError, OSError):
        return None
    if proc.returncode != 0:
        return None
    try:
        return json_depth.loads(proc.stdout, max_depth=_JSON_DEPTH)
    except ValueError:
        return None


def is_hinted_run_reusable(
    *, repository: str, run_id: int, commit_sha: str, max_age_s: float = DEFAULT_PROOF_MAX_AGE_S,
    run_gh: Callable[[Sequence[str], float], subprocess.CompletedProcess[str]] | None = None,
    utc_now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
) -> bool:
    """True only if ``run_id`` is a fresh attempt-1 main workflow_dispatch run that succeeded or is still running."""
    run_obj = _gh_json_call(run_gh or _default_run_gh, ["gh", "api", f"repos/{repository}/actions/runs/{run_id}"])
    if not isinstance(run_obj, dict) or _run_int_id(run_obj) != run_id:
        return False
    title = str(run_obj.get("display_title") or run_obj.get("displayTitle") or "")
    if (
        str(run_obj.get("event") or "") != "workflow_dispatch"
        or (run_obj.get("head_branch") or run_obj.get("headBranch")) != "main"
        or str(run_obj.get("path") or PROOF_WORKFLOW_PATH) != PROOF_WORKFLOW_PATH
        or parse_proof_title(title, expected_commit=commit_sha) is None
        or _run_attempt(run_obj) != 1
    ):
        return False
    created_at = _parse_iso_utc(run_obj.get("created_at") or run_obj.get("createdAt"))
    if created_at is None:
        return False
    age_s = (utc_now().astimezone(dt.UTC) - created_at).total_seconds()
    if age_s > max_age_s or age_s < -_DISPATCH_CLOCK_SKEW_S:
        return False
    status = str(run_obj.get("status") or "")
    return status != "completed" or str(run_obj.get("conclusion") or "") == "success"


def find_or_verify_existing_github_proof(
    *,
    repository: str,
    commit_sha: str,
    baseline_tag: str,
    product_commit: str,
    wheel_sha256: str,
    expected_files: Sequence[str],
    work_dir: Path,
    preferred_run_id: int | None = None,
    require_existing: bool = False,
    max_age_s: float = DEFAULT_PROOF_MAX_AGE_S,
    say: Callable[[str], None] | None = None,
    run_gh: Callable[[Sequence[str], float], subprocess.CompletedProcess[str]] = _default_run_gh,
    monotonic: Callable[[], float] = time.monotonic,
    utc_now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
) -> tuple[GitHubProofResult | None, Mapping[str, object] | None]:
    """Check GitHub for an existing proof run matching ``(commit_sha, wheel_sha256, product_commit)``.

    Returns ``(verified_result, None)`` when a fresh attempt-1 green proof is verified,
    ``(None, in_progress_run)`` when a fresh matching run is still in progress or queued,
    or ``(None, None)`` when no matching run exists yet (and ``require_existing`` is False).

    Raises :class:`GitHubProofFailure` on a red proof for the same target, a wheel SHA-256
    mismatch on the same commit, a rerun attempt, a foreign or missing-receipt proof, or a
    missing/stale proof when ``require_existing`` is True.
    """
    _require_pattern(repository, _REPO, "repository")
    _require_pattern(commit_sha, _HEX40, "commit_sha")
    _require_pattern(baseline_tag, _TAG, "baseline_tag")
    _require_pattern(product_commit, _HEX40, "product_commit")
    _require_pattern(wheel_sha256, _HEX64, "wheel_sha256")
    if max_age_s <= 0:
        raise ValueError(f"max_age_s must be positive, got {max_age_s!r}")
    log = say or (lambda _msg: None)
    started_wall = monotonic()
    now_utc = utc_now().astimezone(dt.UTC)

    candidates: list[tuple[Mapping[str, object], bool]] = []
    seen_ids: set[int] = set()

    if preferred_run_id is not None:
        run_obj = _gh_json_call(run_gh, ["gh", "api", f"repos/{repository}/actions/runs/{preferred_run_id}"])
        if isinstance(run_obj, dict) and (rid := _run_int_id(run_obj)) is not None:
            candidates.append((run_obj, True))
            seen_ids.add(rid)
        elif require_existing:
            raise GitHubProofFailure(
                f"pre-cut GitHub proof run {preferred_run_id} could not be read from GitHub",
                reason="preferred_run_unreadable", run_id=preferred_run_id,
            )

    if not (preferred_run_id is not None and require_existing):
        payload = _gh_json_call(
            run_gh,
            ["gh", "api", f"repos/{repository}/actions/workflows/{PROOF_WORKFLOW_FILE}/runs?event=workflow_dispatch&per_page=20"],
        )
        raw_runs = payload.get("workflow_runs", []) if isinstance(payload, dict) else []
        if isinstance(raw_runs, list):
            matching = [
                r for r in raw_runs
                if isinstance(r, Mapping) and (rid := _run_int_id(r)) is not None and rid not in seen_ids
                and parse_proof_title(str(r.get("display_title") or r.get("displayTitle") or ""), expected_commit=commit_sha) is not None
            ]
            for run_obj in sorted(matching, key=lambda r: _run_int_id(r) or 0, reverse=True):
                rid = _run_int_id(run_obj)
                if rid is not None:
                    seen_ids.add(rid)
                    candidates.append((run_obj, False))

    for run_obj, explicit in candidates:
        run_id = _run_int_id(run_obj)
        if run_id is None:
            continue
        run_event = str(run_obj.get("event") or "")
        head_branch = run_obj.get("head_branch") or run_obj.get("headBranch")
        run_workflow_path = str(run_obj.get("path") or PROOF_WORKFLOW_PATH)
        run_head_sha = str(run_obj.get("head_sha") or run_obj.get("headSha") or "")
        run_attempt = _run_attempt(run_obj)
        run_status = str(run_obj.get("status") or "")
        run_conclusion = str(run_obj.get("conclusion") or "")
        run_url = str(run_obj.get("html_url") or run_obj.get("url") or "")
        title = str(run_obj.get("display_title") or run_obj.get("displayTitle") or "")
        title_nonce = parse_proof_title(title, expected_commit=commit_sha)
        created_at = _parse_iso_utc(run_obj.get("created_at") or run_obj.get("createdAt"))

        if run_event != "workflow_dispatch" or head_branch != "main" or run_workflow_path != PROOF_WORKFLOW_PATH or title_nonce is None:
            if explicit:
                raise GitHubProofFailure(
                    f"GitHub run {run_id} is foreign to release proof {commit_sha[:12]} "
                    f"(event={run_event!r}, branch={head_branch!r}, path={run_workflow_path!r})",
                    reason="foreign_proof", run_id=run_id,
                )
            continue

        age_s = None if created_at is None else (now_utc - created_at).total_seconds()
        stale_reason = (
            "missing created_at" if age_s is None
            else f"age {age_s:.0f}s exceeds freshness bound {max_age_s:g}s"
            if (age_s > max_age_s or age_s < -_DISPATCH_CLOCK_SKEW_S) else None
        )
        if stale_reason is not None:
            if explicit and require_existing:
                raise GitHubProofFailure(f"pre-cut GitHub proof run {run_id} is stale ({stale_reason})", reason="proof_stale", run_id=run_id)
            log(f"product tests on GitHub: ignoring stale run {run_id} ({stale_reason})")
            continue

        if run_status != "completed":
            if explicit and require_existing:
                raise GitHubProofFailure(
                    f"pre-cut GitHub proof run {run_id} is not completed yet (status={run_status!r})",
                    reason="proof_incomplete", run_id=run_id,
                )
            if not explicit:
                # An unhinted in-flight run's product_commit is unknown until it finishes; dispatch for this checkout.
                log(f"product tests on GitHub: skipping unhinted in-progress run {run_id} ({run_status})")
                continue
            log(f"product tests on GitHub: attaching to in-progress pre-cut run {run_id} ({run_status})")
            return None, run_obj

        validate_kw: dict[str, Any] = {
            "repository": repository, "run_id": run_id, "run_event": run_event, "run_conclusion": run_conclusion,
            "expected_commit": commit_sha, "expected_baseline": baseline_tag,
            "expected_product_commit": product_commit, "expected_wheel_sha256": wheel_sha256,
            "expected_nonce": title_nonce, "expected_files": expected_files, "run_attempt": run_attempt,
            "run_workflow_path": run_workflow_path, "run_head_sha": run_head_sha,
            "run_created_at": created_at, "max_age_s": max_age_s, "now": now_utc,
        }

        receipt = _try_download_receipt(repository=repository, run_id=run_id, work_dir=work_dir, run_gh=run_gh)
        if run_conclusion in _INFRA_CONCLUSIONS:
            if (receipt is not None and receipt.get("wheel_sha256") == wheel_sha256
                    and receipt.get("product_commit") == product_commit and receipt.get("baseline_tag") == baseline_tag
                    and (receipt.get("failed", 0) or receipt.get("errors", 0))):
                validate_proof_receipt(receipt, **validate_kw)
            if explicit and require_existing:
                raise GitHubProofFailure(f"pre-cut GitHub proof run {run_id} ended with {run_conclusion!r}", reason=f"github_{run_conclusion}", run_id=run_id)
            continue

        if run_attempt != 1:
            if explicit or (receipt is not None and receipt.get("commit_sha") == commit_sha
                            and (receipt.get("wheel_sha256") == wheel_sha256 or receipt.get("product_commit") == product_commit)):
                raise GitHubProofFailure(
                    f"GitHub proof run {run_id} was attempt {run_attempt}, expected attempt 1 (reruns are not accepted)",
                    reason="wrong_attempt", run_id=run_id,
                )
            continue

        if run_conclusion != "success":
            if receipt is None:
                raise GitHubProofFailure(
                    f"existing GitHub release proof run {run_id} for {commit_sha[:12]} failed ({run_conclusion}) without a receipt; stopping cut",
                    reason="red_proof_no_receipt", run_id=run_id,
                )
            if receipt.get("wheel_sha256") != wheel_sha256:
                raise GitHubProofFailure(
                    f"existing GitHub proof run {run_id} wheel_sha256 mismatch: got {receipt.get('wheel_sha256')!r}, expected {wheel_sha256!r}",
                    reason="wheel_sha256_mismatch", run_id=run_id,
                )
            if explicit or (receipt.get("product_commit") == product_commit and receipt.get("baseline_tag") == baseline_tag):
                validate_proof_receipt(receipt, **validate_kw)
            continue

        # Completed with conclusion == "success" and run_attempt == 1.
        if receipt is None:
            raise GitHubProofFailure(f"GitHub proof run {run_id} succeeded without uploading {RECEIPT_ARTIFACT}", reason="missing_receipt", run_id=run_id)
        if receipt.get("wheel_sha256") != wheel_sha256:
            raise GitHubProofFailure(
                f"GitHub proof run {run_id} wheel_sha256 mismatch for commit {commit_sha[:12]}: got {receipt.get('wheel_sha256')!r}, expected {wheel_sha256!r}",
                reason="wheel_sha256_mismatch", run_id=run_id,
            )
        if not explicit and (receipt.get("product_commit") != product_commit or receipt.get("baseline_tag") != baseline_tag):
            log(f"product tests on GitHub: skipping run {run_id} for different product/baseline")
            continue

        view_data = _gh_json_call(run_gh, ["gh", "run", "view", str(run_id), "-R", repository, "--json", "jobs,url"])
        jobs: list[Mapping[str, object]] = []
        if isinstance(view_data, dict):
            run_url = str(view_data.get("url") or run_url)
            if isinstance(view_data.get("jobs"), list):
                jobs = [j for j in view_data["jobs"] if isinstance(j, Mapping)]

        result = _build_verified_result(
            receipt=receipt, repository=repository, run_id=run_id, run_url=run_url, run_event=run_event,
            run_conclusion=run_conclusion, run_attempt=run_attempt, run_workflow_path=run_workflow_path,
            run_head_sha=run_head_sha, run_created_at=created_at, expected_commit=commit_sha,
            expected_baseline=baseline_tag, expected_product_commit=product_commit,
            expected_wheel_sha256=wheel_sha256, expected_nonce=title_nonce, expected_files=expected_files,
            jobs=jobs, wall_seconds=monotonic() - started_wall, reused=True, max_age_s=max_age_s, now=now_utc,
        )
        log(f"product tests on GitHub: verified existing pre-cut run {run_id} in {result.wall_seconds:.1f}s")
        return result, None

    if require_existing:
        raise GitHubProofFailure(
            f"no valid pre-cut GitHub proof found for commit {commit_sha[:12]} and wheel {wheel_sha256[:12]}",
            reason="missing_proof",
        )
    return None, None


def _find_matching_run(
    runs: Sequence[Mapping[str, object]],
    *,
    proof_nonce: str,
    dispatched_at: dt.datetime,
    expected_branch: str = "main",
) -> Mapping[str, object] | None:
    cutoff = dispatched_at - dt.timedelta(seconds=_DISPATCH_CLOCK_SKEW_S)
    for run in runs:
        if run.get("event") != "workflow_dispatch":
            continue
        head_branch = run.get("head_branch") or run.get("headBranch")
        if head_branch is not None and head_branch != expected_branch:
            continue
        title = str(run.get("display_title") or run.get("displayTitle") or "")
        if proof_nonce not in title:
            continue
        created = _parse_iso_utc(run.get("created_at") or run.get("createdAt"))
        if created is not None and created < cutoff:
            continue
        return run
    return None


def _try_download_receipt(
    *,
    repository: str,
    run_id: int,
    work_dir: Path,
    run_gh: Callable[[Sequence[str], float], subprocess.CompletedProcess[str]],
) -> dict[str, Any] | None:
    dest = work_dir / f"github-proof-receipt-{run_id}"
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.mkdir(parents=True, exist_ok=True)
    dl = run_gh(
        ["gh", "run", "download", str(run_id), "-R", repository, "--name", RECEIPT_ARTIFACT, "--dir", str(dest)],
        _GH_DOWNLOAD_TIMEOUT_S,
    )
    if dl.returncode != 0:
        return None
    receipt_file = dest / f"{RECEIPT_ARTIFACT}.json"
    if not receipt_file.is_file():
        return None
    try:
        loaded = json_depth.loads(receipt_file.read_text(encoding="utf-8"), max_depth=_JSON_DEPTH)
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def run_github_product_tests(
    *,
    repository: str,
    commit_sha: str,
    baseline_tag: str,
    product_commit: str,
    wheel_sha256: str,
    expected_files: Sequence[str],
    work_dir: Path,
    workflow_ref: str = "main",
    shards: int = DEFAULT_SHARDS,
    startup_timeout_s: float = STARTUP_TIMEOUT_S,
    run_timeout_s: float = RUN_TIMEOUT_S,
    poll_interval_s: float = POLL_INTERVAL_S,
    reuse_existing: bool = False,
    require_existing: bool = False,
    preferred_run_id: int | None = None,
    max_age_s: float = DEFAULT_PROOF_MAX_AGE_S,
    on_run_started: Callable[[int, str], None] | None = None,
    say: Callable[[str], None] | None = None,
    run_gh: Callable[[Sequence[str], float], subprocess.CompletedProcess[str]] = _default_run_gh,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = _default_sleep,
    utc_now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    nonce_factory: Callable[[], str] = lambda: secrets.token_hex(16),
) -> GitHubProofResult:
    """Verify an existing GitHub proof or dispatch ``release-proof.yml``, or raise fallback/failure."""
    _require_pattern(repository, _REPO, "repository")
    _require_pattern(commit_sha, _HEX40, "commit_sha")
    _require_pattern(baseline_tag, _TAG, "baseline_tag")
    _require_pattern(product_commit, _HEX40, "product_commit")
    _require_pattern(wheel_sha256, _HEX64, "wheel_sha256")
    if workflow_ref != "main":
        raise ValueError(f"workflow_ref must be 'main', got {workflow_ref!r}")
    effective_shards = max(1, min(int(shards), MAX_SHARDS, max(1, len(expected_files))))
    log = say or (lambda _msg: None)

    started_wall = monotonic()
    attached_run: Mapping[str, object] | None = None
    if reuse_existing or require_existing or preferred_run_id is not None:
        existing, attached_run = find_or_verify_existing_github_proof(
            repository=repository, commit_sha=commit_sha, baseline_tag=baseline_tag,
            product_commit=product_commit, wheel_sha256=wheel_sha256, expected_files=expected_files,
            work_dir=work_dir, preferred_run_id=preferred_run_id, require_existing=require_existing,
            max_age_s=max_age_s, say=say, run_gh=run_gh, monotonic=monotonic, utc_now=utc_now,
        )
        if existing is not None:
            return existing

    run_id: int | None = None
    run_url = ""
    run_event = "workflow_dispatch"
    run_status = "queued"
    run_conclusion = ""
    run_attempt = 1
    run_head_sha = ""
    run_workflow_path = PROOF_WORKFLOW_PATH
    run_created_at: dt.datetime | None = None
    reused_attached = False

    if attached_run is not None:
        title = str(attached_run.get("display_title") or attached_run.get("displayTitle") or "")
        attached_nonce = parse_proof_title(title, expected_commit=commit_sha)
        attached_id = _run_int_id(attached_run)
        if attached_nonce is not None and attached_id is not None:
            proof_nonce = attached_nonce
            run_id = attached_id
            run_url = str(attached_run.get("html_url") or attached_run.get("url") or "")
            run_event = str(attached_run.get("event") or "workflow_dispatch")
            run_status = str(attached_run.get("status") or "queued")
            run_conclusion = str(attached_run.get("conclusion") or "")
            run_attempt = _run_attempt(attached_run)
            run_head_sha = str(attached_run.get("head_sha") or attached_run.get("headSha") or "")
            raw_path = attached_run.get("path")
            if isinstance(raw_path, str) and raw_path:
                run_workflow_path = raw_path
            run_created_at = _parse_iso_utc(attached_run.get("created_at") or attached_run.get("createdAt"))
            dispatched_at = run_created_at or utc_now()
            reused_attached = True
        else:
            attached_run = None

    if attached_run is None:
        proof_nonce = _require_pattern(nonce_factory(), _NONCE, "proof_nonce")
        dispatched_at = utc_now()
        from lu_machinery.opsec.prepublish import PublishBlocked
        from lu_machinery.publish.github import publish

        try:
            dispatched = publish(
                "workflow-run", repo=repository, workflow=PROOF_WORKFLOW_FILE, ref=workflow_ref,
                inputs={
                    "commit_sha": commit_sha, "baseline_tag": baseline_tag, "product_commit": product_commit,
                    "wheel_sha256": wheel_sha256, "shards": str(effective_shards), "proof_nonce": proof_nonce,
                },
                runner=None if run_gh is _default_run_gh else lambda argv, **_: run_gh(argv, _GH_COMMAND_TIMEOUT_S),
                capture_output=True, text=True, timeout=_GH_COMMAND_TIMEOUT_S,
            )
        except PublishBlocked:
            raise GitHubProofFallback(
                f"publisher refused workflow_dispatch for {PROOF_WORKFLOW_FILE}",
                reason="dispatch_refused",
                waited_s=round(max(0.0, monotonic() - started_wall), 1),
            ) from None
        except (subprocess.SubprocessError, OSError) as exc:
            raise GitHubProofFallback(
                f"could not dispatch {PROOF_WORKFLOW_FILE} on GitHub ({type(exc).__name__})",
                reason="dispatch_error",
                waited_s=round(max(0.0, monotonic() - started_wall), 1),
            ) from None
        if dispatched.returncode != 0:
            raise GitHubProofFallback(
                f"GitHub refused workflow_dispatch for {PROOF_WORKFLOW_FILE} (exit {dispatched.returncode})",
                reason="dispatch_refused",
                waited_s=round(max(0.0, monotonic() - started_wall), 1),
            )
        log(
            f"product tests on GitHub: dispatched {PROOF_WORKFLOW_FILE} "
            f"({effective_shards} shard(s), nonce {proof_nonce[:8]}, wheel {wheel_sha256[:12]})"
        )

    def _cancel_best_effort(target_run_id: int) -> None:
        with suppress(subprocess.SubprocessError, OSError):
            run_gh(["gh", "run", "cancel", str(target_run_id), "-R", repository], _GH_COMMAND_TIMEOUT_S)

    notified_run_id = False

    def _notify_started(observed_id: int) -> None:
        nonlocal notified_run_id
        if not notified_run_id and on_run_started is not None:
            notified_run_id = True
            with suppress(OSError, ValueError):
                on_run_started(observed_id, proof_nonce)

    if run_id is not None:
        _notify_started(run_id)

    # Phase 1: wait up to startup_timeout_s (AC-05: 60s) for the run to appear AND leave queued state.
    start_deadline = started_wall + float(startup_timeout_s)
    last_list_succeeded = False

    while run_id is None or run_status in _QUEUED_STATUSES:
        last_list_succeeded = False
        try:
            listed = run_gh(
                ["gh", "api", f"repos/{repository}/actions/workflows/{PROOF_WORKFLOW_FILE}/runs?event=workflow_dispatch&per_page=20"],
                _GH_COMMAND_TIMEOUT_S,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            if monotonic() >= start_deadline:
                waited_s = round(max(0.0, monotonic() - started_wall), 1)
                if run_id is not None:
                    confirmed, shard_started = _cancel_and_confirm_no_shard_started(
                        repository=repository,
                        run_id=run_id,
                        run_gh=run_gh,
                        monotonic=monotonic,
                        sleep=sleep,
                        poll_interval_s=poll_interval_s,
                    )
                    if shard_started:
                        raise GitHubProofFailure(
                            f"GitHub run {run_id} already started a product-test shard before fallback cancellation",
                            reason="shard_already_started",
                            run_id=run_id,
                        ) from exc
                    if not confirmed:
                        raise GitHubProofFailure(
                            f"GitHub run {run_id} could not be safely cancelled before test shards started",
                            reason="cancel_unconfirmed",
                            run_id=run_id,
                        ) from exc
                    raise GitHubProofFallback(
                        f"GitHub run {run_id} stayed {run_status!r} past the {startup_timeout_s:g}s startup budget "
                        f"({type(exc).__name__})",
                        reason="startup_slow",
                        run_id=run_id,
                        waited_s=waited_s,
                    ) from exc
                raise GitHubProofFailure(
                    f"GitHub Actions API unreachable during startup window after dispatch ({type(exc).__name__}); "
                    "cannot confirm zero started shards",
                    reason="listing_unavailable",
                    run_id=run_id,
                ) from exc
            sleep(min(poll_interval_s, max(0.0, start_deadline - monotonic())))
            continue

        if listed.returncode == 0:
            try:
                payload = json_depth.loads(listed.stdout, max_depth=_JSON_DEPTH)
                runs = payload.get("workflow_runs", []) if isinstance(payload, dict) else None
            except ValueError:
                runs = None
            if isinstance(runs, list):
                last_list_succeeded = True
            match = _find_matching_run(runs, proof_nonce=proof_nonce, dispatched_at=dispatched_at) if isinstance(runs, list) else None
            if match is not None:
                raw_id = match.get("id")
                if isinstance(raw_id, int) and raw_id > 0:
                    run_id = raw_id
                    run_url = str(match.get("html_url") or "")
                    run_event = str(match.get("event") or "")
                    run_status = str(match.get("status") or "")
                    run_conclusion = str(match.get("conclusion") or "")
                    raw_attempt = match.get("run_attempt")
                    if isinstance(raw_attempt, int) and not isinstance(raw_attempt, bool) and raw_attempt >= 1:
                        run_attempt = raw_attempt
                    raw_head = match.get("head_sha")
                    if isinstance(raw_head, str):
                        run_head_sha = raw_head
                    raw_path = match.get("path")
                    if isinstance(raw_path, str) and raw_path:
                        run_workflow_path = raw_path
                    _notify_started(run_id)
                    if run_status not in _QUEUED_STATUSES:
                        log(f"product tests on GitHub: run {run_id} started ({run_status}) in {monotonic() - started_wall:.1f}s")
                        break

        now_m = monotonic()
        if now_m >= start_deadline:
            waited_s = round(max(0.0, now_m - started_wall), 1)
            if run_id is not None:
                confirmed, shard_started = _cancel_and_confirm_no_shard_started(
                    repository=repository,
                    run_id=run_id,
                    run_gh=run_gh,
                    monotonic=monotonic,
                    sleep=sleep,
                    poll_interval_s=poll_interval_s,
                )
                if shard_started:
                    raise GitHubProofFailure(
                        f"GitHub run {run_id} already started a product-test shard before fallback cancellation",
                        reason="shard_already_started",
                        run_id=run_id,
                    )
                if not confirmed:
                    raise GitHubProofFailure(
                        f"GitHub run {run_id} could not be confirmed cancelled at {startup_timeout_s:g}s",
                        reason="cancel_unconfirmed",
                        run_id=run_id,
                    )
                raise GitHubProofFallback(
                    f"GitHub run {run_id} stayed {run_status!r} past the {startup_timeout_s:g}s startup budget",
                    reason="startup_slow",
                    run_id=run_id,
                    waited_s=waited_s,
                )
            if not last_list_succeeded:
                raise GitHubProofFailure(
                    f"GitHub Actions runs listing did not succeed at the {startup_timeout_s:g}s deadline after dispatch; "
                    "cannot confirm whether the run started",
                    reason="listing_unavailable",
                )
            raise GitHubProofFallback(
                f"GitHub did not register dispatched run (nonce {proof_nonce[:8]}) within {startup_timeout_s:g}s",
                reason="run_not_created",
                waited_s=waited_s,
            )
        sleep(min(poll_interval_s, max(0.0, start_deadline - now_m)))

    if run_id is None:
        raise GitHubProofFallback(
            f"GitHub did not register dispatched run (nonce {proof_nonce[:8]})",
            reason="run_not_created",
        )

    # Phase 2: wait for completion up to run_timeout_s. Once any test shard starts, never fall back.
    run_deadline = started_wall + float(run_timeout_s)
    jobs: list[Mapping[str, object]] = []
    any_shard_started = False
    while True:
        try:
            viewed = run_gh(
                [
                    "gh", "run", "view", str(run_id), "-R", repository,
                    "--json", "status,conclusion,url,event,jobs,attempt,headSha",
                ],
                _GH_COMMAND_TIMEOUT_S,
            )
        except (subprocess.SubprocessError, OSError) as exc:
            if monotonic() >= run_deadline:
                _cancel_best_effort(run_id)
                raise GitHubProofFailure(
                    f"GitHub Actions API unreachable while waiting on started run {run_id} ({type(exc).__name__})",
                    reason="poll_unreachable",
                    run_id=run_id,
                ) from exc
            sleep(min(poll_interval_s, max(0.0, run_deadline - monotonic())))
            continue

        if viewed.returncode == 0:
            try:
                view_data = json_depth.loads(viewed.stdout, max_depth=_JSON_DEPTH)
            except ValueError:
                view_data = {}
            if isinstance(view_data, dict):
                run_status = str(view_data.get("status") or run_status)
                run_conclusion = str(view_data.get("conclusion") or "")
                run_url = str(view_data.get("url") or run_url)
                run_event = str(view_data.get("event") or run_event)
                raw_attempt = view_data.get("attempt") or view_data.get("run_attempt")
                if isinstance(raw_attempt, int) and not isinstance(raw_attempt, bool) and raw_attempt >= 1:
                    run_attempt = raw_attempt
                raw_head = view_data.get("headSha") or view_data.get("head_sha")
                if isinstance(raw_head, str) and raw_head:
                    run_head_sha = raw_head
                raw_jobs = view_data.get("jobs")
                if isinstance(raw_jobs, list):
                    jobs = [j for j in raw_jobs if isinstance(j, Mapping)]
                    if _any_test_shard_started(jobs):
                        any_shard_started = True
                if run_status == "completed":
                    break

        now_m = monotonic()
        if now_m >= run_deadline:
            _cancel_best_effort(run_id)
            raise GitHubProofFailure(
                f"GitHub run {run_id} did not finish within {run_timeout_s:g}s (never falls back after start)",
                reason="run_timeout",
                run_id=run_id,
            )
        sleep(min(poll_interval_s, max(0.0, run_deadline - now_m)))

    # Phase 3: download and verify the proof receipt.
    receipt = _try_download_receipt(repository=repository, run_id=run_id, work_dir=work_dir, run_gh=run_gh)

    if run_conclusion in _INFRA_CONCLUSIONS:
        if any_shard_started:
            raise GitHubProofFailure(
                f"GitHub run {run_id} ended with {run_conclusion!r} after product-test shards had started "
                "(no fallback once tests start)",
                reason=f"github_{run_conclusion}_after_start",
                run_id=run_id,
            )
        if receipt is not None and (receipt.get("failed", 0) or receipt.get("errors", 0)):
            validate_proof_receipt(
                receipt,
                repository=repository,
                run_id=run_id,
                run_event=run_event,
                run_conclusion=run_conclusion,
                expected_commit=commit_sha,
                expected_baseline=baseline_tag,
                expected_product_commit=product_commit,
                expected_wheel_sha256=wheel_sha256,
                expected_nonce=proof_nonce,
                expected_files=expected_files,
                run_attempt=run_attempt,
                run_workflow_path=run_workflow_path,
                run_head_sha=run_head_sha,
            )
        raise GitHubProofFallback(
            f"GitHub run {run_id} ended with infrastructure status {run_conclusion!r} before any test shard started",
            reason=f"github_{run_conclusion}",
            run_id=run_id,
            waited_s=round(max(0.0, monotonic() - started_wall), 1),
        )

    if receipt is None:
        failed_jobs = [
            str(j.get("name") or "unknown")
            for j in jobs
            if j.get("conclusion") not in ("success", "skipped", None, "")
        ]
        if run_conclusion == "success":
            raise GitHubProofFailure(
                f"GitHub run {run_id} succeeded without uploading {RECEIPT_ARTIFACT}",
                reason="missing_receipt",
                run_id=run_id,
            )
        raise GitHubProofFailure(
            f"GitHub release proof run {run_id} failed ({run_conclusion}) without a receipt; "
            f"failed job(s): {', '.join(failed_jobs) or 'unknown'}",
            reason="workflow_failed_no_receipt",
            run_id=run_id,
        )

    return _build_verified_result(
        receipt=receipt, repository=repository, run_id=run_id, run_url=run_url, run_event=run_event,
        run_conclusion=run_conclusion, run_attempt=run_attempt, run_workflow_path=run_workflow_path,
        run_head_sha=run_head_sha, run_created_at=run_created_at, expected_commit=commit_sha,
        expected_baseline=baseline_tag, expected_product_commit=product_commit,
        expected_wheel_sha256=wheel_sha256, expected_nonce=proof_nonce, expected_files=expected_files,
        jobs=jobs, wall_seconds=monotonic() - started_wall, reused=reused_attached,
    )


def _cmd_plan_shards(args: argparse.Namespace) -> int:
    selection = json_depth.loads(args.selection.read_text(encoding="utf-8"), max_depth=_JSON_DEPTH)
    plan = build_shard_plan(
        selection=selection,
        product_root=args.product,
        requested_shards=args.shards,
        commit_sha=args.commit_sha,
        baseline_tag=args.baseline_tag,
        product_commit=args.product_commit,
        wheel_sha256=args.wheel_sha256,
        proof_nonce=args.proof_nonce,
    )
    args.out.write_text(json.dumps(plan, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({
        "shard_count": plan["shard_count"],
        "matrix": plan["matrix"],
        "needs_history": plan["needs_history"],
        "selected_count": len(plan["selected_files"]),
    }))
    return 0


def _cmd_shard_receipt(args: argparse.Namespace) -> int:
    plan = json_depth.loads(args.plan.read_text(encoding="utf-8"), max_depth=_JSON_DEPTH)
    observed = args.wheel_sha256 or _file_sha256(args.wheel)
    receipt = build_shard_receipt(
        plan=plan,
        shard=args.shard,
        junit_path=args.junit,
        exit_code=args.exit_code,
        elapsed_s=args.elapsed_s,
        observed_wheel_sha256=observed,
        snapshot_sha256=args.snapshot_sha256,
    )
    args.out.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if not receipt["ok"]:
        print(f"shard {args.shard} proof failed: {receipt['failure_reason']}", file=sys.stderr)
        return 1
    print(f"shard {args.shard} proof passed: {receipt['passed']} passed, {receipt['skipped']} skipped ({receipt['elapsed_s']}s)")
    return 0


def _cmd_consumer_receipt(args: argparse.Namespace) -> int:
    plan = json_depth.loads(args.plan.read_text(encoding="utf-8"), max_depth=_JSON_DEPTH)
    observed = args.wheel_sha256 or _file_sha256(args.wheel)
    key_files = [
        line.strip()
        for line in args.key_tests_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    receipt = build_consumer_receipt(
        plan=plan,
        observed_wheel_sha256=observed,
        snapshot_sha256=args.snapshot_sha256,
        collection_exit_code=args.collection_exit_code,
        collection_summary=args.collection_summary,
        key_tests_junit=args.key_tests_junit,
        key_tests_exit_code=args.key_tests_exit_code,
        key_tests_files=key_files,
        agent_deploy_exit_code=args.agent_deploy_exit_code,
        elapsed_s=args.elapsed_s,
    )
    args.out.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if not receipt["ok"]:
        print(f"consumer acceptance proof failed: {receipt['failure_reason']}", file=sys.stderr)
        return 1
    print(
        f"consumer acceptance proof passed: {receipt['collection_summary']}; "
        f"{receipt['key_tests_passed']} key test(s) passed ({receipt['elapsed_s']}s)"
    )
    return 0


def _cmd_verify_receipts(args: argparse.Namespace) -> int:
    plan = json_depth.loads(args.plan.read_text(encoding="utf-8"), max_depth=_JSON_DEPTH)
    receipts: list[dict[str, Any]] = []
    consumer_receipt: dict[str, Any] | None = None
    if args.receipts_dir.is_dir():
        for path in sorted(args.receipts_dir.rglob("shard-*.json")):
            if path.samefile(args.plan):
                continue
            loaded = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_JSON_DEPTH)
            if not isinstance(loaded, dict):
                raise ValueError(f"expected a JSON object in shard receipt {path.name}")
            receipts.append(loaded)
        consumer_files = sorted(args.receipts_dir.rglob("consumer-acceptance.json"))
        if consumer_files:
            loaded_c = json_depth.loads(consumer_files[0].read_text(encoding="utf-8"), max_depth=_JSON_DEPTH)
            if isinstance(loaded_c, dict):
                consumer_receipt = loaded_c
    receipt, ok = aggregate_and_verify_receipts(
        plan=plan,
        shard_receipts=receipts,
        repository=args.repository,
        run_id=args.run_id,
        run_attempt=args.run_attempt,
        run_head_sha=args.run_head_sha,
        workflow_ref=args.workflow_ref,
        prepare_elapsed_s=args.prepare_elapsed_s,
        consumer_receipt=consumer_receipt,
        require_consumer=bool(args.require_consumer_acceptance),
    )
    args.out.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if not ok:
        print(f"release proof verification failed: {receipt['failure_reason']}", file=sys.stderr)
        return 1
    print(
        f"release proof verified: {len(receipt['selected_files'])} file(s), "
        f"{receipt['passed']} passed, {receipt['skipped']} skipped, "
        f"{receipt['shard_count']} shard(s), {receipt['runner_minutes']} runner-min"
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point used by ``.github/workflows/release-proof.yml``."""
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.release_proofs",
        description="Plan, record, and verify sharded GitHub release proofs.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan-shards", help="Partition selected product tests into balanced shards")
    p_plan.add_argument("--selection", type=Path, required=True)
    p_plan.add_argument("--product", type=Path, required=True)
    p_plan.add_argument("--shards", type=int, default=DEFAULT_SHARDS)
    p_plan.add_argument("--commit-sha", required=True)
    p_plan.add_argument("--baseline-tag", required=True)
    p_plan.add_argument("--product-commit", required=True)
    p_plan.add_argument("--wheel-sha256", required=True)
    p_plan.add_argument("--proof-nonce", required=True)
    p_plan.add_argument("--out", type=Path, required=True)

    p_shard = sub.add_parser("shard-receipt", help="Write and check one shard proof receipt")
    p_shard.add_argument("--plan", type=Path, required=True)
    p_shard.add_argument("--shard", type=int, required=True)
    p_shard.add_argument("--junit", type=Path, required=True)
    p_shard.add_argument("--exit-code", type=int, required=True)
    p_shard.add_argument("--elapsed-s", type=float, required=True)
    wheel_group = p_shard.add_mutually_exclusive_group(required=True)
    wheel_group.add_argument("--wheel", type=Path)
    wheel_group.add_argument("--wheel-sha256")
    p_shard.add_argument("--snapshot-sha256", default="")
    p_shard.add_argument("--out", type=Path, required=True)

    p_consumer = sub.add_parser("consumer-receipt", help="Write and check the consumer-acceptance proof receipt")
    p_consumer.add_argument("--plan", type=Path, required=True)
    c_wheel = p_consumer.add_mutually_exclusive_group(required=True)
    c_wheel.add_argument("--wheel", type=Path)
    c_wheel.add_argument("--wheel-sha256")
    p_consumer.add_argument("--snapshot-sha256", default="")
    p_consumer.add_argument("--collection-exit-code", type=int, required=True)
    p_consumer.add_argument("--collection-summary", required=True)
    p_consumer.add_argument("--key-tests-junit", type=Path, required=True)
    p_consumer.add_argument("--key-tests-exit-code", type=int, required=True)
    p_consumer.add_argument("--key-tests-file", type=Path, required=True)
    p_consumer.add_argument("--agent-deploy-exit-code", type=int, required=True)
    p_consumer.add_argument("--elapsed-s", type=float, default=0.0)
    p_consumer.add_argument("--out", type=Path, required=True)

    p_verify = sub.add_parser("verify-receipts", help="Aggregate and verify all shard proof receipts")
    p_verify.add_argument("--plan", type=Path, required=True)
    p_verify.add_argument("--receipts-dir", type=Path, required=True)
    p_verify.add_argument("--repository", required=True)
    p_verify.add_argument("--run-id", type=int, required=True)
    p_verify.add_argument("--run-attempt", type=int, default=1)
    p_verify.add_argument("--run-head-sha", default="")
    p_verify.add_argument("--workflow-ref", default="refs/heads/main")
    p_verify.add_argument("--prepare-elapsed-s", type=float, default=0.0)
    p_verify.add_argument("--require-consumer-acceptance", action="store_true")
    p_verify.add_argument("--out", type=Path, required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "plan-shards":
            return _cmd_plan_shards(args)
        if args.command == "shard-receipt":
            return _cmd_shard_receipt(args)
        if args.command == "consumer-receipt":
            return _cmd_consumer_receipt(args)
        if args.command == "verify-receipts":
            return _cmd_verify_receipts(args)
    except (ValueError, OSError, AssertionError) as exc:
        print(f"release_proofs error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
