"""Tests and planted-fault proofs for parallel GitHub release proofs (#3593)."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import stat
import subprocess
import sys
import sysconfig
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

from lu_machinery import release_cut, release_proofs

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "release-proof.yml"

COMMIT_SHA = "a" * 40
PRODUCT_SHA = "b" * 40
WHEEL_SHA = "c" * 64
ALT_WHEEL_SHA = "d" * 64
NONCE = "0123456789abcdef0123456789abcdef"
BASELINE = "v0.1.151"
REPO = "agentic-machinery/machinery"


@pytest.fixture
def proof_publisher(synthetic_opsec: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from lu_machinery.common import git_credentials

    monkeypatch.setenv("GH_HOST", "github.com")
    monkeypatch.setattr(
        git_credentials, "load_selector", lambda **_: git_credentials.SelectorState({"machinery": REPO}, "e" * 64),
    )


def _write_junit(path: Path, cases: list[tuple[str, str, str]]) -> None:
    """Write minimal JUnit XML. Each item is ``(file_path, test_name, outcome)``."""
    parts = ['<testsuites><testsuite name="pytest">']
    for file_path, name, outcome in cases:
        classname = file_path.removesuffix(".py").replace("/", ".")
        if outcome == "passed":
            parts.append(f'<testcase classname="{classname}" name="{name}" file="{file_path}"/>')
        elif outcome == "skipped":
            parts.append(f'<testcase classname="{classname}" name="{name}" file="{file_path}"><skipped message="skip"/></testcase>')
        elif outcome == "failed":
            parts.append(f'<testcase classname="{classname}" name="{name}" file="{file_path}"><failure message="boom"/></testcase>')
        elif outcome == "error":
            parts.append(f'<testcase classname="{classname}" name="{name}" file="{file_path}"><error message="err"/></testcase>')
    parts.append("</testsuite></testsuites>")
    path.write_text("".join(parts), encoding="utf-8")


def _sample_selection(files: list[str], *, needs_history: bool = False) -> dict[str, Any]:
    return {
        "tests": files,
        "needs_history": needs_history,
        "marker": "(not atlas_release and not slow and not site_toolchain) and not repo_wide",
        "targets": 3,
        "imports": len(files),
        "reads": 0,
    }


def _make_plan(tmp_path: Path, files: list[str], *, shards: int = 3, history: Sequence[str] = ()) -> dict[str, Any]:
    product = tmp_path / "product"
    ci_dir = product / "scripts" / "ci"
    ci_dir.mkdir(parents=True, exist_ok=True)
    durations = {f: float(10 * (idx + 1)) for idx, f in enumerate(files)}
    (ci_dir / "pytest-file-durations.json").write_text(json.dumps(durations), encoding="utf-8")
    if history:
        (ci_dir / "history-tests.txt").write_text("\n".join(history) + "\n", encoding="utf-8")
    return release_proofs.build_shard_plan(
        selection=_sample_selection(files, needs_history=bool(history)),
        product_root=product,
        requested_shards=shards,
        commit_sha=COMMIT_SHA,
        baseline_tag=BASELINE,
        product_commit=PRODUCT_SHA,
        wheel_sha256=WHEEL_SHA,
        proof_nonce=NONCE,
    )


def _passing_shard_receipts(tmp_path: Path, plan: dict[str, Any]) -> list[dict[str, Any]]:
    receipts = []
    for shard_str, files in plan["shards"].items():
        shard = int(shard_str)
        junit = tmp_path / f"junit-{shard}.xml"
        _write_junit(junit, [(f, "test_ok", "passed") for f in files])
        receipts.append(
            release_proofs.build_shard_receipt(
                plan=plan,
                shard=shard,
                junit_path=junit,
                exit_code=0,
                elapsed_s=45.0,
                observed_wheel_sha256=WHEEL_SHA,
            )
        )
    return receipts


def test_verify_receipts_excludes_only_the_downloaded_plan_and_rejects_bad_shards(tmp_path: Path) -> None:
    """Earlier in-memory aggregation tests omitted the plan from the downloaded receipt tree."""
    artifacts = tmp_path / "artifacts"
    plan_path = artifacts / "release-proof-bundle" / "shard-plan.json"
    plan_path.parent.mkdir(parents=True)
    plan = _make_plan(tmp_path, ["tests/test_a.py", "tests/test_b.py"], shards=2)
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    for receipt in _passing_shard_receipts(tmp_path, plan):
        shard = receipt["shard"]
        path = artifacts / f"release-proof-shard-{shard}" / f"shard-{shard}.json"
        path.parent.mkdir()
        path.write_text(json.dumps(receipt), encoding="utf-8")

    junit = tmp_path / "product-key-tests.xml"
    _write_junit(junit, [("tests/test_key.py", "test_ok", "passed")])
    consumer = release_proofs.build_consumer_receipt(
        plan=plan, observed_wheel_sha256=WHEEL_SHA, snapshot_sha256="",
        collection_exit_code=0, collection_summary="1 test collected",
        key_tests_junit=junit, key_tests_exit_code=0, key_tests_files=["tests/test_key.py"],
        agent_deploy_exit_code=0,
    )
    consumer_path = artifacts / "release-proof-consumer-acceptance" / "consumer-acceptance.json"
    consumer_path.parent.mkdir()
    consumer_path.write_text(json.dumps(consumer), encoding="utf-8")

    out = tmp_path / "release-proof-receipt.json"
    args = [
        "verify-receipts", "--plan", str(plan_path), "--receipts-dir", str(artifacts),
        "--repository", REPO, "--run-id", "51889924223", "--require-consumer-acceptance", "--out", str(out),
    ]
    assert release_proofs.main(args) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["shards_verified"] == [1, 2]

    # Even with full coverage, another plan-shaped file or a damaged receipt must fail.
    extra = artifacts / "release-proof-shard-1" / "shard-foreign.json"
    extra.write_text(json.dumps(plan), encoding="utf-8")
    assert release_proofs.main(args) != 0
    extra.write_text("[]", encoding="utf-8")
    assert release_proofs.main(args) != 0


def test_shard_plan_partitions_exactly_and_pins_history_tests_to_shard_one(tmp_path: Path) -> None:
    """Defect class: shard planning drops/duplicates a test file or places a history test on a shallow shard."""
    files = [f"tests/test_mod_{i}.py" for i in range(9)]
    history = ["tests/test_mod_0.py", "tests/test_mod_5.py"]
    plan = _make_plan(tmp_path, files, shards=4, history=history)

    assert plan["shard_count"] == 4
    assert plan["matrix"] == [1, 2, 3, 4]
    assert plan["needs_history"] is True
    for h in history:
        assert h in plan["shards"]["1"]
    all_assigned = [f for bucket in plan["shards"].values() for f in bucket]
    assert sorted(all_assigned) == sorted(files)
    assert len(all_assigned) == len(files)
    assert all(plan["shards"][str(i)] for i in range(1, 5))


def test_planted_fault_mismatched_wheel_sha_stops_shard_and_aggregate(tmp_path: Path) -> None:
    """Defect class (AC-02 planted fault): wheel tested on a shard differs from the candidate wheel SHA-256."""
    files = ["tests/test_a.py", "tests/test_b.py"]
    plan = _make_plan(tmp_path, files, shards=2)
    receipts = _passing_shard_receipts(tmp_path, plan)

    junit = tmp_path / "junit-tampered.xml"
    _write_junit(junit, [(plan["shards"]["1"][0], "test_ok", "passed")])
    tampered = release_proofs.build_shard_receipt(
        plan=plan,
        shard=1,
        junit_path=junit,
        exit_code=0,
        elapsed_s=10.0,
        observed_wheel_sha256=ALT_WHEEL_SHA,
    )
    assert tampered["ok"] is False
    assert "wheel SHA-256 mismatch" in str(tampered["failure_reason"])

    receipt, ok = release_proofs.aggregate_and_verify_receipts(
        plan=plan,
        shard_receipts=[tampered, receipts[1]],
        repository=REPO,
        run_id=9001,
    )
    assert ok is False
    assert "wheel_sha256 mismatch" in str(receipt["failure_reason"])


def test_planted_fault_failing_product_test_stops_release_with_node_id(tmp_path: Path) -> None:
    """Defect class (AC-02 planted fault): a failing product test node in one shard is masked or ignored."""
    files = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    plan = _make_plan(tmp_path, files, shards=2)
    receipts = _passing_shard_receipts(tmp_path, plan)

    bad_file = plan["shards"]["2"][0]
    junit_bad = tmp_path / "junit-fail.xml"
    _write_junit(junit_bad, [(bad_file, "test_planted_regression", "failed")])
    bad_shard = release_proofs.build_shard_receipt(
        plan=plan,
        shard=2,
        junit_path=junit_bad,
        exit_code=1,
        elapsed_s=12.0,
        observed_wheel_sha256=WHEEL_SHA,
    )
    assert bad_shard["ok"] is False
    assert bad_shard["failed"] == 1
    assert any("test_planted_regression" in node for node in bad_shard["failed_nodes"])

    receipt, ok = release_proofs.aggregate_and_verify_receipts(
        plan=plan,
        shard_receipts=[receipts[0], bad_shard],
        repository=REPO,
        run_id=9002,
    )
    assert ok is False
    assert receipt["failed"] == 1
    assert any("test_planted_regression" in node for node in receipt["failed_nodes"])


def test_planted_fault_missing_shard_or_dropped_file_fails_verification(tmp_path: Path) -> None:
    """Defect class: a missing shard receipt or dropped test file silently passes aggregate verification."""
    files = ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py"]
    plan = _make_plan(tmp_path, files, shards=3)
    receipts = _passing_shard_receipts(tmp_path, plan)

    # Plant fault 1: shard 3 omitted
    receipt_missing, ok_missing = release_proofs.aggregate_and_verify_receipts(
        plan=plan,
        shard_receipts=receipts[:2],
        repository=REPO,
        run_id=9003,
    )
    assert ok_missing is False
    assert "missing shard receipt" in str(receipt_missing["failure_reason"])

    # Plant fault 2: shard 2 drops its file
    dropped = dict(receipts[1])
    dropped["files"] = []
    receipt_dropped, ok_dropped = release_proofs.aggregate_and_verify_receipts(
        plan=plan,
        shard_receipts=[receipts[0], dropped, receipts[2]],
        repository=REPO,
        run_id=9004,
    )
    assert ok_dropped is False
    assert "file coverage mismatch" in str(receipt_dropped["failure_reason"])


@pytest.mark.parametrize(
    ("mutator", "expected_reason"),
    [
        (lambda r: r.update({"wheel_sha256": ALT_WHEEL_SHA}), "wheel_sha256_mismatch"),
        (lambda r: r.update({"commit_sha": "f" * 40}), "commit_sha_mismatch"),
        (lambda r: r.update({"product_commit": "e" * 40}), "product_commit_mismatch"),
        (lambda r: r.update({"proof_nonce": "f" * 32}), "proof_nonce_mismatch"),
        (lambda r: r.update({"baseline_tag": "v0.1.999"}), "baseline_tag_mismatch"),
        (lambda r: r.update({"selected_files": ["tests/test_a.py"]}), "selection_mismatch"),
        (lambda r: r.update({"shards_verified": [1]}), "incomplete_shards"),
        (lambda r: r.update({"passed": 0}), "zero_passed"),
    ],
)
def test_host_receipt_validation_rejects_every_tampered_binding_field(
    tmp_path: Path, mutator, expected_reason: str
) -> None:
    """Defect class: host accepts a replayed, cross-wheel, partial, or tampered GitHub proof receipt."""
    files = ["tests/test_a.py", "tests/test_b.py"]
    plan = _make_plan(tmp_path, files, shards=2)
    receipt, ok = release_proofs.aggregate_and_verify_receipts(
        plan=plan,
        shard_receipts=_passing_shard_receipts(tmp_path, plan),
        repository=REPO,
        run_id=9010,
    )
    assert ok is True
    mutator(receipt)
    with pytest.raises(release_proofs.GitHubProofFailure) as exc_info:
        release_proofs.validate_proof_receipt(
            receipt,
            repository=REPO,
            run_id=9010,
            run_event="workflow_dispatch",
            run_conclusion="success",
            expected_commit=COMMIT_SHA,
            expected_baseline=BASELINE,
            expected_product_commit=PRODUCT_SHA,
            expected_wheel_sha256=WHEEL_SHA,
            expected_nonce=NONCE,
            expected_files=files,
        )
    assert exc_info.value.reason == expected_reason


@pytest.mark.usefixtures("proof_publisher")
def test_slow_github_queue_falls_back_within_60s_and_cancels_run(tmp_path: Path) -> None:
    """Defect class (AC-05): a queued/slow GitHub Actions runner stalls the cut past 60s without fallback."""
    clock = [0.0]
    cancelled: list[int] = []

    def fake_sleep(seconds: float) -> None:
        clock[0] += seconds

    def fake_gh(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        if cmd[:3] == ["gh", "workflow", "run"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["gh", "api"]:
            runs = {
                "workflow_runs": [{
                    "id": 777,
                    "event": "workflow_dispatch",
                    "display_title": f"Release proof {COMMIT_SHA} ({NONCE})",
                    "status": "queued",
                    "conclusion": "",
                    "html_url": "https://github.com/agentic-machinery/machinery/actions/runs/777",
                    "created_at": "2026-12-25T18:00:00Z",
                }]
            }
            return subprocess.CompletedProcess(cmd, 0, json.dumps(runs), "")
        if cmd[:3] == ["gh", "run", "cancel"]:
            cancelled.append(int(cmd[3]))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "status": "completed",
                    "conclusion": "cancelled",
                    "jobs": [
                        {"name": "Prepare candidate wheel and shard plan", "status": "completed", "conclusion": "cancelled"},
                        # F4: GitHub reports skipped matrix jobs as completed + skipped with startedAt set.
                        {
                            "name": "Product tests (shard ${{ matrix.shard }})",
                            "status": "completed",
                            "conclusion": "skipped",
                            "startedAt": "2026-12-25T18:01:00Z",
                        },
                    ],
                }),
                "",
            )
        raise AssertionError(f"unexpected gh call: {cmd}")

    with pytest.raises(release_proofs.GitHubProofFallback) as exc_info:
        release_proofs.run_github_product_tests(
            repository=REPO,
            commit_sha=COMMIT_SHA,
            baseline_tag=BASELINE,
            product_commit=PRODUCT_SHA,
            wheel_sha256=WHEEL_SHA,
            expected_files=["tests/test_a.py"],
            work_dir=tmp_path,
            startup_timeout_s=60.0,
            poll_interval_s=10.0,
            run_gh=fake_gh,
            monotonic=lambda: clock[0],
            sleep=fake_sleep,
            utc_now=lambda: dt.datetime(2026, 12, 25, 18, 0, 5, tzinfo=dt.UTC),
            nonce_factory=lambda: NONCE,
        )
    assert exc_info.value.reason == "startup_slow"
    assert exc_info.value.run_id == 777
    assert clock[0] == 60.0
    assert cancelled == [777]


@pytest.mark.usefixtures("proof_publisher")
def test_github_proof_success_measures_runner_minutes_and_returns_result(tmp_path: Path) -> None:
    """Defect class (AC-06): runner-minutes or verified receipt facts are dropped on a passing GitHub proof."""
    files = ["tests/test_a.py", "tests/test_b.py"]
    plan = _make_plan(tmp_path, files, shards=2)
    receipt, ok = release_proofs.aggregate_and_verify_receipts(
        plan=plan,
        shard_receipts=_passing_shard_receipts(tmp_path, plan),
        repository=REPO,
        run_id=888,
    )
    assert ok is True
    clock = [0.0]

    def fake_gh(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        if cmd[:3] == ["gh", "workflow", "run"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["gh", "api"]:
            clock[0] += 8.0
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "workflow_runs": [{
                        "id": 888,
                        "event": "workflow_dispatch",
                        "display_title": f"Release proof {COMMIT_SHA} ({NONCE})",
                        "status": "in_progress",
                        "conclusion": "",
                        "html_url": "https://github.com/agentic-machinery/machinery/actions/runs/888",
                        "created_at": "2026-12-25T18:00:00Z",
                    }]
                }),
                "",
            )
        if cmd[:3] == ["gh", "run", "view"]:
            clock[0] += 75.0
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "status": "completed",
                    "conclusion": "success",
                    "event": "workflow_dispatch",
                    "url": "https://github.com/agentic-machinery/machinery/actions/runs/888",
                    "jobs": [
                        {"name": "prepare", "startedAt": "2026-12-25T18:00:10Z", "completedAt": "2026-12-25T18:00:50Z"},
                        {"name": "shard 1", "startedAt": "2026-12-25T18:00:55Z", "completedAt": "2026-12-25T18:02:10Z"},
                        {"name": "shard 2", "startedAt": "2026-12-25T18:00:55Z", "completedAt": "2026-12-25T18:02:05Z"},
                        {"name": "verify", "startedAt": "2026-12-25T18:02:12Z", "completedAt": "2026-12-25T18:02:25Z"},
                    ],
                }),
                "",
            )
        if cmd[:3] == ["gh", "run", "download"]:
            out_dir = Path(cmd[cmd.index("--dir") + 1])
            (out_dir / "release-proof-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"unexpected gh call: {cmd}")

    res = release_proofs.run_github_product_tests(
        repository=REPO,
        commit_sha=COMMIT_SHA,
        baseline_tag=BASELINE,
        product_commit=PRODUCT_SHA,
        wheel_sha256=WHEEL_SHA,
        expected_files=files,
        work_dir=tmp_path,
        run_gh=fake_gh,
        monotonic=lambda: clock[0],
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        utc_now=lambda: dt.datetime(2026, 12, 25, 18, 0, 5, tzinfo=dt.UTC),
        nonce_factory=lambda: NONCE,
    )
    assert res.run_id == 888
    assert res.passed_cases == 2
    assert res.shards == 2
    # prepare (40s -> 1m) + shard 1 (75s -> 2m) + shard 2 (70s -> 2m) + verify (13s -> 1m) = 6 runner-min
    assert res.runner_minutes == 6
    assert "GitHub run 888 attempt 1" in res.summary()
    assert "6 free runner-min" in res.summary()


@pytest.mark.usefixtures("proof_publisher")
def test_rerun_attempt_and_started_shard_refuse_acceptance_and_fallback(tmp_path: Path) -> None:
    """Defect class (Opus points 1 & 4): rerun attempt >= 2 clears a failure, or started shard falls back on timeout."""
    files = ["tests/test_a.py", "tests/test_b.py"]
    plan = _make_plan(tmp_path, files, shards=2)
    receipts = _passing_shard_receipts(tmp_path, plan)

    # Planted fault: attempt 2 must be rejected in aggregate and host verification.
    rec_attempt2, ok_attempt2 = release_proofs.aggregate_and_verify_receipts(
        plan=plan, shard_receipts=receipts, repository=REPO, run_id=9100, run_attempt=2,
    )
    assert ok_attempt2 is False
    assert "run_attempt must be 1" in str(rec_attempt2["failure_reason"])

    rec_ok, ok = release_proofs.aggregate_and_verify_receipts(
        plan=plan, shard_receipts=receipts, repository=REPO, run_id=9101, run_attempt=1, run_head_sha=COMMIT_SHA,
    )
    assert ok is True
    with pytest.raises(release_proofs.GitHubProofFailure) as exc_att:
        release_proofs.validate_proof_receipt(
            rec_ok,
            repository=REPO,
            run_id=9101,
            run_event="workflow_dispatch",
            run_conclusion="success",
            expected_commit=COMMIT_SHA,
            expected_baseline=BASELINE,
            expected_product_commit=PRODUCT_SHA,
            expected_wheel_sha256=WHEEL_SHA,
            expected_nonce=NONCE,
            expected_files=files,
            run_attempt=2,
        )
    assert exc_att.value.reason == "wrong_attempt"

    with pytest.raises(release_proofs.GitHubProofFailure) as exc_wf:
        release_proofs.validate_proof_receipt(
            rec_ok,
            repository=REPO,
            run_id=9101,
            run_event="workflow_dispatch",
            run_conclusion="success",
            expected_commit=COMMIT_SHA,
            expected_baseline=BASELINE,
            expected_product_commit=PRODUCT_SHA,
            expected_wheel_sha256=WHEEL_SHA,
            expected_nonce=NONCE,
            expected_files=files,
            run_workflow_path=".github/workflows/other.yml",
        )
    assert exc_wf.value.reason == "wrong_workflow"

    # Planted fault: inconsistent snapshot SHA-256 across shards must fail aggregate verification.
    snap_a = dict(receipts[0], snapshot_sha256="1" * 64)
    snap_b = dict(receipts[1], snapshot_sha256="2" * 64)
    rec_snap, ok_snap = release_proofs.aggregate_and_verify_receipts(
        plan=plan, shard_receipts=[snap_a, snap_b], repository=REPO, run_id=9102,
    )
    assert ok_snap is False
    assert "inconsistent adoption snapshot SHA-256" in str(rec_snap["failure_reason"])

    # Planted fault: once a product-test shard has started, cancellation/timeout MUST fail closed (never fall back).
    clock = [0.0]

    def fake_gh_started_then_cancelled(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        if cmd[:3] == ["gh", "workflow", "run"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["gh", "api"]:
            clock[0] += 5.0
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "workflow_runs": [{
                        "id": 9103,
                        "event": "workflow_dispatch",
                        "head_branch": "main",
                        "head_sha": COMMIT_SHA,
                        "path": release_proofs.PROOF_WORKFLOW_PATH,
                        "run_attempt": 1,
                        "display_title": f"Release proof {COMMIT_SHA} ({NONCE})",
                        "status": "in_progress",
                        "conclusion": "",
                        "created_at": "2026-12-25T18:00:00Z",
                    }]
                }),
                "",
            )
        if cmd[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "status": "completed",
                    "conclusion": "cancelled",
                    "event": "workflow_dispatch",
                    "attempt": 1,
                    "headSha": COMMIT_SHA,
                    "jobs": [
                        {"name": "Product tests (shard 1)", "status": "completed", "startedAt": "2026-12-25T18:00:20Z"},
                    ],
                }),
                "",
            )
        if cmd[:3] == ["gh", "run", "download"]:
            return subprocess.CompletedProcess(cmd, 1, "", "no artifact")
        raise AssertionError(f"unexpected gh call: {cmd}")

    with pytest.raises(release_proofs.GitHubProofFailure) as exc_after:
        release_proofs.run_github_product_tests(
            repository=REPO,
            commit_sha=COMMIT_SHA,
            baseline_tag=BASELINE,
            product_commit=PRODUCT_SHA,
            wheel_sha256=WHEEL_SHA,
            expected_files=files,
            work_dir=tmp_path,
            run_gh=fake_gh_started_then_cancelled,
            monotonic=lambda: clock[0],
            sleep=lambda s: clock.__setitem__(0, clock[0] + s),
            utc_now=lambda: dt.datetime(2026, 12, 25, 18, 0, 5, tzinfo=dt.UTC),
            nonce_factory=lambda: NONCE,
        )
    assert exc_after.value.reason == "github_cancelled_after_start"


def test_cut_affected_product_tests_uses_github_and_never_falls_back_on_test_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: Cut falls back to local tests on a real GitHub test failure, or ignores fallback on GitHub outage."""
    work = tmp_path / "work"
    work.mkdir()
    product = work / "product"
    product.mkdir()
    subprocess.run(["git", "init", "--quiet", str(product)], check=True)
    subprocess.run(["git", "-C", str(product), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(product), "config", "user.email", "test@example.invalid"], check=True)
    (product / "tests").mkdir()
    (product / "tests/test_one.py").write_text("from lu_machinery.common import test_slots\ndef test_ok(): pass\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(product), "add", "."], check=True)
    subprocess.run(["git", "-C", str(product), "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-m", "init"], check=True)
    wheel = work / "lu_machinery-0.1.153-py3-none-any.whl"
    wheel.write_bytes(b"candidate-wheel-bytes")

    changed = "lu_machinery/common/test_slots.py"
    monkeypatch.setattr(release_cut.Cut, "release_targets", lambda *_: ({changed}, {changed: b""}))

    cut = release_cut.Cut(
        work=work,
        dry_run=True,
        machinery_remote="https://github.com/agentic-machinery/machinery.git",
        product_remote="https://github.com/learn-ukrainian/learn-ukrainian.github.io.git",
        machinery_repo=REPO,
        product_repo="learn-ukrainian/learn-ukrainian.github.io",
        host_python=Path("/usr/bin/python3"),
        primary=tmp_path,
        alert=False,
        x_agent="agy/test",
        head=COMMIT_SHA,
        baseline="0.1.152",
        product_tests_mode="auto",
    )

    sandbox_called = [False]
    monkeypatch.setattr(cut, "_sandboxed", lambda *a, **kw: sandbox_called.__setitem__(0, True))

    # Case 1: real GitHub test failure MUST raise CutError and MUST NOT fall back to local sandbox.
    def fail_test(**_kwargs):
        raise release_proofs.GitHubProofFailure(
            "planted failure: tests/test_one.py::test_ok",
            reason="proof_failed",
            run_id=501,
            failed_nodes=("tests/test_one.py::test_ok",),
        )

    monkeypatch.setattr(release_proofs, "run_github_product_tests", fail_test)
    with pytest.raises(release_cut.CutError, match=r"tests/test_one\.py::test_ok"):
        cut.affected_product_tests(Path("/usr/bin/python3"), product, wheel)
    assert sandbox_called[0] is False

    # Case 2: GitHub slow/unavailable fallback in auto mode falls back cleanly to local sandbox
    # and records one plain sentence in cut.log and in the returned acceptance summary.
    def slow_github(**_kwargs):
        raise release_proofs.GitHubProofFallback(
            "GitHub stayed queued past 60s", reason="startup_slow", run_id=502, waited_s=60.0
        )

    monkeypatch.setattr(release_proofs, "run_github_product_tests", slow_github)
    monkeypatch.setattr(cut, "_consumer_interpreter", lambda py, *_a, **_kw: py)
    monkeypatch.setattr(cut, "refresh_adopt_snapshot", lambda *_: None)

    def local_sandbox(argv, **_kwargs):
        sandbox_called[0] = True
        _write_junit(work / "product-affected.xml", [("tests/test_one.py", "test_ok", "passed")])
        return subprocess.CompletedProcess([str(x) for x in argv], 0, "", "")

    monkeypatch.setattr(cut, "_sandboxed", local_sandbox)
    summary = cut.affected_product_tests(Path("/usr/bin/python3"), product, wheel)
    assert sandbox_called[0] is True
    expected_sentence = "GitHub product tests fell back to our server after 60s (startup_slow); ran locally instead."
    assert summary == f"1 file(s), 1 case(s) passed with the candidate ({expected_sentence})"
    assert expected_sentence in (work / "cut.log").read_text(encoding="utf-8")

    # Case 3: explicit --product-tests=github refuses fallback when GitHub is unavailable.
    cut.product_tests_mode = "github"
    sandbox_called[0] = False
    with pytest.raises(release_cut.CutError, match="disables local fallback"):
        cut.affected_product_tests(Path("/usr/bin/python3"), product, wheel)
    assert sandbox_called[0] is False


def test_release_proof_workflow_enforces_least_privilege_and_exact_wheel_check() -> None:
    """Defect class: release-proof.yml grants write permissions, exposes unverified wheels, or uses unpinned actions."""
    data = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert data["permissions"] == {}
    triggers = data.get("on", data.get(True))
    assert list(triggers.keys()) == ["workflow_dispatch"]
    jobs = data["jobs"]
    assert set(jobs.keys()) == {"prepare", "product-tests", "consumer-acceptance", "verify"}
    for job_name, job in jobs.items():
        assert job.get("permissions") == {"contents": "read"}, job_name
        assert job.get("runs-on") == "ubuntu-26.04", job_name
        for step in job["steps"]:
            uses = step.get("uses")
            if isinstance(uses, str) and not uses.startswith("./"):
                assert "@" in uses and len(uses.split("@", 1)[1]) == 40, f"unpinned action in {job_name}: {uses}"
                assert not uses.startswith("actions/cache/save@"), f"default-branch cache save forbidden in {job_name}"
                if uses.startswith("actions/checkout@"):
                    ref = (step.get("with") or {}).get("ref", "")
                    assert "inputs." not in str(ref), f"untrusted input checkout ref in {job_name}: {ref}"

    text = WORKFLOW.read_text(encoding="utf-8")
    assert "SOURCE_DATE_EPOCH" in text
    assert "actual_sha256" in text and "EXPECTED_SHA256" in text
    assert "retention-days: 1" in text
    assert "persist-credentials: false" in text
    assert "refs/heads/main" in text
    assert "grep -Fxq --" in text
    assert "--is-shallow-repository" in text


def _extract_workflow_step_run(workflow_path: Path, job_name: str, step_name: str) -> str:
    data = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    for step in data["jobs"][job_name]["steps"]:
        if isinstance(step, dict) and step.get("name") == step_name:
            run_text = step.get("run")
            assert isinstance(run_text, str)
            return run_text
    raise AssertionError(f"step {step_name!r} not found in job {job_name!r}")


def _extract_block(script: str, start_marker: str, end_marker: str) -> str:
    lines = script.splitlines()
    start_idx = next(i for i, line in enumerate(lines) if start_marker in line)
    end_idx = next(i for i in range(start_idx + 1, len(lines)) if end_marker in lines[i])
    return "\n".join(lines[start_idx : end_idx + 1]) + "\n"


def _consumer_workflow() -> str:
    return _extract_workflow_step_run(
        WORKFLOW, "consumer-acceptance", "Run consumer collection, key tests, and Verify Agent Deployment",
    )


def test_failed_collection_still_reaches_receipt_under_pipefail() -> None:
    """A missing success line must not abort the workflow before recording the collection error."""
    block = _extract_block(_consumer_workflow(), "collect_rc=$?", "fi")
    result = subprocess.run(
        ["bash", "-c", 'set -uo pipefail\ncollect_out="collection failed"\n(exit 2)\n' + block
         + 'printf "%s/%s" "$collect_rc" "$collect_summary"'],
        text=True, capture_output=True, check=True,
    )
    assert result.stdout.endswith("2/collection failed")


def test_workflow_deploy_binds_the_candidate_in_private_state(tmp_path: Path) -> None:
    """A runner without a host binding must still resolve the candidate through the product launcher."""
    product = tmp_path / "product"
    candidate = product / ".venv/bin/python"
    subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", candidate.parent.parent], check=True)
    site = next((product / ".venv/lib").glob("python*/site-packages"))
    (site / "fixture.pth").write_text(f"{ROOT}\n{sysconfig.get_path('purelib')}\n", encoding="utf-8")
    npm = candidate.parent / "npm"
    npm.write_text(
        '#!/bin/sh\nexec "$LU_PYTHON" -I - <<\'PY\'\n'
        'import os, sys\n'
        'from pathlib import Path\n'
        'from lu_machinery.host_context import load_host_context\n'
        'assert Path(os.environ["LU_HOST_CONTEXT"]).is_relative_to(Path.cwd().parent)\n'
        'context = load_host_context(role="state")\n'
        'assert context.products[context.default_product].python == Path(sys.executable)\n'
        'assert context.state_root == Path(os.environ["LU_STATE_ROOT"])\n'
        'assert context.state_root.is_relative_to(Path.cwd().parent)\n'
        'PY\n', encoding="utf-8",
    )
    npm.chmod(0o755)
    block = _extract_block(_consumer_workflow(), "key_rc=$?", "deploy_rc=$?")
    result = subprocess.run(
        ["bash", "-c", 'set -uo pipefail\ntrue\n' + block + 'exit "$deploy_rc"'], cwd=product,
        env={"PATH": os.environ["PATH"], "work": str(tmp_path), "candidate": str(candidate),
             "product": str(product), "VERSION": "0.1.999"}, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr


def _make_linear_repo(repo: Path, commits: int = 2000) -> dict[str, str]:
    """Build a synthetic linear Git repo on branch `main` (>64 KB rev-list), independent of checkout depth."""
    subprocess.run(["git", "init", "--quiet", "--initial-branch=main", str(repo)], check=True)
    stream = "".join(
        (
            f"commit refs/heads/main\n"
            f"mark :{i}\n"
            f"committer Test <test@example.invalid> {1700000000 + i} +0000\n"
            f"data 1\nx\n"
            + ("M 100644 inline README.md\ndata 2\nx\n" if i == 1 else f"from :{i - 1}\n")
        )
        for i in range(1, commits + 1)
    )
    subprocess.run(["git", "-C", str(repo), "fast-import", "--quiet"], input=stream, text=True, check=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "--quiet", "main"], check=True)
    return {
        "head": subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip(),
        "head_2": subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD~2"], text=True).strip(),
        "head_5": subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD~5"], text=True).strip(),
    }


def test_workflow_shell_first_parent_and_needs_history_execute_cleanly_under_pipefail(tmp_path: Path) -> None:
    """Defect class (F1, F2, F6, F8, F9): workflow shell fails under pipefail, depth-1 CI checkouts, or unshallow."""
    # Extract the actual shell blocks directly from .github/workflows/release-proof.yml (not copies).
    build_run = _extract_workflow_step_run(WORKFLOW, "prepare", "Build deterministic candidate wheel and verify exact SHA-256")
    plan_run = _extract_workflow_step_run(WORKFLOW, "prepare", "Select affected product tests and build shard plan")
    shard_run = _extract_workflow_step_run(WORKFLOW, "product-tests", "Build product environment and candidate overlay")

    build_fp_block = _extract_block(
        build_run,
        'work="$RUNNER_TEMP/release-proof"',
        'git archive --format=tar "$COMMIT_SHA"',
    )
    # Stop right before `git archive` so we test the exact first-parent guard lines from the workflow file.
    build_fp_guard = "\n".join(build_fp_block.splitlines()[:-1]) + "\n"

    plan_fp_block = _extract_block(
        plan_run,
        'product="$GITHUB_WORKSPACE/product"',
        'git -C "$product" checkout --quiet --detach "$PRODUCT_COMMIT"',
    )
    plan_fp_guard = "\n".join(plan_fp_block.splitlines()[:-1]) + "\n"

    shard_fp_block = _extract_block(
        shard_run,
        'product="$GITHUB_WORKSPACE/product"',
        'git -C "$product" checkout --quiet --detach "$PRODUCT_COMMIT"',
    )
    shard_fp_guard = "\n".join(shard_fp_block.splitlines()[:-1]) + "\n"

    jq_block = _extract_block(
        plan_run,
        'needs_history="$(',
        'elapsed="$((',
    )
    jq_guard = "\n".join(jq_block.splitlines()[:-1]) + "\n"

    # Synthetic 2,500-commit repo (>100 KB rev-list > 64 KB pipe buffer), independent of outer checkout fetch-depth.
    synth_repo = tmp_path / "synth-main"
    shas = _make_linear_repo(synth_repo, commits=2500)
    build_temp = tmp_path / "rt-build"
    build_temp.mkdir()
    for valid_sha in (shas["head"], shas["head_2"]):
        res = subprocess.run(
            ["bash", "-c", "set -euo pipefail\n" + build_fp_guard],
            cwd=synth_repo,
            env={**os.environ, "RUNNER_TEMP": str(build_temp), "COMMIT_SHA": valid_sha},
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"workflow build first-parent check rejected {valid_sha}: {res.stderr}"

    bad_build = subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + build_fp_guard],
        cwd=synth_repo,
        env={**os.environ, "RUNNER_TEMP": str(build_temp), "COMMIT_SHA": "0" * 40},
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_build.returncode != 0

    # Exercise BOTH plan and shard guards with isolated RUNNER_TEMP per case on:
    # 1. A complete 2,500-commit clone (>64 KB rev-list: catches SIGPIPE and --unshallow on complete repo).
    # 2. A fresh depth-2 shallow clone with HEAD~5 (outside shallow depth: actually executes fetch --unshallow).
    full_ws = tmp_path / "full-ws"
    full_ws.mkdir()
    subprocess.run(["git", "clone", "--quiet", "--no-tags", f"file://{synth_repo}", str(full_ws / "product")], check=True)
    for label, guard in (("plan", plan_fp_guard), ("shard", shard_fp_guard)):
        rt_full = tmp_path / f"rt-{label}-full"
        (rt_full / "release-proof").mkdir(parents=True)
        r_old_full = subprocess.run(
            ["bash", "-c", 'set -euo pipefail\nwork="$RUNNER_TEMP/release-proof"\n' + guard],
            env={**os.environ, "RUNNER_TEMP": str(rt_full), "GITHUB_WORKSPACE": str(full_ws), "PRODUCT_COMMIT": shas["head_5"]},
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_old_full.returncode == 0, f"{label} complete clone rejected ancestor: {r_old_full.stderr}"

        rt_foreign = tmp_path / f"rt-{label}-foreign"
        (rt_foreign / "release-proof").mkdir(parents=True)
        r_foreign = subprocess.run(
            ["bash", "-c", 'set -euo pipefail\nwork="$RUNNER_TEMP/release-proof"\n' + guard],
            env={**os.environ, "RUNNER_TEMP": str(rt_foreign), "GITHUB_WORKSPACE": str(full_ws), "PRODUCT_COMMIT": "0" * 40},
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_foreign.returncode == 1, f"{label} complete clone foreign SHA rc={r_foreign.returncode}: {r_foreign.stderr}"
        assert "not a first-parent commit" in r_foreign.stdout + r_foreign.stderr

        shallow_ws = tmp_path / f"shallow-{label}"
        shallow_ws.mkdir()
        shallow_product = shallow_ws / "product"
        subprocess.run(
            ["git", "clone", "--quiet", "--depth=2", "--no-tags", f"file://{synth_repo}", str(shallow_product)],
            check=True,
        )
        assert subprocess.check_output(
            ["git", "-C", str(shallow_product), "rev-parse", "--is-shallow-repository"], text=True
        ).strip() == "true"
        rt_shallow = tmp_path / f"rt-{label}-shallow"
        (rt_shallow / "release-proof").mkdir(parents=True)
        r_unshallow = subprocess.run(
            ["bash", "-c", 'set -euo pipefail\nwork="$RUNNER_TEMP/release-proof"\n' + guard],
            env={**os.environ, "RUNNER_TEMP": str(rt_shallow), "GITHUB_WORKSPACE": str(shallow_ws), "PRODUCT_COMMIT": shas["head_5"]},
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_unshallow.returncode == 0, f"{label} shallow unshallow rejected HEAD~5: {r_unshallow.stderr}"
        assert subprocess.check_output(
            ["git", "-C", str(shallow_product), "rev-parse", "--is-shallow-repository"], text=True
        ).strip() == "false"

    # Execute the exact workflow jq extraction block for both false and true.
    for expected in ("false", "true"):
        r_jq = subprocess.run(
            ["bash", "-c", "set -euo pipefail\n" + jq_guard + 'printf "%s" "$needs_history"\n'],
            env={**os.environ, "summary": json.dumps({"needs_history": expected == "true"})},
            capture_output=True,
            text=True,
            check=False,
        )
        assert r_jq.returncode == 0 and r_jq.stdout == expected, f"jq_guard failed for {expected}: {r_jq.stderr}"


@pytest.mark.usefixtures("proof_publisher")
def test_unconfirmed_cancel_and_listing_errors_fail_closed_instead_of_falling_back(tmp_path: Path) -> None:
    """Defect class (F3 & F7): failed cancel on queued run or late listing outage falls back while run stays live."""
    # Case 1: cancel fails and run remains queued -> must raise GitHubProofFailure(cancel_unconfirmed).
    clock = [0.0]

    def fake_gh_queued_cancel_fail(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        if cmd[:3] == ["gh", "workflow", "run"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["gh", "api"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "workflow_runs": [{
                        "id": 9201,
                        "event": "workflow_dispatch",
                        "head_branch": "main",
                        "display_title": f"Release proof {COMMIT_SHA} ({NONCE})",
                        "status": "queued",
                        "conclusion": "",
                        "created_at": "2026-12-25T18:00:00Z",
                    }]
                }),
                "",
            )
        if cmd[:3] == ["gh", "run", "cancel"]:
            return subprocess.CompletedProcess(cmd, 1, "", "HTTP 500")
        if cmd[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"status": "queued", "conclusion": "", "jobs": []}), "")
        raise AssertionError(f"unexpected gh call: {cmd}")

    with pytest.raises(release_proofs.GitHubProofFailure) as exc_cancel:
        release_proofs.run_github_product_tests(
            repository=REPO,
            commit_sha=COMMIT_SHA,
            baseline_tag=BASELINE,
            product_commit=PRODUCT_SHA,
            wheel_sha256=WHEEL_SHA,
            expected_files=["tests/test_a.py"],
            work_dir=tmp_path,
            startup_timeout_s=20.0,
            poll_interval_s=5.0,
            run_gh=fake_gh_queued_cancel_fail,
            monotonic=lambda: clock[0],
            sleep=lambda s: clock.__setitem__(0, clock[0] + s),
            utc_now=lambda: dt.datetime(2026, 12, 25, 18, 0, 5, tzinfo=dt.UTC),
            nonce_factory=lambda: NONCE,
        )
    assert exc_cancel.value.reason == "cancel_unconfirmed"

    # Case 2: one early empty listing followed by HTTP errors until deadline -> listing_unavailable, not fallback.
    clock2 = [0.0]
    api_calls = [0]

    def fake_gh_empty_then_fail(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        if cmd[:3] == ["gh", "workflow", "run"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["gh", "api"]:
            api_calls[0] += 1
            if api_calls[0] == 1:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"workflow_runs": []}), "")
            return subprocess.CompletedProcess(cmd, 1, "", "HTTP 502")
        raise AssertionError(f"unexpected gh call: {cmd}")

    with pytest.raises(release_proofs.GitHubProofFailure) as exc_list:
        release_proofs.run_github_product_tests(
            repository=REPO,
            commit_sha=COMMIT_SHA,
            baseline_tag=BASELINE,
            product_commit=PRODUCT_SHA,
            wheel_sha256=WHEEL_SHA,
            expected_files=["tests/test_a.py"],
            work_dir=tmp_path,
            startup_timeout_s=20.0,
            poll_interval_s=5.0,
            run_gh=fake_gh_empty_then_fail,
            monotonic=lambda: clock2[0],
            sleep=lambda s: clock2.__setitem__(0, clock2[0] + s),
            utc_now=lambda: dt.datetime(2026, 12, 25, 18, 0, 5, tzinfo=dt.UTC),
            nonce_factory=lambda: NONCE,
        )
    assert exc_list.value.reason == "listing_unavailable"

    # Case 3 (F7): queued run seen, then last listing times out at deadline, cancel confirms zero shards -> fallback.
    clock3 = [0.0]
    api_calls3 = [0]

    def fake_gh_queued_then_timeout(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        if cmd[:3] == ["gh", "workflow", "run"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["gh", "api"]:
            api_calls3[0] += 1
            if api_calls3[0] == 1:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({
                        "workflow_runs": [{
                            "id": 9203,
                            "event": "workflow_dispatch",
                            "head_branch": "main",
                            "display_title": f"Release proof {COMMIT_SHA} ({NONCE})",
                            "status": "queued",
                            "conclusion": "",
                            "created_at": "2026-12-25T18:00:00Z",
                        }]
                    }),
                    "",
                )
            clock3[0] = 65.0
            raise subprocess.TimeoutExpired(cmd, 60)
        if cmd[:3] == ["gh", "run", "cancel"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({"status": "completed", "conclusion": "cancelled", "jobs": []}),
                "",
            )
        raise AssertionError(f"unexpected gh call: {cmd}")

    with pytest.raises(release_proofs.GitHubProofFallback) as exc_fb:
        release_proofs.run_github_product_tests(
            repository=REPO,
            commit_sha=COMMIT_SHA,
            baseline_tag=BASELINE,
            product_commit=PRODUCT_SHA,
            wheel_sha256=WHEEL_SHA,
            expected_files=["tests/test_a.py"],
            work_dir=tmp_path,
            startup_timeout_s=60.0,
            poll_interval_s=5.0,
            run_gh=fake_gh_queued_then_timeout,
            monotonic=lambda: clock3[0],
            sleep=lambda s: clock3.__setitem__(0, clock3[0] + s),
            utc_now=lambda: dt.datetime(2026, 12, 25, 18, 0, 5, tzinfo=dt.UTC),
            nonce_factory=lambda: NONCE,
        )
    assert exc_fb.value.reason == "startup_slow"
    assert exc_fb.value.run_id == 9203


@pytest.mark.usefixtures("proof_publisher")
def test_proof_start_cannot_bypass_publisher_or_log_transport_details(tmp_path: Path) -> None:
    """An untrusted destination must never reach transport, even through the pre-cut caller."""
    calls = []

    def refuse(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, 1, "", "sensitive-detail")

    for repo in ("unit/public", REPO):
        with pytest.raises(release_proofs.GitHubProofFallback) as exc:
            release_proofs.run_github_product_tests(
                repository=repo, commit_sha=COMMIT_SHA, baseline_tag=BASELINE, product_commit=PRODUCT_SHA,
                wheel_sha256=WHEEL_SHA, expected_files=["a.py"], work_dir=tmp_path, run_gh=refuse,
                nonce_factory=lambda: NONCE,
            )
        assert exc.value.reason == "dispatch_refused"
        assert len(calls) == int(repo == REPO)
        assert "sensitive-detail" not in str(exc.value)
    assert calls[0] == [
        "gh", "workflow", "run", "release-proof.yml", "--repo", REPO, "--ref=main",
        f"--raw-field=commit_sha={COMMIT_SHA}", f"--raw-field=baseline_tag={BASELINE}",
        f"--raw-field=product_commit={PRODUCT_SHA}", f"--raw-field=wheel_sha256={WHEEL_SHA}",
        "--raw-field=shards=1", f"--raw-field=proof_nonce={NONCE}",
    ]


@pytest.mark.parametrize("ref", [COMMIT_SHA, "feature/untrusted"])
def test_github_proof_refuses_dispatch_from_non_main_branch(tmp_path: Path, ref: str) -> None:
    """Defect class: release-proof.yml is dispatched from a feature branch or a commit instead of main."""
    with pytest.raises(ValueError, match="workflow_ref must be 'main'"):
        release_proofs.run_github_product_tests(
            repository=REPO,
            commit_sha=COMMIT_SHA,
            baseline_tag=BASELINE,
            product_commit=PRODUCT_SHA,
            wheel_sha256=WHEEL_SHA,
            expected_files=["tests/test_a.py"],
            work_dir=tmp_path,
            workflow_ref=ref,
            run_gh=lambda *_: pytest.fail("untrusted ref reached transport"),
        )


def test_cut_build_passes_commit_epoch_source_date_epoch_for_reproducible_wheels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: Cut.build omits SOURCE_DATE_EPOCH, making local and GitHub wheels have different SHA-256."""
    seed = tmp_path / "seed"
    seed.mkdir()
    subprocess.run(["git", "init", "--quiet", str(seed)], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.email", "test@example.invalid"], check=True)
    (seed / "pyproject.toml").write_text('[project]\nname = "lu-machinery"\nversion = "0.1.153"\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    commit_env = {
        **os.environ,
        "GIT_AUTHOR_DATE": "1798224068 +0000",
        "GIT_COMMITTER_DATE": "1798224068 +0000",
    }
    subprocess.run(
        ["git", "-C", str(seed), "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-m", "seed"],
        check=True,
        env=commit_env,
    )
    head = subprocess.check_output(["git", "-C", str(seed), "rev-parse", "HEAD"], text=True).strip()

    work = tmp_path / "work"
    work.mkdir()
    (work / "home").mkdir()
    (work / "tmp").mkdir()
    subprocess.run(["git", "clone", "--quiet", str(seed), str(work / "machinery")], check=True)

    captured_env: dict[str, str] = {}
    real_run = release_cut.Cut.run

    def fake_run(self_cut, argv, **kwargs):
        cmd = [str(x) for x in argv]
        if "export" in cmd:
            return subprocess.CompletedProcess(cmd, 0, "build==1.6.1 --hash=sha256:" + "0" * 64 + "\n", "")
        if len(cmd) >= 4 and cmd[1:4] == ["-I", "-m", "venv"]:
            venv_dir = Path(cmd[4])
            (venv_dir / "bin").mkdir(parents=True, exist_ok=True)
            py = venv_dir / "bin" / "python"
            py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            py.chmod(0o755)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if len(cmd) >= 5 and cmd[1:5] == ["-I", "-m", "pip", "install"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if len(cmd) >= 4 and cmd[1:4] == ["-I", "-m", "build"]:
            captured_env.update(kwargs.get("env") or {})
            dist = Path(cmd[cmd.index("--outdir") + 1])
            (dist / "lu_machinery-0.1.153-py3-none-any.whl").write_bytes(b"wheel")
            (dist / "lu_machinery-0.1.153.tar.gz").write_bytes(b"sdist")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(self_cut, argv, **kwargs)

    monkeypatch.setattr(release_cut.Cut, "run", fake_run)
    cut = release_cut.Cut(
        work=work,
        dry_run=True,
        machinery_remote="",
        product_remote="",
        machinery_repo=REPO,
        product_repo="learn-ukrainian/learn-ukrainian.github.io",
        host_python=Path("/usr/bin/python3"),
        primary=tmp_path,
        alert=False,
        x_agent="agy/test",
        head=head,
    )
    cut.uv = Path("/usr/bin/uv")
    files = cut.build("0.1.153")
    assert captured_env.get("SOURCE_DATE_EPOCH") == "1798224068"
    assert captured_env.get("PYTHONHASHSEED") == "0"
    assert hashlib.sha256(files["wheel"].read_bytes()).hexdigest() in files["sums"].read_text(encoding="utf-8")


def test_pre_cut_github_proof_reused_without_dispatch_and_attaches_in_progress(tmp_path: Path) -> None:
    """Defect class: cut dispatches a duplicate GitHub proof instead of reusing a fresh pre-cut proof or attaching to one in flight."""
    files = ["tests/test_a.py", "tests/test_b.py"]
    plan = _make_plan(tmp_path, files, shards=2)
    receipt, ok = release_proofs.aggregate_and_verify_receipts(
        plan=plan, shard_receipts=_passing_shard_receipts(tmp_path, plan),
        repository=REPO, run_id=9501, run_attempt=1, run_head_sha=COMMIT_SHA,
    )
    assert ok is True
    dispatches: list[list[str]] = []
    now = dt.datetime(2026, 12, 25, 21, 0, 0, tzinfo=dt.UTC)

    def fake_gh_completed(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        if cmd[:3] == ["gh", "workflow", "run"]:
            dispatches.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["gh", "api"] and "workflows/release-proof.yml/runs" in cmd[2]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "workflow_runs": [{
                    "id": 9501, "event": "workflow_dispatch", "head_branch": "main",
                    "path": release_proofs.PROOF_WORKFLOW_PATH, "head_sha": COMMIT_SHA,
                    "run_attempt": 1, "status": "completed", "conclusion": "success",
                    "display_title": f"Release proof {COMMIT_SHA} ({NONCE})",
                    "html_url": "https://github.com/agentic-machinery/machinery/actions/runs/9501",
                    "created_at": "2026-12-25T20:40:00Z",
                }]
            }), "")
        if cmd[:3] == ["gh", "run", "download"]:
            out_dir = Path(cmd[cmd.index("--dir") + 1])
            (out_dir / "release-proof-receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:3] == ["gh", "run", "view"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "url": "https://github.com/agentic-machinery/machinery/actions/runs/9501",
                "jobs": [{"name": "prepare", "startedAt": "2026-12-25T20:40:05Z", "completedAt": "2026-12-25T20:40:45Z"}],
            }), "")
        raise AssertionError(f"unexpected gh call: {cmd}")

    reused = release_proofs.run_github_product_tests(
        repository=REPO, commit_sha=COMMIT_SHA, baseline_tag=BASELINE, product_commit=PRODUCT_SHA,
        wheel_sha256=WHEEL_SHA, expected_files=files, work_dir=tmp_path / "reuse",
        reuse_existing=True, run_gh=fake_gh_completed, utc_now=lambda: now,
    )
    assert dispatches == []
    assert reused.reused is True
    assert reused.run_id == 9501
    assert reused.passed_cases == 2
    assert "pre-cut reused" in reused.summary()

    # In-progress pre-cut run: attach when explicitly hinted (matching product_commit) without dispatching a duplicate.
    receipt2, ok2 = release_proofs.aggregate_and_verify_receipts(
        plan=plan, shard_receipts=_passing_shard_receipts(tmp_path, plan),
        repository=REPO, run_id=9502, run_attempt=1, run_head_sha=COMMIT_SHA,
    )
    assert ok2 is True
    view_calls = [0]
    in_progress_row = {
        "id": 9502, "event": "workflow_dispatch", "head_branch": "main",
        "path": release_proofs.PROOF_WORKFLOW_PATH, "head_sha": COMMIT_SHA,
        "run_attempt": 1, "status": "in_progress", "conclusion": "",
        "display_title": f"Release proof {COMMIT_SHA} ({NONCE})",
        "html_url": "https://github.com/agentic-machinery/machinery/actions/runs/9502",
        "created_at": "2026-12-25T20:58:00Z",
    }

    def fake_gh_in_progress(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        if cmd[:3] == ["gh", "workflow", "run"]:
            dispatches.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[:2] == ["gh", "api"] and "/actions/runs/9502" in cmd[2]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(in_progress_row), "")
        if cmd[:2] == ["gh", "api"]:
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"workflow_runs": [in_progress_row]}), "")
        if cmd[:3] == ["gh", "run", "view"]:
            view_calls[0] += 1
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "status": "completed", "conclusion": "success", "event": "workflow_dispatch",
                "attempt": 1, "headSha": COMMIT_SHA, "jobs": [],
            }), "")
        if cmd[:3] == ["gh", "run", "download"]:
            out_dir = Path(cmd[cmd.index("--dir") + 1])
            (out_dir / "release-proof-receipt.json").write_text(json.dumps(receipt2), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"unexpected gh call: {cmd}")

    attached = release_proofs.run_github_product_tests(
        repository=REPO, commit_sha=COMMIT_SHA, baseline_tag=BASELINE, product_commit=PRODUCT_SHA,
        wheel_sha256=WHEEL_SHA, expected_files=files, work_dir=tmp_path / "attach",
        reuse_existing=True, preferred_run_id=9502, run_gh=fake_gh_in_progress, utc_now=lambda: now,
    )
    assert dispatches == []
    assert view_calls[0] == 1
    assert attached.run_id == 9502
    assert attached.reused is True

    # F2: an unhinted in-progress run (whose product_commit is unknown) must NOT be attached to;
    # discovery returns (None, None) so the cut dispatches a fresh proof for its own product checkout.
    assert release_proofs.find_or_verify_existing_github_proof(
        repository=REPO, commit_sha=COMMIT_SHA, baseline_tag=BASELINE, product_commit="e" * 40,
        wheel_sha256=WHEEL_SHA, expected_files=files, work_dir=tmp_path / "unhinted-in-flight",
        run_gh=fake_gh_in_progress, utc_now=lambda: now,
    ) == (None, None)


def test_planted_fault_missing_red_late_and_foreign_pre_cut_proofs_stop_or_fallback(tmp_path: Path) -> None:
    """Defect class (AC-05 / #3593): missing, red, late/stale, rerun, or foreign pre-cut GitHub proof passes or silently falls back."""
    files = ["tests/test_a.py"]
    plan = _make_plan(tmp_path, files, shards=1)
    good_receipt, ok = release_proofs.aggregate_and_verify_receipts(
        plan=plan, shard_receipts=_passing_shard_receipts(tmp_path, plan),
        repository=REPO, run_id=9601, run_attempt=1, run_head_sha=COMMIT_SHA,
    )
    assert ok is True
    now = dt.datetime(2026, 12, 25, 21, 0, 0, tzinfo=dt.UTC)

    def _run_lookup(run_row: dict[str, Any] | None, receipt_payload: dict[str, Any] | None, *, preferred: int | None = None, require: bool = False):
        def fake_gh(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
            cmd = list(argv)
            if cmd[:2] == ["gh", "api"] and "/actions/runs/" in cmd[2]:
                if run_row is None:
                    return subprocess.CompletedProcess(cmd, 1, "", "404 Not Found")
                return subprocess.CompletedProcess(cmd, 0, json.dumps(run_row), "")
            if cmd[:2] == ["gh", "api"] and "workflows/release-proof.yml/runs" in cmd[2]:
                rows = [run_row] if run_row is not None else []
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"workflow_runs": rows}), "")
            if cmd[:3] == ["gh", "run", "download"]:
                if receipt_payload is None:
                    return subprocess.CompletedProcess(cmd, 1, "", "artifact not found")
                out_dir = Path(cmd[cmd.index("--dir") + 1])
                (out_dir / "release-proof-receipt.json").write_text(json.dumps(receipt_payload), encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            if cmd[:3] == ["gh", "run", "view"]:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({"jobs": []}), "")
            raise AssertionError(f"unexpected gh call: {cmd}")

        return release_proofs.find_or_verify_existing_github_proof(
            repository=REPO, commit_sha=COMMIT_SHA, baseline_tag=BASELINE, product_commit=PRODUCT_SHA,
            wheel_sha256=WHEEL_SHA, expected_files=files, work_dir=tmp_path / f"case-{preferred}-{require}",
            preferred_run_id=preferred, require_existing=require, max_age_s=3600.0,
            run_gh=fake_gh, utc_now=lambda: now,
        )

    base_row = {
        "id": 9601, "event": "workflow_dispatch", "head_branch": "main",
        "path": release_proofs.PROOF_WORKFLOW_PATH, "head_sha": COMMIT_SHA,
        "run_attempt": 1, "status": "completed", "conclusion": "success",
        "display_title": f"Release proof {COMMIT_SHA} ({NONCE})",
        "html_url": "https://github.com/agentic-machinery/machinery/actions/runs/9601",
        "created_at": "2026-12-25T20:30:00Z",
    }

    # 1. Missing proof: require_existing stops with missing_proof; discovery returns (None, None).
    assert _run_lookup(None, None, require=False) == (None, None)
    with pytest.raises(release_proofs.GitHubProofFailure) as missing_exc:
        _run_lookup(None, None, require=True)
    assert missing_exc.value.reason == "missing_proof"

    # 2. Red proof (failed test receipt OR failed workflow without receipt) MUST stop immediately.
    red_receipt = {**good_receipt, "ok": False, "failed": 1, "failed_nodes": ["tests/test_a.py::test_broken"], "failure_reason": "shard 1 failed"}
    with pytest.raises(release_proofs.GitHubProofFailure) as red_exc:
        _run_lookup({**base_row, "conclusion": "failure"}, red_receipt)
    assert red_exc.value.reason == "proof_failed"
    assert red_exc.value.failed_nodes == ("tests/test_a.py::test_broken",)

    with pytest.raises(release_proofs.GitHubProofFailure) as red_no_rec:
        _run_lookup({**base_row, "conclusion": "failure"}, None)
    assert red_no_rec.value.reason == "red_proof_no_receipt"

    # 3. Late/stale proof (> max_age_s): explicit require_existing stops with proof_stale; discovery ignores it.
    stale_row = {**base_row, "created_at": "2026-12-25T10:00:00Z"}
    assert _run_lookup(stale_row, good_receipt, require=False) == (None, None)
    with pytest.raises(release_proofs.GitHubProofFailure) as stale_exc:
        _run_lookup(stale_row, good_receipt, preferred=9601, require=True)
    assert stale_exc.value.reason == "proof_stale"

    # 4. Foreign proofs: wrong branch, wrong workflow path, mismatched wheel SHA-256, rerun attempt=2, missing receipt.
    with pytest.raises(release_proofs.GitHubProofFailure) as foreign_branch:
        _run_lookup({**base_row, "head_branch": "feature/evil"}, good_receipt, preferred=9601, require=True)
    assert foreign_branch.value.reason == "foreign_proof"

    with pytest.raises(release_proofs.GitHubProofFailure) as foreign_wf:
        _run_lookup({**base_row, "path": ".github/workflows/other.yml"}, good_receipt, preferred=9601, require=True)
    assert foreign_wf.value.reason == "foreign_proof"

    with pytest.raises(release_proofs.GitHubProofFailure) as foreign_wheel:
        _run_lookup(base_row, {**good_receipt, "wheel_sha256": ALT_WHEEL_SHA})
    assert foreign_wheel.value.reason == "wheel_sha256_mismatch"

    with pytest.raises(release_proofs.GitHubProofFailure) as rerun_exc:
        _run_lookup({**base_row, "run_attempt": 2}, {**good_receipt, "run_attempt": 2})
    assert rerun_exc.value.reason == "wrong_attempt"

    with pytest.raises(release_proofs.GitHubProofFailure) as no_receipt_exc:
        _run_lookup(base_row, None)
    assert no_receipt_exc.value.reason == "missing_receipt"


def test_pre_cut_hint_record_is_private_fail_closed_and_aligns_first_parent_product_commit(tmp_path: Path) -> None:
    """Defect class: world-readable, symlinked, or stale local hint is trusted, or foreign/lock-diverged product_commit is checked out."""
    state = tmp_path / "state"
    now = dt.datetime(2026, 12, 25, 21, 0, 0, tzinfo=dt.UTC)
    hint_path = release_proofs.pre_cut_record_path(COMMIT_SHA, state_root=state)
    release_proofs.write_pre_cut_record(hint_path, {
        "schema": release_proofs.PRE_CUT_PROOF_SCHEMA,
        "commit_sha": COMMIT_SHA, "baseline_tag": BASELINE, "product_commit": PRODUCT_SHA,
        "wheel_sha256": WHEEL_SHA, "github_run_id": 9701, "updated_at": "2026-12-25T20:55:00Z",
    })
    assert stat.S_IMODE(hint_path.stat().st_mode) == 0o600
    loaded = release_proofs.read_pre_cut_record(COMMIT_SHA, state_root=state, max_age_s=600.0, utc_now=lambda: now)
    assert loaded is not None and loaded["github_run_id"] == 9701

    # Planted fault: stale hint is rejected.
    assert release_proofs.read_pre_cut_record(COMMIT_SHA, state_root=state, max_age_s=60.0, utc_now=lambda: now) is None
    # Planted fault: group/world-readable hint is rejected.
    hint_path.chmod(0o644)
    assert release_proofs.read_pre_cut_record(COMMIT_SHA, state_root=state, max_age_s=600.0, utc_now=lambda: now) is None
    # Planted fault: symlinked hint is rejected via O_NOFOLLOW.
    real_target = tmp_path / "outside.json"
    real_target.write_text(hint_path.read_text(encoding="utf-8"), encoding="utf-8")
    real_target.chmod(0o600)
    hint_path.unlink()
    hint_path.symlink_to(real_target)
    assert release_proofs.read_pre_cut_record(COMMIT_SHA, state_root=state, max_age_s=600.0, utc_now=lambda: now) is None

    # Product alignment: accepts first-parent ancestor when pyproject.toml/uv.lock are unchanged,
    # refuses when uv.lock changed or commit is foreign.
    remote = tmp_path / "product-remote"
    remote.mkdir()
    subprocess.run(["git", "init", "--quiet", "-b", "main", str(remote)], check=True)
    subprocess.run(["git", "-C", str(remote), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(remote), "config", "user.email", "test@example.invalid"], check=True)
    (remote / "pyproject.toml").write_text('[project]\nname = "p"\n', encoding="utf-8")
    (remote / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (remote / "note.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(remote), "add", "."], check=True)
    subprocess.run(["git", "-C", str(remote), "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-m", "c1"], check=True)
    c1 = subprocess.check_output(["git", "-C", str(remote), "rev-parse", "HEAD"], text=True).strip()
    (remote / "note.txt").write_text("v2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(remote), "add", "."], check=True)
    subprocess.run(["git", "-C", str(remote), "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-m", "c2"], check=True)

    work = tmp_path / "work"
    work.mkdir()
    product = work / "product"
    subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--branch", "main", remote.as_uri(), str(product)], check=True)
    cut = release_cut.Cut(
        work=work, dry_run=True, machinery_remote="", product_remote=remote.as_uri(),
        machinery_repo=REPO, product_repo="learn-ukrainian/learn-ukrainian.github.io",
        host_python=Path("/usr/bin/python3"), primary=tmp_path, alert=False, x_agent="agy/test", head=COMMIT_SHA,
    )
    # Foreign SHA is refused.
    assert cut._align_product_to_pre_cut(product, {"product_commit": "e" * 40}) is False
    # Recent first-parent ancestor with unchanged pyproject.toml/uv.lock is aligned.
    assert cut._align_product_to_pre_cut(product, {"product_commit": c1}) is True
    assert subprocess.check_output(["git", "-C", str(product), "rev-parse", "HEAD"], text=True).strip() == c1

    # Commit that modifies uv.lock stops alignment to c1.
    (remote / "uv.lock").write_text("version = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(remote), "add", "."], check=True)
    subprocess.run(["git", "-C", str(remote), "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-m", "c3-lock"], check=True)
    product2 = work / "product2"
    subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--branch", "main", remote.as_uri(), str(product2)], check=True)
    assert cut._align_product_to_pre_cut(product2, {"product_commit": c1}) is False


@pytest.fixture
def setup_cut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def _setup_cut(label: str) -> tuple[release_cut.Cut, Path]:
        work = tmp_path / label
        for name in ("dist", "wheelhouse", "product"):
            (work / name).mkdir(parents=True)
        sums, lock = work / "dist/SHA256SUMS", work / "wheelhouse/consumer.lock"
        sums.write_text("checksums\n", encoding="utf-8")
        lock.write_text("consumer lock\n", encoding="utf-8")
        cut = release_cut.Cut(
            work=work, dry_run=False, machinery_remote="", product_remote="",
            machinery_repo=REPO, product_repo="learn-ukrainian/learn-ukrainian.github.io",
            host_python=tmp_path / "python", primary=tmp_path, alert=False,
            x_agent="agy/test", head=COMMIT_SHA,
        )
        cut.review_outcomes["adopt"] = release_cut.ReleasePrReviewOutcome(
            repository=cut.product_repo, fleet_repo="public", pr=1, kind="adopt",
            branch="release/lu-machinery-0.1.153", head=COMMIT_SHA, base="main", tier="high", risk="high",
            review_profile="infra", decision_owner="claude-cto", custody_status="recorded",
            review_status="dispatched", task_id="t1", run_nonce="n1",
            reviewer_agent="claude", reviewer_model="claude-opus-5-6", reviewer_family="anthropic",
        )
        decision = release_cut.Decision("cut", "ok", "0.1.153")
        monkeypatch.setattr(cut, "preflight", lambda: (decision, ["feat: x (#1)"], "0.1.153"))
        monkeypatch.setattr(cut, "report_release_milestones", lambda **_k: None)
        monkeypatch.setattr(cut, "build", lambda *_: {"sums": sums, "wheel": work / "dist/w.whl"})
        monkeypatch.setattr(cut, "wheelhouse", lambda *_: lock)
        monkeypatch.setattr(cut, "install", lambda *_: work / "accept/bin/python")
        monkeypatch.setattr(cut, "node_provision", lambda *_: {
            "prefix": str(work / "accept/node"), "node": "node", "npm": "npm", "node_version": "22", "npm_version": "10",
        })
        for step in ("node_refusals", "node_isolation", "resources", "prepare_local_adoption",
                     "_reset_product_checkout", "publish", "open_adopt_pr", "alert_cto", "remove_rebuildable_scratch"):
            monkeypatch.setattr(cut, step, lambda *_a, **_k: None)
        monkeypatch.setattr(cut, "consumer_collection", lambda *_a, **_k: "10 collected")
        return cut, work

    return _setup_cut


def test_execute_reuses_verified_pre_cut_canary_and_starts_live_canary_parallel_otherwise(
    setup_cut, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: execute re-runs live canary despite valid pre-cut receipts, or serializes live canary after affected_product_tests."""
    # Case 1: valid pre-cut canary receipts skip live contract_canary() completely and appear in Acceptance notes.
    cut1, _ = setup_cut("reused")
    promoted_notes: list[str] = []
    monkeypatch.setattr(cut1, "promote", promoted_notes.append)
    monkeypatch.setattr(cut1, "affected_product_tests", lambda *_: "2 file(s), 10 case(s) passed")
    monkeypatch.setattr(cut1, "verify_pre_cut_canary", lambda *_: ["agy: PASS (pre-cut t-agy)", "claude: PASS (pre-cut t-claude)", "codex: PASS (pre-cut t-codex)"])
    monkeypatch.setattr(cut1, "contract_canary", lambda: pytest.fail("live contract_canary must not run when pre-cut receipts are verified"))
    assert release_cut.execute(cut1) == 0
    assert "agy: PASS (pre-cut t-agy)" in promoted_notes[0]

    # Case 2: without pre-cut receipts, live contract_canary starts in parallel with affected_product_tests.
    cut2, _ = setup_cut("parallel")
    monkeypatch.setattr(cut2, "promote", lambda _notes: None)
    monkeypatch.setattr(cut2, "verify_pre_cut_canary", lambda *_: None)
    barrier = threading.Barrier(2, timeout=5.0)

    def parallel_affected(*_args):
        barrier.wait()
        return "2 file(s), 10 case(s) passed"

    def parallel_canary():
        barrier.wait()
        return subprocess.CompletedProcess([], 0, "agy: PASS\nclaude: PASS\ncodex: PASS\n", "")

    monkeypatch.setattr(cut2, "affected_product_tests", parallel_affected)
    monkeypatch.setattr(cut2, "contract_canary", parallel_canary)
    assert release_cut.execute(cut2) == 0


def test_execute_pre_cut_runs_github_proof_and_canary_in_parallel_and_records_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: release_cut pre-cut serializes GitHub proof and contract canary or fails to write a private pre-cut hint."""
    work = tmp_path / "work"
    (work / "product").mkdir(parents=True)
    (work / "dist").mkdir(parents=True)
    wheel = work / "dist/lu_machinery-0.1.153-py3-none-any.whl"
    wheel.write_bytes(b"deterministic-wheel")
    wheel_sha = hashlib.sha256(b"deterministic-wheel").hexdigest()
    state_root = tmp_path / "state"

    cut = release_cut.Cut(
        work=work, dry_run=False, machinery_remote="https://github.com/agentic-machinery/machinery.git",
        product_remote="https://github.com/learn-ukrainian/learn-ukrainian.github.io.git",
        machinery_repo=REPO, product_repo="learn-ukrainian/learn-ukrainian.github.io",
        host_python=Path("/usr/bin/python3"), primary=tmp_path, alert=False, x_agent="",
        head=COMMIT_SHA, baseline="0.1.151", pre_cut_state_root=state_root,
    )
    monkeypatch.setattr(cut, "preflight", lambda: (release_cut.Decision("cut", "ok", "0.1.153"), ["feat: a (#1)"], "0.1.153"))
    monkeypatch.setattr(cut, "build", lambda *_: {"wheel": wheel})
    monkeypatch.setattr(cut, "git", lambda *_a, **_k: PRODUCT_SHA)
    monkeypatch.setattr(cut, "release_targets", lambda *_: ({"lu_machinery/release_cut.py"}, {"lu_machinery/release_cut.py": b""}))
    monkeypatch.setattr(release_cut, "_runnable_product_tests", lambda *_a: (["tests/test_a.py"], 1, 0))
    monkeypatch.setattr(cut, "_pre_cut_canary_ready", lambda: False)

    barrier = threading.Barrier(2, timeout=5.0)

    def fake_gh_proof(**kwargs):
        if kwargs.get("on_run_started"):
            kwargs["on_run_started"](9801, NONCE)
        barrier.wait()
        return release_proofs.GitHubProofResult(
            run_id=9801, run_url="https://github.com/agentic-machinery/machinery/actions/runs/9801",
            shards=4, selected_files=("tests/test_a.py",), passed_cases=42, skipped_cases=0,
            wall_seconds=12.0, runner_minutes=4, wheel_sha256=wheel_sha, commit_sha=COMMIT_SHA,
            product_commit=PRODUCT_SHA, baseline_tag=BASELINE, proof_nonce=NONCE, snapshot_sha256="e" * 64,
        )

    def fake_canary():
        barrier.wait()
        return subprocess.CompletedProcess([], 0, "agy: PASS\nclaude: PASS\ncodex: PASS\n", "")

    monkeypatch.setattr(release_proofs, "run_github_product_tests", fake_gh_proof)
    monkeypatch.setattr(cut, "contract_canary", fake_canary)
    assert release_cut.execute_pre_cut(cut) == 0

    hint = release_proofs.read_pre_cut_record(COMMIT_SHA, state_root=state_root)
    assert hint is not None
    assert hint["github_run_id"] == 9801
    assert hint["github_status"] == "verified"
    assert hint["wheel_sha256"] == wheel_sha
    assert hint["product_commit"] == PRODUCT_SHA
    assert hint["canary_verified"] is True


def test_verify_pre_cut_canary_rejects_tampered_and_stale_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: Cut.verify_pre_cut_canary accepts a tampered, failing-check, or stale pre-cut canary receipt."""
    from lu_machinery.dispatcher import store as task_store
    from lu_machinery.review import contract_canary

    work = tmp_path / "work"
    work.mkdir()
    state = tmp_path / "state"
    fake_py = tmp_path / "accept-python"
    fake_py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_py.chmod(0o755)

    receipt_dir = contract_canary.receipt_root(state) / COMMIT_SHA
    receipt_dir.mkdir(parents=True)
    for route in ("agy", "claude", "codex"):
        (receipt_dir / f"{route}.json").write_text(
            json.dumps({"head": COMMIT_SHA, "route": route, "task_id": f"canary-{route}"}),
            encoding="utf-8",
        )

    now = dt.datetime(2026, 12, 25, 21, 0, 0, tzinfo=dt.UTC)
    task_times = {"canary-agy": "2026-12-25T20:50:00Z", "canary-claude": "2026-12-25T20:50:00Z", "canary-codex": "2026-12-25T20:50:00Z"}
    monkeypatch.setattr(contract_canary, "required_routes", lambda: ("agy", "claude", "codex"))
    monkeypatch.setattr(task_store, "read", lambda tid: {"task_id": tid, "finished_at": task_times[tid]})

    cut = release_cut.Cut(
        work=work, dry_run=False, machinery_remote="", product_remote="",
        machinery_repo=REPO, product_repo="learn-ukrainian/learn-ukrainian.github.io",
        host_python=fake_py, primary=tmp_path, alert=False, x_agent="agy/test",
        head=COMMIT_SHA, pre_cut_state_root=state, proof_max_age_s=3600.0,
    )

    # 1. Valid candidate check + fresh tasks -> accepted with exact route task IDs.
    monkeypatch.setattr(cut, "run", lambda *_a, **_k: subprocess.CompletedProcess([], 0, "ok\n", ""))
    lines = cut.verify_pre_cut_canary(fake_py, now=now)
    assert lines == ["agy: PASS (pre-cut canary-agy)", "claude: PASS (pre-cut canary-claude)", "codex: PASS (pre-cut canary-codex)"]

    # 2. Planted fault: candidate contract_canary check refuses (tampered receipt / missing route) -> None.
    monkeypatch.setattr(cut, "run", lambda *_a, **_k: subprocess.CompletedProcess([], 1, "needs-contract-canary: unverifiable\n", ""))
    assert cut.verify_pre_cut_canary(fake_py, now=now) is None

    # 3. Planted fault: one route's backing task is stale (> proof_max_age_s) -> None.
    monkeypatch.setattr(cut, "run", lambda *_a, **_k: subprocess.CompletedProcess([], 0, "ok\n", ""))
    task_times["canary-codex"] = "2026-12-25T10:00:00Z"
    assert cut.verify_pre_cut_canary(fake_py, now=now) is None


def test_red_pre_cut_hint_does_not_revert_fixed_product_main_and_hold_overlap_defers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class (F1 & F3): red pre-cut hint reverts fixed product main back to broken commit, or live/pre-cut canary hold overlap fails hard."""
    import fcntl

    remote = tmp_path / "product-remote"
    remote.mkdir()
    subprocess.run(["git", "init", "--quiet", "-b", "main", str(remote)], check=True)
    subprocess.run(["git", "-C", str(remote), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(remote), "config", "user.email", "test@example.invalid"], check=True)
    (remote / "pyproject.toml").write_text('[project]\nname = "p"\n', encoding="utf-8")
    (remote / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (remote / "tests").mkdir()
    (remote / "tests/test_one.py").write_text("from lu_machinery.common import test_slots\ndef test_ok(): pass\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(remote), "add", "."], check=True)
    subprocess.run(["git", "-C", str(remote), "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-m", "broken-A"], check=True)
    commit_a = subprocess.check_output(["git", "-C", str(remote), "rev-parse", "HEAD"], text=True).strip()
    (remote / "tests/test_one.py").write_text("from lu_machinery.common import test_slots\ndef test_ok(): assert True\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(remote), "add", "."], check=True)
    subprocess.run(["git", "-C", str(remote), "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-m", "fixed-B"], check=True)
    commit_b = subprocess.check_output(["git", "-C", str(remote), "rev-parse", "HEAD"], text=True).strip()

    work = tmp_path / "work"
    work.mkdir()
    product = work / "product"
    subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--branch", "main", remote.as_uri(), str(product)], check=True)
    wheel = work / "lu_machinery-0.1.153-py3-none-any.whl"
    wheel.write_bytes(b"candidate-wheel")
    wheel_sha = hashlib.sha256(b"candidate-wheel").hexdigest()
    state = tmp_path / "state"
    release_proofs.write_pre_cut_record(
        release_proofs.pre_cut_record_path(COMMIT_SHA, state_root=state),
        {
            "schema": release_proofs.PRE_CUT_PROOF_SCHEMA, "commit_sha": COMMIT_SHA,
            "baseline_tag": "v0.1.152", "product_commit": commit_a, "wheel_sha256": wheel_sha,
            "github_run_id": 77, "github_status": "dispatched",
            "updated_at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    )

    # Planted fault (F1): run 77 on GitHub ended red (conclusion=failure); cut MUST keep fixed commit B.
    gh_probed: list[list[str]] = []

    def fake_probe_red(argv: Sequence[str], _t: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        gh_probed.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({
            "id": 77, "event": "workflow_dispatch", "head_branch": "main",
            "path": release_proofs.PROOF_WORKFLOW_PATH, "run_attempt": 1,
            "status": "completed", "conclusion": "failure",
            "display_title": f"Release proof {COMMIT_SHA} ({NONCE})",
            "created_at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }), "")

    monkeypatch.setattr(release_proofs, "_default_run_gh", fake_probe_red)
    assert release_proofs.is_hinted_run_reusable(repository=REPO, run_id=77, commit_sha=COMMIT_SHA) is False
    assert len(gh_probed) == 1 and "/actions/runs/77" in gh_probed[0][2]

    seen_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(release_cut.Cut, "release_targets", lambda *_: ({"lu_machinery/common/test_slots.py"}, {"lu_machinery/common/test_slots.py": b""}))

    def fake_run_gh_proof(**kwargs):
        seen_calls.append(kwargs)
        return release_proofs.GitHubProofResult(
            run_id=88, run_url="https://github.com/agentic-machinery/machinery/actions/runs/88",
            shards=1, selected_files=("tests/test_one.py",), passed_cases=1, skipped_cases=0,
            wall_seconds=10.0, runner_minutes=1, wheel_sha256=wheel_sha, commit_sha=COMMIT_SHA,
            product_commit=kwargs["product_commit"], baseline_tag="v0.1.152", proof_nonce=NONCE,
        )

    monkeypatch.setattr(release_proofs, "run_github_product_tests", fake_run_gh_proof)
    cut = release_cut.Cut(
        work=work, dry_run=True, machinery_remote="https://github.com/agentic-machinery/machinery.git",
        product_remote="https://github.com/learn-ukrainian/learn-ukrainian.github.io.git",
        machinery_repo=REPO, product_repo="learn-ukrainian/learn-ukrainian.github.io",
        host_python=Path("/usr/bin/python3"), primary=tmp_path, alert=False, x_agent="agy/test",
        head=COMMIT_SHA, baseline="0.1.152", pre_cut_state_root=state,
    )
    cut.affected_product_tests(Path("/usr/bin/python3"), product, wheel)
    assert len(gh_probed) == 2
    assert subprocess.check_output(["git", "-C", str(product), "rev-parse", "HEAD"], text=True).strip() == commit_b
    assert seen_calls[0]["product_commit"] == commit_b
    assert seen_calls[0]["preferred_run_id"] is None

    # F3a: execute_pre_cut skips live canary if release-cut.lock becomes held before canary starts.
    lock_file = tmp_path / "release-cut.lock"
    with lock_file.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cut_pre = release_cut.Cut(
            work=work, dry_run=False, machinery_remote="https://github.com/agentic-machinery/machinery.git",
            product_remote="https://github.com/learn-ukrainian/learn-ukrainian.github.io.git",
            machinery_repo=REPO, product_repo="learn-ukrainian/learn-ukrainian.github.io",
            host_python=Path("/usr/bin/python3"), primary=tmp_path, alert=False, x_agent="",
            head=COMMIT_SHA, baseline="0.1.152", pre_cut_state_root=state, cut_lock_path=lock_file,
        )
        monkeypatch.setattr(cut_pre, "preflight", lambda: (release_cut.Decision("cut", "ok", "0.1.153"), ["feat: a (#1)"], "0.1.153"))
        monkeypatch.setattr(cut_pre, "build", lambda *_: {"wheel": wheel})
        monkeypatch.setattr(cut_pre, "_pre_cut_canary_ready", lambda: False)
        monkeypatch.setattr(cut_pre, "contract_canary", lambda: pytest.fail("pre-cut must skip live canary when release-cut.lock is held"))
        assert release_cut.execute_pre_cut(cut_pre, skip_github=True) == 0

    # F3b: execute defers cleanly (CutNotAdmittedError) when contract_canary hits release_hold_active.
    work_f3 = tmp_path / "f3-work"
    for name in ("dist", "wheelhouse", "product"):
        (work_f3 / name).mkdir(parents=True)
    sums, lock = work_f3 / "dist/SHA256SUMS", work_f3 / "wheelhouse/consumer.lock"
    sums.write_text("sums\n", encoding="utf-8")
    lock.write_text("lock\n", encoding="utf-8")
    cut_f3 = release_cut.Cut(
        work=work_f3, dry_run=False, machinery_remote="", product_remote="",
        machinery_repo=REPO, product_repo="learn-ukrainian/learn-ukrainian.github.io",
        host_python=tmp_path / "python", primary=tmp_path, alert=False, x_agent="agy/test", head=COMMIT_SHA,
    )
    monkeypatch.setattr(cut_f3, "preflight", lambda: (release_cut.Decision("cut", "ok", "0.1.153"), ["feat: x (#1)"], "0.1.153"))
    monkeypatch.setattr(cut_f3, "report_release_milestones", lambda **_k: None)
    monkeypatch.setattr(cut_f3, "build", lambda *_: {"sums": sums, "wheel": wheel})
    monkeypatch.setattr(cut_f3, "wheelhouse", lambda *_: lock)
    monkeypatch.setattr(cut_f3, "install", lambda *_: work_f3 / "accept/bin/python")
    monkeypatch.setattr(cut_f3, "verify_pre_cut_canary", lambda *_: None)
    monkeypatch.setattr(cut_f3, "affected_product_tests", lambda *_: "1 file(s)")
    monkeypatch.setattr(cut_f3, "node_provision", lambda *_: {"prefix": str(work_f3 / "accept/node"), "node": "node", "npm": "npm", "node_version": "22", "npm_version": "10"})
    for step in ("node_refusals", "node_isolation", "resources"):
        monkeypatch.setattr(cut_f3, step, lambda *_a, **_k: None)
    monkeypatch.setattr(cut_f3, "contract_canary", lambda: subprocess.CompletedProcess([], 2, "", "needs-contract-canary: release_hold_active\n"))
    with pytest.raises(release_cut.CutNotAdmittedError, match="release hold is active"):
        release_cut.execute(cut_f3)


def test_consumer_acceptance_receipt_enforces_collection_key_tests_agent_deploy_and_snapshot_parity(tmp_path: Path) -> None:
    """Defect class (PR 2 / AC-02): broken collection, unpassed key test, failed agent deploy, or mismatched snapshot passes consumer acceptance."""
    files = ["tests/test_a.py"]
    plan = _make_plan(tmp_path, files, shards=1)
    snap_sha = "1" * 64
    shard_rec = _passing_shard_receipts(tmp_path, plan)
    shard_rec[0]["snapshot_sha256"] = snap_sha

    key_junit = tmp_path / "key.xml"
    _write_junit(key_junit, [("tests/api/test_guard.py", "test_one", "passed"), ("tests/api/test_guard.py", "test_skip", "skipped")])
    good_consumer = release_proofs.build_consumer_receipt(
        plan=plan, observed_wheel_sha256=WHEEL_SHA, snapshot_sha256=snap_sha,
        collection_exit_code=0, collection_summary="40527 tests collected in 41.2s",
        key_tests_junit=key_junit, key_tests_exit_code=0,
        key_tests_files=["tests/api/test_guard.py"], agent_deploy_exit_code=0, elapsed_s=85.0,
    )
    assert good_consumer["ok"] is True
    agg, ok = release_proofs.aggregate_and_verify_receipts(
        plan=plan, shard_receipts=shard_rec, repository=REPO, run_id=9901,
        consumer_receipt=good_consumer, require_consumer=True,
    )
    assert ok is True
    assert agg["consumer_acceptance"]["collection_summary"] == "40527 tests collected in 41.2s"

    # Planted fault 1: missing consumer receipt when required stops verification.
    _agg_miss, ok_miss = release_proofs.aggregate_and_verify_receipts(
        plan=plan, shard_receipts=shard_rec, repository=REPO, run_id=9902,
        consumer_receipt=None, require_consumer=True,
    )
    assert ok_miss is False

    # Planted fault 2: collection failure stops consumer receipt.
    bad_collect = release_proofs.build_consumer_receipt(
        plan=plan, observed_wheel_sha256=WHEEL_SHA, snapshot_sha256=snap_sha,
        collection_exit_code=2, collection_summary="2 errors during collection",
        key_tests_junit=key_junit, key_tests_exit_code=0,
        key_tests_files=["tests/api/test_guard.py"], agent_deploy_exit_code=0,
    )
    assert bad_collect["ok"] is False and bad_collect["collection_ok"] is False

    # Planted fault 3: pinned guard file has zero passing cases.
    bad_unpassed = release_proofs.build_consumer_receipt(
        plan=plan, observed_wheel_sha256=WHEEL_SHA, snapshot_sha256=snap_sha,
        collection_exit_code=0, collection_summary="40527 tests collected",
        key_tests_junit=key_junit, key_tests_exit_code=0,
        key_tests_files=["tests/api/test_guard.py", "tests/api/test_missing_guard.py"], agent_deploy_exit_code=0,
    )
    assert bad_unpassed["ok"] is False and "test_missing_guard.py" in str(bad_unpassed["failure_reason"])

    # Planted fault 4: Verify Agent Deployment failure stops consumer receipt.
    bad_deploy = release_proofs.build_consumer_receipt(
        plan=plan, observed_wheel_sha256=WHEEL_SHA, snapshot_sha256=snap_sha,
        collection_exit_code=0, collection_summary="40527 tests collected",
        key_tests_junit=key_junit, key_tests_exit_code=0,
        key_tests_files=["tests/api/test_guard.py"], agent_deploy_exit_code=1,
    )
    assert bad_deploy["ok"] is False and bad_deploy["agent_deploy_ok"] is False

    # Planted fault 5: snapshot_sha256 mismatch between shards and consumer acceptance fails aggregation.
    mismatched_snap = {**good_consumer, "snapshot_sha256": "2" * 64}
    _agg_snap, ok_snap = release_proofs.aggregate_and_verify_receipts(
        plan=plan, shard_receipts=shard_rec, repository=REPO, run_id=9903,
        consumer_receipt=mismatched_snap, require_consumer=True,
    )
    assert ok_snap is False

    # A missing consumer digest cannot inherit the shard digest.
    without_digest = dict(good_consumer)
    del without_digest["snapshot_sha256"]
    _, accepted = release_proofs.aggregate_and_verify_receipts(
        plan=plan, shard_receipts=shard_rec, repository=REPO, run_id=9904,
        consumer_receipt=without_digest, require_consumer=True,
    )
    assert not accepted


def test_snapshot_fingerprint_cache_reuses_by_fingerprint_and_rejects_tampered_or_mismatched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: snapshot cache accepts tampered/wrong-mode entries, recomputes on cache hit, or ignores GitHub snapshot mismatch."""
    state = tmp_path / "state"
    pyproject_sha = "3" * 64
    fp = release_proofs.snapshot_fingerprint(
        commit_sha=COMMIT_SHA, wheel_sha256=WHEEL_SHA, product_commit=PRODUCT_SHA, pyproject_sha256=pyproject_sha,
    )
    rendered = '{"routes": ["/a"]}\n'
    cache_path, snap_sha = release_proofs.write_snapshot_cache(
        fingerprint=fp, output="checks/route_snapshot.json", rendered=rendered, state_root=state,
    )
    assert stat.S_IMODE(cache_path.stat().st_mode) == 0o600
    assert release_proofs.read_snapshot_cache(fingerprint=fp, expected_output="checks/route_snapshot.json", state_root=state) == (rendered, snap_sha)

    # Planted fault: tampered bytes fail digest check on read.
    tampered = json.loads(cache_path.read_text(encoding="utf-8"))
    tampered["rendered"] = '{"routes": ["/evil"]}\n'
    cache_path.write_text(json.dumps(tampered), encoding="utf-8")
    assert release_proofs.read_snapshot_cache(fingerprint=fp, expected_output="checks/route_snapshot.json", state_root=state) is None

    # Restore valid cache, then prove wrong permissions (0644) fail closed.
    release_proofs.write_snapshot_cache(fingerprint=fp, output="checks/route_snapshot.json", rendered=rendered, state_root=state)
    cache_path.chmod(0o644)
    assert release_proofs.read_snapshot_cache(fingerprint=fp, expected_output="checks/route_snapshot.json", state_root=state) is None
    cache_path.chmod(0o600)

    # Wire real Cut.prepare_local_adoption with matching fingerprint cache hit (skips refresh_adopt_snapshot).
    work = tmp_path / "work"
    product = work / "product"
    (product / "checks").mkdir(parents=True)
    (product / "checks/route_snapshot.json").write_text('{"old": true}\n', encoding="utf-8")
    (product / "pyproject.toml").write_text(
        '[project]\nname = "p"\ndependencies = ["lu-machinery"]\n'
        '[tool.uv.sources]\nlu-machinery = { url = "https://github.com/agentic-machinery/machinery/releases/download/v0.1.151/lu_machinery-0.1.151-py3-none-any.whl" }\n'
        '[tool.lu-machinery.adoption-snapshot]\nmodule = "checks.route_snapshot"\noutput = "checks/route_snapshot.json"\n',
        encoding="utf-8",
    )
    wheel = work / "w.whl"
    wheel.write_bytes(b"wheel-bytes")
    real_wheel_sha = hashlib.sha256(b"wheel-bytes").hexdigest()
    real_py_sha = hashlib.sha256((product / "pyproject.toml").read_bytes()).hexdigest()
    real_fp = release_proofs.snapshot_fingerprint(
        commit_sha=COMMIT_SHA, wheel_sha256=real_wheel_sha, product_commit=PRODUCT_SHA, pyproject_sha256=real_py_sha,
    )
    _, cached_sha = release_proofs.write_snapshot_cache(
        fingerprint=real_fp, output="checks/route_snapshot.json", rendered=rendered, state_root=state,
    )
    cut = release_cut.Cut(
        work=work, dry_run=True, machinery_remote="", product_remote="",
        machinery_repo=REPO, product_repo="learn-ukrainian/learn-ukrainian.github.io",
        host_python=Path("/usr/bin/python3"), primary=tmp_path, alert=False, x_agent="agy/test",
        head=COMMIT_SHA, version="0.1.153", pre_cut_state_root=state,
    )
    cut._wheel_path = wheel
    monkeypatch.setattr(cut, "git", lambda *_a, **_k: PRODUCT_SHA)
    monkeypatch.setattr(cut, "refresh_adopt_snapshot", lambda *_: pytest.fail("cache hit must not recompute snapshot"))
    out = cut.prepare_local_adoption(product)
    assert out == ("checks/route_snapshot.json", rendered)
    assert (product / "checks/route_snapshot.json").read_text(encoding="utf-8") == rendered

    # Planted fault: fresh local snapshot differs from GitHub proof's snapshot_sha256 -> stops cut.
    cut.reuse_pre_cut = False
    cut._github_proof = release_proofs.GitHubProofResult(
        run_id=9905, run_url="", shards=1, selected_files=("tests/test_a.py",), passed_cases=1, skipped_cases=0,
        wall_seconds=1.0, runner_minutes=1, wheel_sha256=real_wheel_sha, commit_sha=COMMIT_SHA,
        product_commit=PRODUCT_SHA, baseline_tag=BASELINE, proof_nonce=NONCE, snapshot_sha256="9" * 64,
    )
    monkeypatch.setattr(cut, "refresh_adopt_snapshot", lambda _p: "checks/route_snapshot.json")
    assert cached_sha != "9" * 64
    with pytest.raises(release_cut.CutError, match="ADOPTION_SNAPSHOT_MISMATCH"):
        cut.prepare_local_adoption(product)


def test_parallel_local_acceptance_checks_run_concurrently_and_stop_on_any_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: node_refusals, node_isolation, and resources run serially instead of side by side, or swallow a failure."""
    work = tmp_path / "work"
    work.mkdir()
    cut = release_cut.Cut(
        work=work, dry_run=True, machinery_remote="", product_remote="",
        machinery_repo=REPO, product_repo="learn-ukrainian/learn-ukrainian.github.io",
        host_python=Path("/usr/bin/python3"), primary=tmp_path, alert=False, x_agent="agy/test",
    )
    barrier = threading.Barrier(3, timeout=5.0)
    monkeypatch.setattr(cut, "node_refusals", lambda *_a: barrier.wait())
    monkeypatch.setattr(cut, "node_isolation", lambda *_a: barrier.wait())
    monkeypatch.setattr(cut, "resources", lambda *_a: barrier.wait())
    cut._run_local_acceptance_parallel(work / "accept/bin/python", {"prefix": str(work / "accept/node")})

    # Planted fault: failure in node_isolation stops the cut and sets cut.step cleanly.
    monkeypatch.setattr(cut, "node_refusals", lambda *_a: None)
    monkeypatch.setattr(cut, "node_isolation", lambda *_a: (_ for _ in ()).throw(release_cut.CutError("planted marker ran")))
    monkeypatch.setattr(cut, "resources", lambda *_a: None)
    with pytest.raises(release_cut.CutError, match="planted marker ran"):
        cut._run_local_acceptance_parallel(work / "accept/bin/python", {"prefix": str(work / "accept/node")})
    assert cut.step == "Node isolation checks"


def test_download_only_wheel_and_npm_caches_use_offline_first_with_hash_enforcement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: wheel or npm archive cache skips --require-hashes or offline-first reuse."""
    work = tmp_path / "work"
    work.mkdir()
    state = tmp_path / "state"
    cut = release_cut.Cut(
        work=work, dry_run=True, machinery_remote="", product_remote="",
        machinery_repo=REPO, product_repo="learn-ukrainian/learn-ukrainian.github.io",
        host_python=Path("/usr/bin/python3"), primary=tmp_path, alert=False, x_agent="agy/test",
        pre_cut_state_root=state,
    )
    seen: list[list[str]] = []

    def fake_run(argv, **kwargs):
        cmd = [str(x) for x in argv]
        seen.append(cmd)
        if "install" in cmd and "--no-index" in cmd and len(seen) == 1:
            return subprocess.CompletedProcess(cmd, 1, "", "cache miss")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cut, "run", fake_run)
    reqs = work / "build-requirements.txt"
    reqs.write_text("build==1.6.1\n", encoding="utf-8")
    cut._pip_install_cached(work / "build-venv/bin/python", reqs)
    # 1) offline install attempted with --no-index --find-links --require-hashes
    # 2) on miss, pip download populates cache with --require-hashes --only-binary=:all:
    # 3) offline install succeeds from cache with --require-hashes
    assert len(seen) == 3
    assert "--no-index" in seen[0] and "--require-hashes" in seen[0]
    assert "download" in seen[1] and "--require-hashes" in seen[1] and "--dest" in seen[1]
    assert "--no-index" in seen[2] and "--require-hashes" in seen[2]

    # Verify npm offline-first + seal when persistent _cacache exists.
    npm_cache = cut._release_cache_dir("npm-cache")
    assert npm_cache is not None
    (npm_cache / "_cacache").mkdir(parents=True)
    npm_cmds: list[list[str]] = []

    def fake_npm_run(argv, **kwargs):
        cmd = [str(x) for x in argv]
        npm_cmds.append(cmd)
        if any("prepare_node_dependencies" in x for x in cmd):
            return subprocess.CompletedProcess(cmd, 0, str(work / "node-prefix") + "\n", "")
        if any("validate_node_dependencies" in x for x in cmd):
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"prefix": str(work / "node-prefix"), "node": "/usr/bin/node", "npm": "/usr/bin/npm"}), "")
        if any("node_toolchain" in x for x in cmd):
            return subprocess.CompletedProcess(cmd, 0, "/usr/bin/node\n/usr/bin/npm\n", "")
        if cmd[-1] == "--version":
            return subprocess.CompletedProcess(cmd, 0, "v22.0.0\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cut, "run", fake_npm_run)
    info = cut.node_provision(work / "accept/bin/python")
    ci_cmds = [c for c in npm_cmds if len(c) > 2 and c[2] == "ci"]
    assert len(ci_cmds) == 1 and "--offline" in ci_cmds[0] and f"--cache={npm_cache}" in ci_cmds[0]
    assert any("seal_node_dependencies" in " ".join(c) for c in npm_cmds)
    assert info["npm_cache"] == str(npm_cache)


def test_execute_reuses_verified_github_consumer_acceptance_and_refuses_snapshot_mismatch(
    setup_cut, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Defect class: execute re-runs local consumer_collection despite verified GitHub consumer acceptance, or reuses it on snapshot mismatch."""
    cut, work = setup_cut("consumer")
    wheel = work / "dist/w.whl"
    wheel.write_bytes(b"exact-wheel")
    wheel_sha = hashlib.sha256(b"exact-wheel").hexdigest()
    snap_body = '{"ok": true}\n'
    snap_sha = hashlib.sha256(snap_body.encode("utf-8")).hexdigest()

    monkeypatch.setattr(cut, "git", lambda *_a, **_k: PRODUCT_SHA)
    ca = release_proofs.ConsumerAcceptanceProof(
        commit_sha=COMMIT_SHA, product_commit=PRODUCT_SHA, wheel_sha256=wheel_sha,
        snapshot_sha256=snap_sha, collection_summary="40527 tests collected in 42s",
        key_tests_passed=373, key_tests_skipped=0,
    )
    cut._github_proof = release_proofs.GitHubProofResult(
        run_id=9910, run_url="", shards=4, selected_files=("tests/test_a.py",), passed_cases=10, skipped_cases=0,
        wall_seconds=2.0, runner_minutes=4, wheel_sha256=wheel_sha, commit_sha=COMMIT_SHA,
        product_commit=PRODUCT_SHA, baseline_tag=BASELINE, proof_nonce=NONCE,
        snapshot_sha256=snap_sha, consumer_acceptance=ca,
    )

    monkeypatch.setattr(cut, "verify_pre_cut_canary", lambda *_: ["agy: PASS"])
    monkeypatch.setattr(cut, "affected_product_tests", lambda *_: "10 passed")
    monkeypatch.setattr(cut, "prepare_local_adoption", lambda *_: ("checks/route_snapshot.json", snap_body))
    monkeypatch.setattr(cut, "consumer_collection", lambda *a, **kw: pytest.fail("repeated local acceptance"))
    promoted: list[str] = []
    monkeypatch.setattr(cut, "promote", promoted.append)
    assert release_cut.execute(cut) == 0
    assert cut.key_tests == ca.key_tests_summary()
    assert promoted

    # Planted fault: 1-byte difference in local snapshot refuses reuse (forces local consumer_collection).
    assert cut._verified_github_consumer_acceptance(work / "product", wheel, ("checks/route_snapshot.json", snap_body + " ")) is None

    # Planted fault: different wheel bytes refuses reuse.
    other_wheel = work / "other.whl"
    other_wheel.write_bytes(b"different-wheel")
    assert cut._verified_github_consumer_acceptance(work / "product", other_wheel, ("checks/route_snapshot.json", snap_body)) is None
