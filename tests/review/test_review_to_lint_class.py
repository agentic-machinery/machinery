"""Tests for the review-to-lint finding_class feedback loop (#3135 AC-03)."""

from __future__ import annotations

import copy
import hashlib
import json
import pickle
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery.api import model_stats_rows as msr
from lu_machinery.common import task_store_paths
from lu_machinery.orchestration import fleet_repos
from lu_machinery.review import first_pass_report as report_mod
from lu_machinery.review import record_cf_verdict as recorder

_HEAD_A = "a" * 40
_HEAD_B = "b" * 40
_NOW = datetime.now(UTC).replace(microsecond=0)
_START_A = (_NOW - timedelta(days=10)).isoformat()
_START_B = (_NOW - timedelta(days=9)).isoformat()
_MODEL = "gpt-6.2-sol"
_REPO = "agentic-machinery/machinery"


def _ts(days_ago: float) -> str:
    return (_NOW - timedelta(days=days_ago)).isoformat()


def _write_fleet_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    registry = tmp_path / "fleet_repos.yaml"
    registry.write_text(
        f"""
repositories:
  machinery:
    github: {_REPO}
    aliases:
      - learn-ukrainian/machinery
    repository_id: 1001
    visibility: public
    authorized_visibility: public
"""
    )
    monkeypatch.setattr(fleet_repos, "FLEET_REPOS_CONFIG", registry, raising=False)
    monkeypatch.setenv("LU_FLEET_REPOS", str(registry))
    fleet_repos.clear_repository_cache()
    msr.refresh_readings()


def _blocking_reply(priorities: list[str]) -> str:
    findings = [
        {
            "id": f"F{i}",
            "title": f"defect {i}",
            "body": "reproduces under empty input",
            "priority": priority,
            "confidence": 0.9,
            "category": "correctness",
            "location": {
                "path": "lu_machinery/example.py",
                "start_line": i,
                "end_line": i,
                "claim_type": "present",
            },
            "verbatim": "value = items[0]",
            "why_wrong": "reproduces under empty input",
            "smallest_fix": "guard before indexing",
            "sources": ["none"],
            "origin": {"kind": "new"},
            "trigger": {
                "actor": "An author",
                "entry_point": "run()",
                "producer": "A caller",
                "consequence": "IndexError on empty input",
            },
        }
        for i, priority in enumerate(priorities, 1)
    ]
    return json.dumps(
        {
            "schema_version": "code-review-findings.v1",
            "overall": {
                "correctness": "incorrect",
                "explanation": "found blocking defects",
                "confidence": 0.9,
                "review_complete": True,
            },
            "findings": findings,
        }
    )


def _write_review_task(
    tasks_root: Path,
    task_id: str,
    *,
    head: str = _HEAD_A,
    started_at: str = _START_A,
    priorities: list[str] | None = None,
    repository: str = _REPO,
) -> None:
    tasks_root.mkdir(parents=True, exist_ok=True)
    reply = _blocking_reply(priorities or ["P1"])
    result_bytes = reply.encode("utf-8")
    (tasks_root / f"{task_id}.result").write_bytes(result_bytes)
    record = {
        "schema_version": 2,
        "task_id": task_id,
        "status": "done",
        "mode": "read-only",
        "role": "review",
        "agent": "codex",
        "model": _MODEL,
        "resolved_model": _MODEL,
        "resolved_model_known": True,
        "repository": repository,
        "review_branch": "feature/test",
        "worktree_base_sha": head,
        "pinned_head": head,
        "started_at": started_at,
        "finished_at": started_at,
        "result_sha256": hashlib.sha256(result_bytes).hexdigest(),
    }
    (tasks_root / f"{task_id}.json").write_text(json.dumps(record))


