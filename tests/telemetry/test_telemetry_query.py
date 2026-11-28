"""Caller scoping of ``telemetry.query`` (TRACETEL-1128 plan Slice 4).

Binding invariants: a public caller sees confirmed-public events only, its answers are identical with and without
private data, and any identifier it may not see answers exactly like an unknown one.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery.telemetry import emit as emit_mod
from lu_machinery.telemetry import query
from tests.telemetry import heldout_fixtures as fixtures

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
REPOS = fixtures.REPOS


@pytest.fixture
def batch_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    fixtures.build(tmp_path, NOW)
    return tmp_path / "batch_state"


def _public(batch_state: Path) -> query._Read:
    return query.open_read(batch_state, query.PUBLIC_CALLER, repos=REPOS)


def _public_answers(batch_state: Path) -> str:
    """Every public answer the fixtures allow, as one canonical document."""
    deployed_at = (NOW - timedelta(hours=2)).isoformat()
    answers = {
        "trace": query.trace(_public(batch_state), "heldout-fix-1"),
        "errors": query.errors(_public(batch_state), hours=24),
        "triggers": query.triggers(_public(batch_state), "pub", 102),
        "tests": query.tests(_public(batch_state), "pub", 5102, junit=query.junit_root(batch_state)),
        "deploy": query.deploy_check(_public(batch_state), deployed_at=deployed_at, live_revision="d" * 40),
        "capacity": query.capacity(_public(batch_state), hours=24),
    }
    return json.dumps(answers, sort_keys=True)


def _private_burst(batch_state: Path) -> None:
    """Private data touching every join a public answer makes: same task id, PR, head, run id and window."""
    at = NOW - timedelta(minutes=30)
    for status, reason in (("failed", "admission_capacity"), ("failed", None), ("done", None)):
        event = emit_mod.settlement_event({"task_id": "heldout-fix-1", "run_nonce": f"p-{status}-{reason}",
                                           "status": status, "never_started_reason": reason, "repo": "priv",
                                           "pr": 101, "pinned_head": fixtures.SHA["fix"],
                                           **fixtures.TRACE_FIX}, now=at, repos=REPOS)
        assert emit_mod.append_event(batch_state, event, now=at, disk=fixtures._ample_disk) == "written"
    review = emit_mod.review_round_event({"task_id": "private-review", "run_nonce": "p", "repo": "priv"}, pr=102,
                                         reviewed_sha=fixtures.SHA["review_b"], review_round=3, verdict="BLOCKED",
                                         now=at, repos=REPOS)
    assert emit_mod.append_event(batch_state, review, now=at, disk=fixtures._ample_disk) == "written"
    fixtures._ci(batch_state, at, repo="priv", pr=102, head=fixtures.SHA["review_b"], run_id=5102)


def test_private_only_data_leaves_every_public_answer_identical(batch_state: Path) -> None:
    """Defect class: a private settlement, review or CI run moves a public lookup, join or aggregate."""
    before = _public_answers(batch_state)
    _private_burst(batch_state)
    assert _public_answers(batch_state) == before
    trusted = query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS)
    assert query.errors(trusted, hours=24)["result"] != json.loads(before)["errors"]["result"]  # the burst is real


@pytest.mark.parametrize(("probe", "private_id", "unknown_id"), [
    ("trace", "heldout-capacity-1", "never-dispatched"),
    ("capacity", "heldout-capacity-1", "never-dispatched"),
    ("tests", 9001, 424242),
    ("triggers", 103, 999),
])
def test_private_and_unknown_ids_are_indistinguishable_to_a_public_caller(
        batch_state: Path, probe: str, private_id: object, unknown_id: object) -> None:
    """Defect class: a public existence probe tells a private identifier from an unknown one."""

    def ask(identifier: object) -> str:
        read = _public(batch_state)
        try:
            if probe == "trace":
                query.trace(read, identifier)  # type: ignore[arg-type]
            elif probe == "capacity":
                query.capacity(read, task_id=identifier)  # type: ignore[arg-type]
            elif probe == "tests":
                query.tests(read, "priv", identifier, junit=query.junit_root(batch_state))  # type: ignore[arg-type]
            else:
                query.triggers(read, "priv", identifier)  # type: ignore[arg-type]
        except query.NotFound:
            return "not_found"
        return "found"

    assert ask(private_id) == ask(unknown_id) == "not_found"
    trusted = query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS)
    if probe == "trace":
        assert query.trace(trusted, private_id)["result"]["task_id"] == private_id  # type: ignore[arg-type]


def test_legacy_and_unclassified_records_never_reach_a_public_query(batch_state: Path) -> None:
    """Defect class: a legacy v1 line (with cwd) or a public-scope event no longer confirmed public is served."""
    root = emit_mod.events_root(batch_state)
    legacy = {"schema_version": 1, "ts": NOW.isoformat(), "event_type": "task.settled", "task_id": "legacy-task",
              "run_nonce": "n", "status": "failed", "cwd": "/somewhere/private"}
    (root / f"{NOW:%Y-%m-%d}.jsonl").write_text(json.dumps(legacy) + "\n", encoding="utf-8")
    unclassified = emit_mod.settlement_event({"task_id": "gone-public", "run_nonce": "n", "status": "failed",
                                              "repo": "pub"}, now=NOW, repos=REPOS)
    assert emit_mod.append_event(batch_state, unclassified, now=NOW, disk=fixtures._ample_disk) == "written"
    narrowed = {"priv": REPOS["priv"]}  # "pub" is no longer registered: its public events are unclassified
    read = query.open_read(batch_state, query.PUBLIC_CALLER, repos=narrowed)
    for task_id in ("legacy-task", "gone-public", "heldout-fix-1"):
        with pytest.raises(query.NotFound):
            query.trace(read, task_id)
    assert query.errors(read, hours=24)["denominators"]["events_read"] == 0
    assert "/somewhere" not in json.dumps(query.errors(query.open_read(batch_state, query.TRUSTED_CALLER), hours=24))


def test_public_caller_reads_no_private_counters_or_scopes(batch_state: Path) -> None:
    """Defect class: the public envelope reports private drop counters, sources or freshness."""
    document = query.errors(_public(batch_state), hours=24)
    assert document["scopes"] == ["public"] and list(document["denominators"]["log_loss"]) == ["public"]
    assert document["provenance"]["source"] == ["telemetry-event.v2:public"]
    assert all(entry["visibility"] == "public" for entry in document["result"]["failures"])


def test_unknown_is_never_reported_as_zero(batch_state: Path) -> None:
    """Defect class: an empty window, damaged counters or an unbound CI attempt read as zero or as passing."""
    empty = query.capacity(_public(batch_state), since=(NOW - timedelta(minutes=1)).isoformat())["result"]
    assert empty["state"] == "unknown" and empty["settlements"] is None and empty["constraints"] is None
    (emit_mod.events_root(batch_state) / "public" / emit_mod.COUNTERS_FILE).write_text("{", encoding="ascii")
    document = query.errors(_public(batch_state), hours=24)
    assert document["denominators"]["log_loss"] == {"public": None}
    assert document["denominators"]["log_complete"] is False


def test_symlinked_scope_is_unavailable_not_empty(batch_state: Path, tmp_path: Path) -> None:
    """Defect class: a symlinked telemetry directory is followed, or reads as an empty log."""
    private = emit_mod.events_root(batch_state) / "private"
    moved = tmp_path / "elsewhere"
    private.rename(moved)
    private.symlink_to(moved, target_is_directory=True)
    with pytest.raises(query.Unavailable):
        query.open_read(batch_state, query.TRUSTED_CALLER, repos=REPOS)
    query.open_read(batch_state, query.PUBLIC_CALLER, repos=REPOS)  # the public scope stays readable


def test_malformed_arguments_refuse_before_any_lookup(batch_state: Path) -> None:
    """Defect class: a path-like or oversized identifier reaches a file path or a join."""
    read = _public(batch_state)
    for call in (lambda: query.trace(read, "../x"), lambda: query.triggers(read, "a/b", 1),
                 lambda: query.tests(read, "pub", 0, junit=query.junit_root(batch_state)),
                 lambda: query.errors(read, hours=10_000),
                 lambda: query.deploy_check(read, deployed_at="yesterday", live_revision=None)):
        with pytest.raises(query.QueryError):
            call()


def test_cli_exit_codes_and_public_default(batch_state: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Defect class: the CLI reads private data without --scope all, or a miss exits 0."""
    assert query.main(["--batch-state", str(batch_state), "capacity", "--task-id", "heldout-capacity-1"]) == 3
    assert json.loads(capsys.readouterr().out) == {"detail": "not_found"}
    assert query.main(["--batch-state", str(batch_state), "--scope", "all", "capacity", "--task-id",
                       "heldout-capacity-1"]) == 0
    assert json.loads(capsys.readouterr().out)["result"]["latest"] == "constraint_recorded"
    assert query.main(["--batch-state", str(batch_state), "trace", "../etc"]) == 2
