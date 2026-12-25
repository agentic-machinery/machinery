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
import re
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lu_machinery.ci import junit_results, split_tests
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import product_tree_path

PROOF_WORKFLOW_FILE = "release-proof.yml"
PROOF_WORKFLOW_PATH = f".github/workflows/{PROOF_WORKFLOW_FILE}"
RECEIPT_SCHEMA = "release-proof-receipt.v1"
SHARD_RECEIPT_SCHEMA = "release-proof-shard.v1"
SHARD_PLAN_SCHEMA = "release-proof-plan.v1"
RECEIPT_ARTIFACT = "release-proof-receipt"
PRODUCT_TESTS_MODES: tuple[str, ...] = ("auto", "github", "local")

DEFAULT_SHARDS = 8  # not-a-parameter: balanced shard count for 84-file release selection on 4-core runners
MAX_SHARDS = 12  # not-a-parameter: upper bound keeping a release well inside the 60-runner Team pool
STARTUP_TIMEOUT_S = 60.0  # not-a-parameter: AC-05 one-minute startup budget before local fallback
RUN_TIMEOUT_S = 900.0  # not-a-parameter: outer wall-clock ceiling for one sharded GitHub proof run
POLL_INTERVAL_S = 5.0  # not-a-parameter: REST polling interval for workflow run state
_CANCEL_CONFIRM_TIMEOUT_S = 15.0  # not-a-parameter: short bounded window to confirm gh run cancel took effect
_GH_COMMAND_TIMEOUT_S = 60  # not-a-parameter: single gh CLI call timeout
_GH_DOWNLOAD_TIMEOUT_S = 120  # not-a-parameter: single artifact download timeout
_DISPATCH_CLOCK_SKEW_S = 120.0  # not-a-parameter: tolerance for host-vs-GitHub clock skew on run matching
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

    def summary(self) -> str:
        return (
            f"{len(self.selected_files)} file(s), {self.passed_cases} case(s) passed with the candidate "
            f"(GitHub run {self.run_id} attempt {self.run_attempt}, {self.shards} shard(s), "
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
) -> tuple[int, int, int]:
    """Independently verify a downloaded GitHub proof receipt against host-side cut facts.

    Returns ``(passed_cases, skipped_cases, runner_minutes)`` or raises :class:`GitHubProofFailure`.
    """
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
    """Whether any product-tests shard job has started running (disallowing local fallback)."""
    for job in jobs:
        name = str(job.get("name") or "")
        if not name.startswith("Product tests"):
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
    say: Callable[[str], None] | None = None,
    run_gh: Callable[[Sequence[str], float], subprocess.CompletedProcess[str]] = _default_run_gh,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = _default_sleep,
    utc_now: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    nonce_factory: Callable[[], str] = lambda: secrets.token_hex(16),
) -> GitHubProofResult:
    """Dispatch and verify ``release-proof.yml`` for the candidate wheel, or raise fallback/failure."""
    _require_pattern(repository, _REPO, "repository")
    _require_pattern(commit_sha, _HEX40, "commit_sha")
    _require_pattern(baseline_tag, _TAG, "baseline_tag")
    _require_pattern(product_commit, _HEX40, "product_commit")
    _require_pattern(wheel_sha256, _HEX64, "wheel_sha256")
    if workflow_ref not in ("main", commit_sha):
        raise ValueError(f"workflow_ref must be 'main' or the released commit {commit_sha}, got {workflow_ref!r}")
    effective_shards = max(1, min(int(shards), MAX_SHARDS, max(1, len(expected_files))))
    proof_nonce = _require_pattern(nonce_factory(), _NONCE, "proof_nonce")
    log = say or (lambda _msg: None)

    started_wall = monotonic()
    dispatched_at = utc_now()
    dispatch_argv = [
        "gh", "workflow", "run", PROOF_WORKFLOW_FILE,
        "-R", repository,
        "--ref", workflow_ref,
        "-f", f"commit_sha={commit_sha}",
        "-f", f"baseline_tag={baseline_tag}",
        "-f", f"product_commit={product_commit}",
        "-f", f"wheel_sha256={wheel_sha256}",
        "-f", f"shards={effective_shards}",
        "-f", f"proof_nonce={proof_nonce}",
    ]
    try:
        dispatched = run_gh(dispatch_argv, _GH_COMMAND_TIMEOUT_S)
    except (subprocess.SubprocessError, OSError) as exc:
        raise GitHubProofFallback(
            f"could not dispatch {PROOF_WORKFLOW_FILE} on GitHub ({type(exc).__name__}: {exc})",
            reason="dispatch_error",
            waited_s=round(max(0.0, monotonic() - started_wall), 1),
        ) from exc
    if dispatched.returncode != 0:
        detail = (dispatched.stderr or dispatched.stdout).strip().splitlines()[-1:] or ["unknown error"]
        raise GitHubProofFallback(
            f"GitHub refused workflow_dispatch for {PROOF_WORKFLOW_FILE} (exit {dispatched.returncode}): {detail[0]}",
            reason="dispatch_refused",
            waited_s=round(max(0.0, monotonic() - started_wall), 1),
        )
    log(
        f"product tests on GitHub: dispatched {PROOF_WORKFLOW_FILE} "
        f"({effective_shards} shard(s), nonce {proof_nonce[:8]}, wheel {wheel_sha256[:12]})"
    )

    def _cancel_best_effort(run_id: int) -> None:
        with suppress(subprocess.SubprocessError, OSError):
            run_gh(["gh", "run", "cancel", str(run_id), "-R", repository], _GH_COMMAND_TIMEOUT_S)

    # Phase 1: wait up to startup_timeout_s (AC-05: 60s) for the run to appear AND leave queued state.
    start_deadline = started_wall + float(startup_timeout_s)
    run_id: int | None = None
    run_url = ""
    run_event = "workflow_dispatch"
    run_status = "queued"
    run_conclusion = ""
    run_attempt = 1
    run_head_sha = ""
    run_workflow_path = PROOF_WORKFLOW_PATH
    last_list_succeeded = False

    while True:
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

    passed_cases, skipped_cases, receipt_minutes = validate_proof_receipt(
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
    job_minutes = compute_job_runner_minutes(jobs)
    runner_minutes = job_minutes if job_minutes > 0 else receipt_minutes
    wall_seconds = round(max(0.0, monotonic() - started_wall), 2)
    raw_skipped_nodes = receipt.get("skipped_nodes")
    skipped_nodes_tuple = (
        tuple(n for n in raw_skipped_nodes if isinstance(n, str))
        if isinstance(raw_skipped_nodes, list)
        else ()
    )
    return GitHubProofResult(
        run_id=run_id,
        run_url=run_url,
        shards=int(receipt["shard_count"]),
        selected_files=tuple(sorted(expected_files)),
        passed_cases=passed_cases,
        skipped_cases=skipped_cases,
        wall_seconds=wall_seconds,
        runner_minutes=runner_minutes,
        wheel_sha256=wheel_sha256,
        commit_sha=commit_sha,
        product_commit=product_commit,
        baseline_tag=baseline_tag,
        proof_nonce=proof_nonce,
        run_attempt=run_attempt,
        run_head_sha=run_head_sha,
        snapshot_sha256=str(receipt.get("snapshot_sha256") or ""),
        skipped_nodes=skipped_nodes_tuple,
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


def _cmd_verify_receipts(args: argparse.Namespace) -> int:
    plan = json_depth.loads(args.plan.read_text(encoding="utf-8"), max_depth=_JSON_DEPTH)
    receipts: list[dict[str, Any]] = []
    if args.receipts_dir.is_dir():
        for path in sorted(args.receipts_dir.rglob("shard-*.json")):
            loaded = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_JSON_DEPTH)
            if isinstance(loaded, dict):
                receipts.append(loaded)
    receipt, ok = aggregate_and_verify_receipts(
        plan=plan,
        shard_receipts=receipts,
        repository=args.repository,
        run_id=args.run_id,
        run_attempt=args.run_attempt,
        run_head_sha=args.run_head_sha,
        workflow_ref=args.workflow_ref,
        prepare_elapsed_s=args.prepare_elapsed_s,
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

    p_verify = sub.add_parser("verify-receipts", help="Aggregate and verify all shard proof receipts")
    p_verify.add_argument("--plan", type=Path, required=True)
    p_verify.add_argument("--receipts-dir", type=Path, required=True)
    p_verify.add_argument("--repository", required=True)
    p_verify.add_argument("--run-id", type=int, required=True)
    p_verify.add_argument("--run-attempt", type=int, default=1)
    p_verify.add_argument("--run-head-sha", default="")
    p_verify.add_argument("--workflow-ref", default="refs/heads/main")
    p_verify.add_argument("--prepare-elapsed-s", type=float, default=0.0)
    p_verify.add_argument("--out", type=Path, required=True)

    args = parser.parse_args(argv)
    try:
        if args.command == "plan-shards":
            return _cmd_plan_shards(args)
        if args.command == "shard-receipt":
            return _cmd_shard_receipt(args)
        if args.command == "verify-receipts":
            return _cmd_verify_receipts(args)
    except (ValueError, OSError, AssertionError) as exc:
        print(f"release_proofs error: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