@pytest.mark.parametrize(
    "bad_slug",
    [
        "Bad Slug",
        "../escape",
        "",
        "A",
        "a",
        "a" * 65,
        "naive\u202edatetime",
        "naive-datetime\n",
        "upper-Case",
        "-leading-dash",
        "has.dot",
    ],
)
def test_invalid_finding_class_rejected_without_writing_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_slug: str
) -> None:
    """Defect class: malformed, path-like, oversized, or bidi finding_class slugs accepted into the outcome ledger."""
    _write_fleet_registry(tmp_path, monkeypatch)
    batch_state = tmp_path / "batch_state"
    tasks_root = batch_state / "tasks"
    tasks_root.mkdir(parents=True)
    ledger = batch_state / msr.ROWS_DIR / msr.OUTCOMES_FILE
    monkeypatch.setattr(task_store_paths, "tasks_dir", lambda *_args, **_kwargs: tasks_root)

    with pytest.raises(ValueError, match="wrong shape"):
        msr.finding_outcome(
            kind="label",
            task_id="rev-1",
            repository=_REPO,
            pr=1,
            finding_id="F1",
            head=_HEAD_A,
            started_at=_START_A,
            reviewer_model=_MODEL,
            label="fixed",
            recorded_at=_ts(1),
            finding_class=bad_slug,
        )

    with pytest.raises(ValueError, match="wrong shape"):
        msr.record_finding_outcomes(
            batch_state,
            [
                {
                    "schema": msr.OUTCOME_SCHEMA,
                    "kind": "label",
                    "task_id": "rev-1",
                    "repository": _REPO,
                    "pr": 1,
                    "finding_id": "F1",
                    "head": _HEAD_A,
                    "started_at": _START_A,
                    "reviewer_model": _MODEL,
                    "label": "fixed",
                    "evidence_sha256": None,
                    "recorded_by": "author-1",
                    "recorded_at": _ts(1),
                    "finding_class": bad_slug,
                }
            ],
        )

    with pytest.raises(recorder.RecordError, match="invalid finding class"):
        recorder.record_finding_outcome(
            "rev-1",
            pr_number=1,
            finding_id="F1",
            label="fixed",
            evidence=None,
            finding_class=bad_slug,
            task_root=tasks_root,
        )

    with pytest.raises(SystemExit) as excinfo:
        recorder.finding_outcome_main(
            [
                "--task-id",
                "rev-1",
                "--pr",
                "1",
                "--finding",
                "F1",
                "--label",
                "fixed",
                "--finding-class",
                bad_slug,
            ]
        )
    assert excinfo.value.code == 2
    assert not ledger.exists()


