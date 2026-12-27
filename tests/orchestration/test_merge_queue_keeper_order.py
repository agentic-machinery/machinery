"""Whole keeper passes over a fake GitHub, including the publisher boundary."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lu_machinery.orchestration import merge_queue_keeper as keeper
from tests.orchestration.test_merge_queue_keeper import (
    FakeGitHub,
    SlowGitHub,
)
from tests.orchestration.test_merge_queue_keeper import (
    configured_roots as configured_roots,
)
from tests.orchestration.test_merge_queue_keeper import (
    product_policy as product_policy,
)


def test_ready_heads_behind_a_full_pass_enter_the_queue_after_queue_work(tmp_path: Path) -> None:
    """Defect class: the backlog consumes a full run before any ready head is read."""
    class Backlog(SlowGitHub):
        def comments(self, number):
            approval = super().comments(number)
            return approval if number <= 4 else []

    fake = Backlog(range(1, 91), seconds=1)
    fake.rows[4]["isInMergeQueue"] = True
    fake.rows[89]["mergeStateStatus"] = "BLOCKED"
    approved = {str(n): f"{n:040x}" for n in (1, 2, 3, 89)}
    approved["90"] = "a" * 40  # another head
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"queued": {}, "resume_at": 90, "approved": approved}))
    read, elapsed = fake.pass_(path)
    assert read[:5] == [4, 3, 2, 1, 90] and len(read) < 90 and elapsed < 180
    assert {n for n, row in fake.rows.items() if row["isInMergeQueue"]} == {1, 2, 3, 4}


def test_newly_green_head_gets_its_turn_even_when_already_read(tmp_path: Path) -> None:
    """Defect class: prior reads keep newly green heads waiting until the rotation ends."""
    fake = SlowGitHub(range(1, 91), seconds=1)
    fake.rows[90]["mergeStateStatus"] = "DIRTY"
    path = tmp_path / "state.json"
    assert fake.pass_(path)[0][0] == 90 and not fake.rows[90]["isInMergeQueue"]
    fake.rows[90]["mergeStateStatus"] = "CLEAN"
    assert fake.pass_(path)[0][0] == 90 and fake.rows[90]["isInMergeQueue"]


@pytest.mark.parametrize("blocked", [{"isDraft": True}, {"title": "[hold] pending"}])
def test_blocked_oldest_retry_cannot_starve_the_next_slow_head(tmp_path: Path, blocked: dict) -> None:
    """Defect class: a skipped draft or held PR monopolizes every slow enqueue turn."""
    fake = SlowGitHub(range(1, 3))
    fake.rows[1].update(blocked)
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"queued": {}, "slow": {"1": "2026-09-24T00:00:00Z", "2": "2026-09-24T00:05:00Z"}}))
    assert fake.pass_(path)[0] == [2]
    assert fake.pass_(path)[0] == [2] and fake.rows[2]["isInMergeQueue"]


@pytest.mark.parametrize(("reason", "refused"), [
    ("OPSEC: merge refused: merge state BLOCKED.", True),
    ("page  final reading  missing  no proof — correct the record or repeat this step", True),
    ("page  teacher conditions  resolve open ticket", True),
    ("ENQUEUE_UNVERIFIED: queue membership is unreadable", False),
    ("ENQUEUE_REFUSED: the disarm FAILED", False),
    ("page  teacher conditions  unknown — restore access to ticket", False),
])
def test_refusals_do_not_count_as_outages_and_repeat_faults_never_go_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], reason: str, refused: bool,
) -> None:
    """Defect class: refusals trip the outage alarm while the journal hides real repeat faults."""
    fake = FakeGitHub()
    client = keeper.GitHub(tmp_path, fake.repository)

    def publish(request, **kwargs):
        assert request.verb == "pr-merge"
        raise keeper.PublishBlocked(reason)

    monkeypatch.setattr(keeper, "request_run", publish)
    monkeypatch.setattr(fake, "enqueue", client.enqueue)
    monkeypatch.setattr(keeper, "GitHub", lambda *_: fake)
    monkeypatch.setattr(keeper.pr_ownership, "keeper_tick", lambda: (["ownership checked"], False))
    state = tmp_path / "state.json"
    argv = ["--apply", "--repo", fake.repository, "--repo-root", str(tmp_path),
            "--state-file", str(state), "--lock-file", str(tmp_path / "lock")]
    for attempt in (1, 2):
        assert keeper.main(argv) == (0 if refused else 1)
        lines = capsys.readouterr().out.splitlines()
        assert not keeper._load(state)["queued"]
        if refused:
            assert any("#42" in line and reason in line for line in lines)
            assert not keeper._failed_runs_path(state).exists()
        else:
            assert "#42" in lines[-1] and reason in lines[-1]
            assert keeper._load(keeper._failed_runs_path(state))["failed_runs"] == attempt
    comments = [body for action, body in fake.actions if action == "comment"]
    assert len(comments) == int(refused)
    if refused:
        assert " ".join(reason.split()) in comments[0]