def test_finding_class_round_trips_alongside_legacy_rows_and_preserves_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: finding_class breaks byte-identical omission when unset, drops on readback, rejects legacy rows,
    or alters existing read_finding_outcomes 3-tuple equality/unpacking."""
    _write_fleet_registry(tmp_path, monkeypatch)
    batch_state = tmp_path / "batch_state"
    tasks_root = batch_state / "tasks"
    monkeypatch.setattr(task_store_paths, "tasks_dir", lambda *_args, **_kwargs: tasks_root)
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "author-task")

    _write_review_task(tasks_root, "rev-class", head=_HEAD_A, started_at=_START_A, priorities=["P1", "P1"])
    msr.record_publications(
        batch_state,
        [
            msr.publication(
                task_id="rev-class",
                repository=_REPO,
                pr=42,
                head=_HEAD_A,
                verdict="CHANGES_REQUESTED",
                published_at=_START_A,
            )
        ],
    )

    # CLI round-trip with --finding-class persists the field.
    rc = recorder.finding_outcome_main(
        [
            "--task-id",
            "rev-class",
            "--pr",
            "42",
            "--finding",
            "F1",
            "--label",
            "fixed",
            "--finding-class",
            "naive-datetime",
        ]
    )
    assert rc == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "recorded"
    assert receipt["finding_class"] == "naive-datetime"

    # Without --finding-class, the key is omitted completely from the serialized JSON row.
    rc_plain = recorder.finding_outcome_main(
        [
            "--task-id",
            "rev-class",
            "--pr",
            "42",
            "--finding",
            "F2",
            "--label",
            "fixed",
        ]
    )
    assert rc_plain == 0
    receipt_plain = json.loads(capsys.readouterr().out)
    assert "finding_class" not in receipt_plain

    # Write a legacy row without finding_class, head, started_at, or reviewer_model.
    ledger = batch_state / msr.ROWS_DIR / msr.OUTCOMES_FILE
    raw_lines = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert raw_lines[0]["finding_class"] == "naive-datetime"
    assert "finding_class" not in raw_lines[1]

    legacy_row = {
        "schema": msr.OUTCOME_SCHEMA,
        "kind": "label",
        "task_id": "rev-legacy",
        "repository": _REPO,
        "pr": 10,
        "finding_id": "F1",
        "label": "fixed",
        "evidence_sha256": None,
        "recorded_by": None,
        "recorded_at": _ts(5),
    }
    with ledger.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(legacy_row) + "\n")

    # Reject finding_class on non-label kinds.
    with pytest.raises(ValueError, match="wrong shape"):
        msr.finding_outcome(
            kind="contest",
            task_id="rev-class",
            repository=_REPO,
            pr=42,
            finding_id="F1",
            head=_HEAD_A,
            started_at=_START_A,
            contested_by="rev-other",
            recorded_at=_ts(1),
            finding_class="naive-datetime",
        )

    # Reject --finding-class on verdict-level labels (no --finding).
    with pytest.raises(recorder.RecordError, match="--finding-class requires --finding"):
        recorder.record_finding_outcome(
            "rev-class",
            pr_number=42,
            finding_id=None,
            label="fixed",
            evidence="no blocking findings",
            finding_class="naive-datetime",
            task_root=tasks_root,
        )

    labels, _contests, counts = msr.read_finding_outcomes(batch_state)
    assert counts.get("malformed_lines", 0) == 0
    assert counts["unattributed_labels"] == 1
    repo_id = msr.repository_identity(_REPO)
    key_f1 = ("rev-class", repo_id, 42, "F1", _HEAD_A, msr.timestamp(_START_A))
    key_f2 = ("rev-class", repo_id, 42, "F2", _HEAD_A, msr.timestamp(_START_A))
    # Backward-compatible 3-tuple unpacking and equality still hold.
    model_f1, label_f1, recorded_f1 = labels[key_f1]
    assert (model_f1, label_f1) == (_MODEL, "fixed")
    assert labels[key_f1] == (_MODEL, "fixed", recorded_f1)
    assert labels[key_f1].finding_class == "naive-datetime"
    assert labels[key_f2].finding_class is None

    # F3: FindingOutcomeLabel supports copy, deepcopy, and pickle round-trips with finding_class preserved.
    for clone in (
        copy.copy(labels[key_f1]),
        copy.deepcopy(labels[key_f1]),
        pickle.loads(pickle.dumps(labels[key_f1])),  # noqa: S301 — in-memory round-trip of same-process FindingOutcomeLabel
    ):
        assert clone == (_MODEL, "fixed", recorded_f1)
        assert clone.finding_class == "naive-datetime"

    # F1: Repeating the same label with a matching slug is idempotent and echoes the stored slug.
    assert (
        recorder.finding_outcome_main(
            [
                "--task-id",
                "rev-class",
                "--pr",
                "42",
                "--finding",
                "F1",
                "--label",
                "fixed",
                "--finding-class",
                "naive-datetime",
            ]
        )
        == 0
    )
    retry_same = json.loads(capsys.readouterr().out)
    assert retry_same["status"] == "already recorded"
    assert retry_same["finding_class"] == "naive-datetime"

    # F1: Repeating the same label with a different slug refuses (exit 1) instead of echoing an unstored slug.
    assert (
        recorder.finding_outcome_main(
            [
                "--task-id",
                "rev-class",
                "--pr",
                "42",
                "--finding",
                "F1",
                "--label",
                "fixed",
                "--finding-class",
                "blind-except",
            ]
        )
        == 1
    )
    assert "with finding_class naive-datetime" in capsys.readouterr().out

    # F1: Adding a slug to an already-recorded untagged label refuses (exit 1) instead of echoing an unstored slug.
    assert (
        recorder.finding_outcome_main(
            [
                "--task-id",
                "rev-class",
                "--pr",
                "42",
                "--finding",
                "F2",
                "--label",
                "fixed",
                "--finding-class",
                "naive-datetime",
            ]
        )
        == 1
    )
    assert "without a finding_class" in capsys.readouterr().out

    # Repeating a tagged finding without --finding-class remains an idempotent no-op without echoing a class.
    assert (
        recorder.finding_outcome_main(
            [
                "--task-id",
                "rev-class",
                "--pr",
                "42",
                "--finding",
                "F1",
                "--label",
                "fixed",
            ]
        )
        == 0
    )
    retry_omit = json.loads(capsys.readouterr().out)
    assert retry_omit["status"] == "already recorded"
    assert "finding_class" not in retry_omit

    # Placed peer relay refuses --finding-class instead of silently dropping it.
    from lu_machinery.fleet_comms import peer_relay

    monkeypatch.setattr(peer_relay, "placed_coordinator", lambda: True)
    assert (
        recorder.finding_outcome_main(
            [
                "--task-id",
                "rev-class",
                "--pr",
                "42",
                "--finding",
                "F1",
                "--label",
                "fixed",
                "--finding-class",
                "naive-datetime",
            ]
        )
        == 1
    )
    assert "not yet supported through placed peer relay" in capsys.readouterr().out


def test_recurring_classes_enforces_two_pr_confirmed_window_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: recurring-classes falsely triggers on same-PR duplicates, repo-alias double counting,
    refuted/dismissed labels, or rows outside the --days window."""
    _write_fleet_registry(tmp_path, monkeypatch)
    batch_state = tmp_path / "batch_state"
    entries = [
        # Confirmed naive-datetime across 2 distinct PRs (3 findings total) -> MUST trigger.
        msr.finding_outcome(
            kind="label", task_id="rev-1", repository=_REPO, pr=101, finding_id="F1",
            head=_HEAD_A, started_at=_START_A, reviewer_model=_MODEL, label="fixed",
            recorded_at=_ts(2), finding_class="naive-datetime",
        ),
        msr.finding_outcome(
            kind="label", task_id="rev-1", repository=_REPO, pr=101, finding_id="F2",
            head=_HEAD_A, started_at=_START_A, reviewer_model=_MODEL, label="fixed",
            recorded_at=_ts(2), finding_class="naive-datetime",
        ),
        msr.finding_outcome(
            kind="label", task_id="rev-2", repository=_REPO, pr=102, finding_id="F1",
            head=_HEAD_B, started_at=_START_B, reviewer_model=_MODEL, label="fixed",
            recorded_at=_ts(1), finding_class="naive-datetime",
        ),
        # Confirmed blind-except twice on the SAME PR (including via repo alias) -> distinct_prs=1, excluded.
        msr.finding_outcome(
            kind="label", task_id="rev-3", repository=_REPO, pr=201, finding_id="F1",
            head=_HEAD_A, started_at=_START_A, reviewer_model=_MODEL, label="fixed",
            recorded_at=_ts(3), finding_class="blind-except",
        ),
        msr.finding_outcome(
            kind="label", task_id="rev-3", repository="learn-ukrainian/machinery", pr=201, finding_id="F2",
            head=_HEAD_A, started_at=_START_A, reviewer_model=_MODEL, label="fixed",
            recorded_at=_ts(3), finding_class="blind-except",
        ),
        # Refuted/dismissed false-alarm-class across 3 PRs -> MUST be excluded.
        msr.finding_outcome(
            kind="label", task_id="rev-4", repository=_REPO, pr=301, finding_id="F1",
            head=_HEAD_A, started_at=_START_A, reviewer_model=_MODEL, label="wrong",
            evidence="guard already present", recorded_at=_ts(2), finding_class="false-alarm-class",
        ),
        msr.finding_outcome(
            kind="label", task_id="rev-5", repository=_REPO, pr=302, finding_id="F1",
            head=_HEAD_A, started_at=_START_A, reviewer_model=_MODEL, label="invented",
            evidence="line does not exist", recorded_at=_ts(2), finding_class="false-alarm-class",
        ),
        msr.finding_outcome(
            kind="label", task_id="rev-6", repository=_REPO, pr=303, finding_id="F1",
            head=_HEAD_A, started_at=_START_A, reviewer_model=_MODEL, label="no_live_trigger",
            evidence="unreachable branch", recorded_at=_ts(2), finding_class="false-alarm-class",
        ),
        # Confirmed old-class outside 30-day window -> MUST be excluded.
        msr.finding_outcome(
            kind="label", task_id="rev-7", repository=_REPO, pr=401, finding_id="F1",
            head=_HEAD_A, started_at=_START_A, reviewer_model=_MODEL, label="fixed",
            recorded_at=_ts(35), finding_class="old-class",
        ),
        msr.finding_outcome(
            kind="label", task_id="rev-8", repository=_REPO, pr=402, finding_id="F1",
            head=_HEAD_A, started_at=_START_A, reviewer_model=_MODEL, label="fixed",
            recorded_at=_ts(40), finding_class="old-class",
        ),
    ]
    msr.record_finding_outcomes(batch_state, entries)

    report = report_mod.build_first_pass_report(batch_state, days=30, now=_NOW)
    assert report["recurring_finding_classes"] == [
        {
            "finding_class": "naive-datetime",
            "distinct_prs": 2,
            "finding_count": 3,
            "prs": [f"{_REPO}#101", f"{_REPO}#102"],
        }
    ]

    # --min-prs 1 surfaces blind-except as well.
    report_min1 = report_mod.build_first_pass_report(batch_state, days=30, min_prs=1, now=_NOW)
    assert [item["finding_class"] for item in report_min1["recurring_finding_classes"]] == [
        "naive-datetime",
        "blind-except",
    ]

    # Invalid --min-prs rejected (including bool).
    for bad_min in (0, -1, True):
        with pytest.raises(ValueError, match="--min-prs"):
            report_mod.build_first_pass_report(batch_state, days=30, min_prs=bad_min, now=_NOW)

    # CLI text output renders recurring-classes table when requested.
    rc = report_mod.main(
        ["--batch-state-dir", str(batch_state), "--days", "30", "--recurring-classes", "--min-prs", "2"]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Recurring confirmed finding classes (>= 2 distinct PRs):" in out
    assert "naive-datetime" in out
    assert f"{_REPO}#101, {_REPO}#102" in out
    assert "blind-except" not in out
    assert "false-alarm-class" not in out
    assert "old-class" not in out

    # Ensure --json exposes the recurring_finding_classes list.
    rc_json = report_mod.main(["--batch-state-dir", str(batch_state), "--days", "30", "--json"])
    assert rc_json == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["recurring_finding_classes"][0]["finding_class"] == "naive-datetime"
