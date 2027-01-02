"""Approved #12192 admission and mid-run record-damage defect classes."""

import dataclasses
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import tracemalloc
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.common import repo_root
from lu_machinery.dispatcher import (
    cli,
    git,
    host_admission,
    item_owner,
    lineage,
    ownership,
    store,
    verdict_record,
    worker,
)
from lu_machinery.dispatcher.types import ReviewAttempt, TaskSpec
from lu_machinery.fleet import ignored_task_output
from lu_machinery.fleet_comms import peer_relay
from lu_machinery.ops import context_guard
from lu_machinery.orchestration import (
    dispatch_admission,
    orchestrator_control,
    task_record_store,
    worker_leftovers,
    worktree_claims,
)
from lu_machinery.orchestration.task_record_store import read_task_record
from lu_machinery.review import record_cf_verdict as recorder
from lu_machinery.review import review_lineage
from tests.dispatcher.conftest import prior_worktree, run_git
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.review.test_capability_charge import blocked_reply
from tests.review.test_review_to_lint_class import _blocking_reply
from tests.test_fleet_repos import transferred_catalog

CURRENT_SOL = current_sol()





HEAD = "a" * 40


def admission_readers(root):
    return [
        lambda: review_lineage.review_records(root, repository="org/repo"),
        lambda: store.list_tasks(include_archive=True, strict=True),
        lambda: recorder.admitted_unknown_history(
            repository="org/repo", branch="topic", head_sha=HEAD, task_root=root, repo_root=root
        ),
        lambda: recorder.require_no_outside_review_in_flight(root, "org/repo", HEAD),
    ]


def test_terminal_worktree_disposition_does_not_repeat_settlement_event(tmp_path, monkeypatch):
    """A disposition-only rewrite of a terminal run must not publish a fresh failure."""
    from lu_machinery.api import model_stats_rows
    from lu_machinery.telemetry import emit

    path = tmp_path / "tasks" / "terminal.json"
    path.parent.mkdir()
    tree = tmp_path / "worktree"
    tree.mkdir()
    monkeypatch.setattr(store, "tasks_dir", lambda: path.parent)
    statuses, summary = [], []
    monkeypatch.setattr(emit, "emit_settlement", lambda record, _: statuses.append(record["status"]))
    monkeypatch.setattr(model_stats_rows, "record_settled", lambda _path, record, *_: summary.append(dict(record)))
    record = {"schema_version": 2, "task_id": "terminal", "run_nonce": "run-1", "status": "running",
              "worktree_path": str(tree)}
    store.replace(record, path)
    record["status"] = "failed"
    store.replace(record, path)
    monkeypatch.setattr(worker, "_reap_settled", lambda current, **_: current.update(
        worktree_disposition="retained", worktree_disposition_reason="dirty"))
    worker.settle_left_worktrees()
    assert statuses == ["failed"]
    assert summary[-1]["worktree_disposition_reason"] == "dirty"
    assert json.loads(path.read_text())["worktree_disposition"] == "retained"

    # A verified merge can answer an earlier failure during the same retry.
    monkeypatch.setattr(worker, "_reap_settled", lambda current, **_: current.update(status="done"))
    worker.settle_left_worktrees()
    assert statuses == ["failed", "done"]


CTO, INFRA = "claude-cto", "claude-infra"


@pytest.fixture
def item_seats(tmp_path, monkeypatch):
    """A task store and Fleet plane of the test's own; ``down`` makes publishing fail, ``sent`` lists the mail."""
    from lu_machinery.fleet_comms import authority

    tasks = tmp_path / "tasks"
    tasks.mkdir(exist_ok=True)
    monkeypatch.setattr(store, "tasks_dir", lambda: tasks)
    seats = SimpleNamespace(down=False, sent=[])

    class Plane(authority.AuthorityService):
        def publish_notice(self, **message):
            if seats.down:
                raise authority.AuthorityServiceError("plane_down")
            receipt = super().publish_notice(**message)
            assert receipt.kind == authority.NOTICE_DIGEST_KIND  # defect class: each moved item interrupts its owner
            seats.sent.append(([message["recipient"]], message["body"], receipt.message_id))
            return receipt

    def write(task_id, status="failed", **fields):
        store.replace({"schema_version": 2, "task_id": task_id, "run_nonce": task_id, "mode": "workspace-write",
                       "status": status, "owner": task_id, "deputy": CTO, **fields})
        return store.read(task_id)

    monkeypatch.setattr(authority, "open_authority_service", lambda: Plane(root=tmp_path / "plane"))
    seats.write = write
    return seats


@pytest.fixture
def finished_review(low_review, item_seats, tmp_path, monkeypatch):
    """``finish`` publishes a finished review of PR 1 and settles its verdict through the real recorder.

    ``low_review`` answers for GitHub. ``mail`` holds the author's messages, ``comments`` the pull request's.
    """
    from lu_machinery.fleet_comms import authority

    run_git(tmp_path, "init", "-q", str(tmp_path / "repo"))
    monkeypatch.delenv(ownership.PLACED_WORKTREE_ENV, raising=False)  # a placed test runner is not main's supervisor
    monkeypatch.setattr(verdict_record.git, "resolve_repo", lambda _repo: (tmp_path / "repo", {}))
    monkeypatch.setattr("lu_machinery.common.task_store_paths.tasks_dir", store.tasks_dir)
    mail, service = [], authority.open_authority_service

    class Plane(service().__class__):
        def publish_message(self, **message):
            if item_seats.down:
                raise authority.AuthorityServiceError("plane_down")
            receipt = super().publish_message(**message)
            if receipt.message_id not in [sent for _, _, sent in mail]:
                mail.append((message["recipients"], message["body"], receipt.message_id))
            return receipt

    monkeypatch.setattr(authority, "open_authority_service", lambda: Plane(root=tmp_path / "plane"))
    monkeypatch.setattr(worker, "_settle_left", lambda *_args: None)  # the cleanup's other work
    monkeypatch.setattr(peer_relay, "_ledger_owner", lambda *_pr: None)
    item_seats.write("author", "running")
    template = json.loads((store.tasks_dir() / "review-one.json").read_text())
    (store.tasks_dir() / "review-one.json").unlink()

    def finish(reply=None, **fields):
        result = store.tasks_dir() / "review-one.result"
        if reply is not None:
            result.write_text(reply)
        record = {**template, "schema_version": 2, "run_nonce": "run-1", "mode": "read-only", "pr": 1,
                  "review_branch": template["worktree_branch"], "require_review_verdict": True,
                  "review_mode": "cross_family", "parent_task_id": "author", "owner": "review-one",
                  "result_sha256": hashlib.sha256(result.read_bytes()).hexdigest(), **fields}
        verdict_record.mark(record)
        store.replace(record)
        verdict_record.settle(record)
        return store.read("review-one").get("verdict_record")

    return SimpleNamespace(finish=finish, mail=mail, comments=low_review[1], head=template["worktree_base_sha"],
                           seats=item_seats)


@pytest.mark.parametrize(("reply", "verdict"), [(None, "APPROVED"), (_blocking_reply(["P1"]), "CHANGES_REQUESTED")])
def test_a_finished_review_is_recorded_once_and_its_author_told(finished_review, reply, verdict, capsys):
    """Defect class: a finished verdict waits for its author, recording it by hand afterwards posts it twice,
    or a recorded CHANGES_REQUESTED verdict omits the exact finding-outcome command so round 2 fails (#3494)."""
    assert finished_review.finish(reply)["state"] == "recorded"
    [comment] = finished_review.comments
    assert f"verdict={verdict}" in comment["body"]
    [(seats, body, _)] = finished_review.mail
    assert seats == ["author"]
    expected_prefix = f"Review review-one, PR #1: {verdict} is recorded at {finished_review.head}."
    if verdict == "APPROVED":
        assert body == expected_prefix
    else:
        expected_cmd = (
            f"{recorder.RECORDER_COMMAND} finding-outcome --task-id review-one --pr 1 --finding F1 --label fixed"
        )
        assert body.startswith(expected_prefix) and expected_cmd in body

    assert recorder.main(["--task-id", "review-one", "--pr", "1"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["comment"] == "existing"
    if verdict == "APPROVED":
        assert "finding_outcome_commands" not in receipt
    else:
        assert receipt["finding_outcome_commands"] == [expected_cmd]
    assert len(finished_review.comments) == 1


def test_a_refused_verdict_reaches_the_author_in_the_recorders_words(finished_review, monkeypatch, capsys):
    """Defect class: an automatic record that skips a hard condition, or hides why it was refused."""
    monkeypatch.setattr(recorder, "_pr", lambda *_: {
        "number": 1, "headRefOid": "f" * 40, "headRefName": store.read("review-one")["review_branch"]})
    refused = finished_review.finish(_blocking_reply(["P1"]))
    assert recorder.main(["--task-id", "review-one", "--pr", "1"]) == 1
    assert (refused["state"], refused["text"]) == ("refused", capsys.readouterr().out.strip())
    [(seats, body, _)] = finished_review.mail
    assert seats == ["author"] and body.endswith(refused["text"]) and finished_review.comments == []


@pytest.mark.parametrize("fields", [
    {"status": "failed"}, {"require_review_verdict": None}, {"advisory_role": "design"}, {"pr": None, "review_branch": None}])
def test_only_a_finished_review_of_a_pull_request_is_recorded(finished_review, fields):
    """Defect class: a failed run, a gate or an advisory reply is published as a verdict."""
    assert finished_review.finish(**fields) is None
    assert finished_review.comments == [] and finished_review.mail == []


def test_a_blocked_reply_without_findings_is_left_to_its_author(finished_review):
    """Defect class: pending CI, or a missing capability the CTO may still classify, becomes a recorded rejection."""
    assert finished_review.finish(blocked_reply())["state"] == "left_to_author"
    assert finished_review.comments == [] and len(finished_review.mail) == 1


def test_a_github_limit_is_retried_by_the_hourly_cleanup(finished_review, monkeypatch):
    """Defect class: a verdict stopped by GitHub's limit is lost, or its author is told every hour."""
    from lu_machinery.common.github_client import GitHubRateLimited

    answer, resets = recorder._pr, iter(range(100, 200))

    def limited(*_args):
        raise GitHubRateLimited(next(resets))

    monkeypatch.setattr(recorder, "_pr", limited)
    assert finished_review.finish()["state"] == "pending"
    worker.settle_left_worktrees()
    assert store.read("review-one")["verdict_record"]["state"] == "pending" and len(finished_review.mail) == 1

    monkeypatch.setattr(recorder, "_pr", answer)
    worker.settle_left_worktrees()
    worker.settle_left_worktrees()
    assert store.read("review-one")["verdict_record"]["state"] == "recorded"
    assert len(finished_review.comments) == 1 and len(finished_review.mail) == 2


def test_a_line_fleet_comms_did_not_take_is_sent_by_the_hourly_cleanup(finished_review):
    """Defect class: the outcome is saved, its message fails once, and the author waits for it for ever."""
    finished_review.seats.down = True
    noted = finished_review.finish()
    assert (noted["state"], noted["told"], finished_review.mail) == ("recorded", None, [])
    finished_review.seats.down = False
    worker.settle_left_worktrees()
    worker.settle_left_worktrees()
    assert len(finished_review.mail) == 1 and len(finished_review.comments) == 1
    assert store.read("review-one")["verdict_record"]["told"] == finished_review.mail[0][2]


@pytest.mark.parametrize("found_by", ["its waiting author", "the placement of another task"])
def test_a_placed_review_whose_supervisor_died_is_recorded_when_it_is_recovered(finished_review, monkeypatch, found_by):
    """Defect class: a recovered placed review is handed to its author as done, its verdict an hour later, or another
    turn's settlement waits for GitHub because it found that review."""
    from lu_machinery.orchestration import dead_worker_state

    released = []

    def reconcile(*_args, read_record, **_ports):
        status = read_record("review-one", "run-1")["status"]
        if status == "running":
            return
        assert status == "done"
        released.append(len(finished_review.comments))

    monkeypatch.setattr(dead_worker_state, "worker_liveness", lambda _record: False)
    monkeypatch.setattr(worker, "_open_placed_run", lambda *_a: SimpleNamespace(
        recover_after_supervisor_death=lambda: "done", read=lambda: {}, hands=SimpleNamespace(server="peer"), settings=None))
    monkeypatch.setattr(worker, "_collect_placed_artifacts", lambda _run: True)
    monkeypatch.setattr(worker, "_project_placement", lambda record, _outcome: record.update(status="done"))
    monkeypatch.setattr(worker.placement, "reconcile", reconcile)
    monkeypatch.setattr(worker, "_reap_settled", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "_spec", lambda *_a: SimpleNamespace(worktree=None))
    monkeypatch.setattr(worker.git, "snapshot_delivery", lambda *_a: {})
    monkeypatch.setattr(worker.change_audit, "settle", lambda *_a, **_k: None)
    finished_review.finish(status="running", pid=2**30, process_start="gone", placement={"server": "peer"})
    if found_by == "the placement of another task":
        worker.reconcile_placement(store.tasks_dir(), SimpleNamespace(server="peer"), None)
        assert store.read("review-one")["status"] == "running" and not finished_review.comments
        with pytest.raises(worker.placement.CopyPending):
            worker.reconcile_placement(store.tasks_dir(), SimpleNamespace(server="peer"), None, settled_run=("next", "other"))
        assert finished_review.comments == []
    worker._observe(store.read("review-one"))
    assert store.read("review-one")["verdict_record"]["state"] == "recorded"
    assert released == ([1] if found_by == "its waiting author" else [])
    assert len(finished_review.comments) == len(finished_review.mail) == 1


@pytest.mark.parametrize("supervisor_lives", [False, True])
def test_a_verdict_left_by_a_supervisor_that_died_after_its_result_is_recorded_at_the_next_look(
        finished_review, monkeypatch, supervisor_lives):
    """Defect class: a supervisor dies between its terminal record and the recorder, and the author who waits sees
    "done" an hour before the verdict; or the author's look repeats the work of a living supervisor."""
    from lu_machinery.orchestration import dead_worker_state

    monkeypatch.setattr(dead_worker_state, "worker_liveness", lambda _record: supervisor_lives)
    with monkeypatch.context() as died:
        died.setattr(verdict_record, "settle", lambda _record: None)
        finished_review.finish()
    record, code = worker.wait("review-one", "run-1", timeout=5)
    assert (record["status"], code) == ("done", 0)
    assert record["verdict_record"]["state"] == ("pending" if supervisor_lives else "recorded")
    assert len(finished_review.comments) == len(finished_review.mail) == (not supervisor_lives)


def test_a_wait_that_came_over_ssh_records_the_verdict(finished_review, monkeypatch, tmp_path):
    """Defect class: a placed author's wait finds the verdict of a dead supervisor, but runs on main without the host's
    roots, so the verdict is refused for good."""
    monkeypatch.setenv("LU_PRIMARY_REPO_ROOT", "")

    def checkout(_repo):
        if not os.environ["LU_PRIMARY_REPO_ROOT"]:
            raise repo_root.StateRootError("no repository checkouts root is configured")
        return tmp_path / "repo", {}

    monkeypatch.setattr(git, "resolve_repo", checkout)
    monkeypatch.setattr(repo_root, "_native_hook_environment", lambda _cwd: {"LU_PRIMARY_REPO_ROOT": str(tmp_path)})
    assert finished_review.finish()["state"] == "recorded" and len(finished_review.comments) == 1


def test_two_attempts_at_once_give_one_verdict_and_one_message(finished_review, monkeypatch):
    """Defect class: of two attempts at once, the one GitHub refused overwrites the other's result, or tells the author
    after it that nothing was recorded."""
    finished_review.finish(status="running")
    record = {**store.read("review-one"), "status": "done"}
    verdict_record.mark(record)
    store.replace(record)
    recording, second, attempts = threading.Event(), threading.Event(), []
    real, lock = verdict_record._record, git._file_lock

    def slow_first(review):
        attempts.append(threading.current_thread().name)
        (recording if attempts[-1] == "first" else second).set()
        assert second.wait(10)  # it is at the lock, or here when nothing holds it back
        return real(review)

    def seen_lock(*args, **kwargs):
        if threading.current_thread().name != "first":
            second.set()
        return lock(*args, **kwargs)

    monkeypatch.setattr(verdict_record, "_record", slow_first)
    monkeypatch.setattr(git, "_file_lock", seen_lock)
    first = threading.Thread(target=verdict_record.settle, args=(dict(record),), name="first")
    first.start()
    assert recording.wait(10)
    verdict_record.settle(dict(record))
    first.join(10)
    assert attempts == ["first"] and store.read("review-one")["verdict_record"]["state"] == "recorded"
    assert len(finished_review.comments) == len(finished_review.mail) == 1


@pytest.mark.parametrize("ordered_for", [{"pr": 1}, {"pr": None}], ids=["pull request", "branch only"])
def test_the_present_owner_of_the_pull_request_is_told(finished_review, monkeypatch, ordered_for):
    """Defect class: a pull request changes hands during its review and only the former owner hears the verdict."""
    finished_review.seats.write("successor", "running")
    monkeypatch.setattr(peer_relay, "_ledger_owner", lambda _repository, number: {1: "successor"}.get(number))
    finished_review.finish(**ordered_for)
    [(seats, body, _)] = finished_review.mail
    assert seats == ["successor"] and body.startswith("Review review-one, PR #1: APPROVED")


def test_the_present_owner_is_told_when_only_the_commit_status_fails(finished_review, monkeypatch):
    """Defect class: the verdict is on the pull request without its status, and the former owner alone hears that it is
    not recorded."""
    def refuse(**_status):
        raise RuntimeError("HTTP 502")

    finished_review.seats.write("successor", "running")
    monkeypatch.setattr(peer_relay, "_ledger_owner", lambda _repository, number: {1: "successor"}.get(number))
    monkeypatch.setattr(recorder, "post_commit_status", refuse)
    assert finished_review.finish(pr=None)["state"] == "refused" and len(finished_review.comments) == 1
    assert [(seats, body) for seats, body, _ in finished_review.mail] == [
        (["successor"], f"Review review-one, PR #1: APPROVED is on the pull request at {finished_review.head}, but its "
                        "commit status failed: HTTP 502")]


def test_the_supervisor_records_the_verdict_after_its_result_is_published(sandbox):
    """Defect class: settlement never calls the recorder, or calls it while the review still counts as running."""
    from tests.review.record_support import APPROVAL_REPLY

    tree = prior_worktree(sandbox, "reviewed")
    task = sandbox.cli("dispatch", "--agent", "sol", "--model", "echo", "--prompt", APPROVAL_REPLY, "--cwd",
                       str(tree)).stdout.splitlines()
    record = sandbox.settle(task)
    assert "verdict_record" not in record  # not a review
    path = sandbox.tasks / f"{record['task_id']}.json"
    path.write_text(json.dumps({**record, "status": "running", "pr": 1, "review_branch": "codex/reviewed",
                                "require_review_verdict": True}))
    shutil.rmtree(sandbox.scratch_base / record["task_id"], ignore_errors=True)
    subprocess.run([sandbox.python, "-c", """
import json, sys
from pathlib import Path
from lu_machinery.dispatcher import verdict_record, worker
def recorder(record):
    seen = json.loads(Path(sys.argv[1]).read_text())
    return "refused", f"{seen['status']} {seen['verdict_record']['state']}"
verdict_record._record, verdict_record._tell = recorder, lambda _record: "sent"
worker.supervise(Path(sys.argv[1]), {}, 10)
""", str(path)], cwd=sandbox.repo, env=sandbox.env, check=True, timeout=60)
    assert json.loads(path.read_text())["verdict_record"]["text"] == "done pending"


def _seats_of(task_id):
    record = store.read(task_id)
    return record["owner"], record["deputy"]


@pytest.mark.parametrize(("fields", "moves"), [
    ({"status": "done", "delivery_merge_sha": HEAD}, True),
    ({"status": "crashed"}, True),
    ({"status": "failed", "mode": "read-only"}, True),
    ({"status": "done", "mode": "read-only"}, False),
    ({"status": "done", "orchestrator": {"stream": "epic:1"}}, False),
    ({"status": "no_deliverable", "orchestrator": {"stream": "epic:1"},
      "no_deliverable_reason": "orchestrator_handoff: turn handed off (handoff_ref=1)"}, False),
    ({"status": "no_deliverable", "orchestrator": {"stream": "epic:1"},
      "no_deliverable_reason": "orchestrator_blocked: turn ended blocked (handoff_ref=1)"}, True),
    ({"status": "running"}, False),
])
def test_finished_owner_hands_an_unproven_item_to_its_deputy_once(item_seats, fields, moves):
    """Defect class: an item whose worker ended (merged included) keeps a finished owner, or its deputy is not told."""
    record = item_seats.write("work", ticket="o/r#7", **fields)
    item_owner.hand_over([record])
    item_owner.hand_over([store.read("work")])
    if not moves:
        assert _seats_of("work") == ("work", CTO) and item_seats.sent == []
        return
    assert _seats_of("work") == (CTO, None) == (record["owner"], record["deputy"])
    [(recipients, body, message_id)] = item_seats.sent
    assert recipients == [CTO] and "task work" in body and "o/r#7" in body
    handover = store.read("work")["owner_handover"]
    assert (handover["from"], handover["message_id"]) == ("work", message_id)


def test_new_owner_is_recorded_while_fleet_is_down_and_told_by_the_cleanup(item_seats, monkeypatch):
    """Defect class: a Fleet outage at settlement loses the handover or its message."""
    monkeypatch.setattr(worker, "_settle_left", lambda *_: None)
    item_seats.down = True
    item_owner.hand_over([item_seats.write("work")])
    assert _seats_of("work") == (CTO, None) and store.read("work")["owner_handover"]["message_id"] is None
    item_seats.down = False
    worker.settle_left_worktrees()
    worker.settle_left_worktrees()
    assert [recipients for recipients, *_ in item_seats.sent] == [[CTO]]
    assert store.read("work")["owner_handover"] | {"at": None} == {
        "from": "work", "at": None, "message_id": item_seats.sent[0][2]}


def test_items_of_an_ended_coordinator_move_to_its_successor_in_one_message(item_seats):
    """Defect class: a coordinator that ended keeps its items, or its successor gets one message per item."""
    turn = {"orchestrator": {"stream": "epic:1"}, "owner": "turn-a"}
    item_seats.write("turn-a", "running", **turn)
    items = [item_seats.write(name, deputy="turn-a", parent_task_id="turn-a") for name in ("one", "two")]
    item_owner.hand_over(items)
    assert _seats_of("one") == _seats_of("two") == ("turn-a", CTO)
    ended = item_seats.write("turn-a", "done", **turn)
    item_seats.write("turn-b", "running", orchestrator={"stream": "epic:1"})
    lineage.record_adoption(ended, {"task_id": "turn-b", "run_nonce": "turn-b"})
    worker.settle_left_worktrees()
    assert _seats_of("one") == _seats_of("two") == ("turn-b", CTO)
    assert [recipients for recipients, *_ in item_seats.sent] == [["turn-a"], ["turn-b"]]
    assert "task one" in item_seats.sent[1][1] and "task two" in item_seats.sent[1][1]


@pytest.mark.parametrize("fields", [
    {"owner": "turn-gone", "deputy": CTO}, {"owner": "turn-gone", "deputy": INFRA},
    {"parent_task_id": "author"}])
def test_todays_lane_coordinator_ranks_before_seats_recorded_earlier(item_seats, monkeypatch, fields):
    """Defect class: a fallback seat recorded while the lane was empty takes the item from its live coordinator."""
    monkeypatch.setattr(item_owner, "_lane_coordinator", {"epic:1": "turn-now"}.get)
    item_seats.write("author", owner=CTO, deputy=None)
    item_seats.write("turn-gone", "crashed", orchestrator={"stream": "epic:1"})
    item_seats.write("turn-now", "running", orchestrator={"stream": "epic:1"})
    item_owner.hand_over([item_seats.write("work", parent_stream="epic:1", **fields)])
    assert _seats_of("work") == ("turn-now", INFRA if fields.get("deputy") == INFRA else CTO)
    untold = {"from": "work", "at": store.now(), "message_id": None}
    item_owner.hand_over([item_seats.write("untold", parent_stream="epic:1", owner=CTO, owner_handover=untold)])
    assert _seats_of("untold") == (CTO, None)
    assert "task untold (failed), ticket none, PR none, was work, deputy none" in item_seats.sent[-1][1]


def test_cleanup_with_an_old_copy_does_not_tell_an_owner_twice(item_seats):
    """Defect class: a cleanup that listed the task before its settlement ended sends the same item again."""
    old = item_seats.write("work")
    item_owner.hand_over([store.read("work")])
    item_owner.hand_over([old, item_seats.write("other")])
    assert [body.count("task work") for _, body, _ in item_seats.sent] == [1, 0]


def test_item_that_changed_after_an_interrupted_handover_is_still_told(item_seats, monkeypatch):
    """Defect class: a retry with other text under the first message's key is refused every hour, for ever."""
    record = item_seats.write("work")
    with monkeypatch.context() as patch:
        patch.setattr(store, "replace", lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")))
        item_owner.hand_over([record])
    assert _seats_of("work") == ("work", CTO) and len(item_seats.sent) == 1
    item_owner.hand_over([item_seats.write("work", "done", delivery_pr=7)])
    assert _seats_of("work") == (CTO, None)
    assert store.read("work")["owner_handover"]["message_id"] == item_seats.sent[-1][2] is not None


def test_dispatch_names_the_launching_seat_as_deputy(item_seats, monkeypatch):
    """Defect class: a task starts with no deputy, or with one that is not live or has no drained inbox."""
    item_seats.write("author", "running")
    item_seats.write("ended", "failed", owner=INFRA)

    def deputy(initiator=None, **linkage):
        fields = item_owner.at_dispatch("new", linkage, initiator)
        assert fields["owner"] == "new"
        return fields["deputy"]

    assert deputy() == deputy("a-person") == deputy("claude-cto-27b21508") == CTO
    assert deputy(INFRA) == INFRA
    assert deputy(CTO, parent_task_id="author") == "author"
    assert deputy(CTO, parent_task_id="ended") == INFRA

    def unreadable(*_args, **_kwargs):
        raise store.TaskRecordError("TASK_RECORD_DAMAGED")

    monkeypatch.setattr(store, "read", unreadable)
    assert deputy(INFRA, parent_task_id="author") == INFRA  # doubt about a seat never stops a dispatch
    assert deputy(parent_task_id="author") == CTO


def test_sweep_borrower_checks_reuse_unchanged_unrelated_records(tmp_path, monkeypatch):
    """Repeated checks must avoid rereading unrelated records and still see new and moved claims."""
    monkeypatch.setattr(store, "tasks_dir", lambda: tmp_path)
    owner_tree = tmp_path / "owner"
    other_tree = tmp_path / "other"
    owner_tree.mkdir()
    other_tree.mkdir()
    owner = {"task_id": "owner", "worktree_path": str(owner_tree)}
    record = {"schema_version": 2, "task_id": "borrower", "run_nonce": "run", "status": "running",
              "worktree_path": str(other_tree)}
    path = tmp_path / "borrower.json"
    path.write_text(json.dumps(record))
    reads = []
    read_record = worker.read_listed_task_record

    def read(candidate, **kwargs):
        reads.append(candidate.name)
        return read_record(candidate, **kwargs)

    monkeypatch.setattr(worker, "read_listed_task_record", read)
    claims = worker._BorrowerPaths()
    assert worker._borrowed(owner, claims) is False
    assert worker._borrowed(owner, claims) is False
    assert reads == ["borrower.json"]

    alias = tmp_path / "alias"
    alias.symlink_to(owner_tree, target_is_directory=True)
    record["worktree_path"] = str(alias)
    path.write_text(json.dumps(record))
    assert worker._borrowed(owner, claims) is True

    # Equal metadata stamps let us reuse the path, while a symlink can still move.
    alias.unlink()
    alias.symlink_to(other_tree, target_is_directory=True)
    assert worker._borrowed(owner, claims) is False
    (tmp_path / "new.json").write_text(json.dumps({**record, "task_id": "new", "worktree_path": str(owner_tree)}))
    assert worker._borrowed(owner, claims) is True


def test_strict_attempt_scan_keeps_a_moved_record_and_its_reply_once(tmp_path, monkeypatch):
    """Defect class: archive relocation refuses attempt checks or counts one run twice."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    hot = tmp_path / "review.json"
    archived = tmp_path / "archive" / hot.name
    archived.parent.mkdir()
    reply = hot.with_suffix(".result")
    archived_reply = archived.with_suffix(".result")
    reply.write_text("VERDICT: APPROVE")
    binding = ReviewAttempt(review_id="review-id", attempt_id="attempt-id", manifest_sha256="b" * 64)
    hot.write_text(json.dumps({
        "task_id": "review", "schema_version": 2, "status": "done",
        "review_attempt": binding, "result_file": str(reply),
    }))
    read_bytes = task_record_store.read_regular_bytes

    def archive_before_read(path):
        if path == hot and hot.exists():
            hot.rename(archived)
            reply.rename(archived_reply)
        return read_bytes(path)

    monkeypatch.setattr(task_record_store, "read_regular_bytes", archive_before_read)

    records = store.list_tasks(include_archive=True, strict=True)
    assert [(record["task_id"], record["result_file"]) for record in records] == [("review", str(archived_reply))]
    with pytest.raises(ValueError, match="review attempt already spent"):
        store.check_review_attempt(binding)


@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize(("foreign", "refused"), [
    (b"[curriculum_manifest_canary] Manifest written successfully: 3901 files\n", True),
    (b'{"schema":"agy-read-only.v1","task_id":"worker"}', False),
    (b'{"schema_version":"code-review-findings.v1","findings":[]}', False),
    (b'["a proof list"]', True),
])
def test_foreign_sidecar_blocks_review_admission_only_when_it_may_hold_a_record(
    tmp_path, monkeypatch, caplog, foreign, refused, archived
):
    """A foreign JSON object must not deny an unrelated review or spend its attempt.

    Text that is not JSON and a non-empty array are not foreign: either may hold a record, so
    every admission reader refuses them rather than skipping a possible live run (#1440).
    """
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    archive = tmp_path / "archive"
    archive.mkdir()
    valid = dict(task_id="unrelated", schema_version=2, repository="org/repo", status="done", review_profile="infra")
    (tmp_path / "unrelated.json").write_text(json.dumps(valid))
    sidecar = (archive if archived else tmp_path) / "worker.manifest-canary.json"
    sidecar.write_bytes(foreign)
    if refused:
        readers = admission_readers(tmp_path)
        for reader in readers[:3]:
            with pytest.raises((ValueError, recorder.RecordError), match=re.escape("worker.manifest-canary.json")):
                reader()
        # The in-flight guard reads the active (hot) ledger only; an archived record is terminal.
        if archived:
            assert readers[3]() is None
        else:
            with pytest.raises(recorder.RecordError, match="RED_TEAM_REFUSED: task ledger unavailable"):
                readers[3]()
        with pytest.raises(ValueError, match=re.escape("worker.manifest-canary.json")):
            store.check_review_attempt(dict(review_id="unused", attempt_id="unused", manifest_sha256="b" * 64))
        return
    assert [record["task_id"] for _, record in admission_readers(tmp_path)[0]()] == ["unrelated"]
    assert [record["task_id"] for record in admission_readers(tmp_path)[1]()] == ["unrelated"]
    assert admission_readers(tmp_path)[2]() == ()
    assert admission_readers(tmp_path)[3]() is None
    store.check_review_attempt(dict(review_id="unused", attempt_id="unused", manifest_sha256="b" * 64))
    assert str(sidecar) in caplog.text


def _plant_record_and_copy(root, copy_name, **copy_updates):
    """Plant ``worker.json`` and a misnamed copy; a None update omits the field from the copy."""
    record = dict(task_id="worker", schema_version=2, run_nonce="n1", repository="org/repo", status="done",
                  review_mode="independent", review=True, retried=False)
    (root / "worker.json").write_text(json.dumps(record))
    copy = {**record, **copy_updates}
    (root / copy_name).write_text(json.dumps({key: value for key, value in copy.items() if value != "__omit__"}))


def test_exact_copy_of_a_named_record_does_not_block_admission(tmp_path, monkeypatch):
    """Defect class: a worker's saved copy of a task record refused every review admission read."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    _plant_record_and_copy(tmp_path, "worker.copy.json")
    readers = admission_readers(tmp_path)
    assert [path.name for path, _ in readers[0]()] in ([], ["worker.json"])
    assert [record["task_id"] for record in readers[1]()] == ["worker"]
    assert readers[2]() == ()
    assert readers[3]() is None


_READERS = [
    (0, "task record worker.COPY.json has invalid task identity"),
    (1, "unreadable task record .*worker.COPY"),
    (2, "task record .*worker.COPY.* unreadable"),
    (3, "RED_TEAM_REFUSED: task ledger unavailable"),
]
_READER_IDS = ["review_records", "list_tasks_strict", "admitted_unknown_history", "in_flight_guard"]
_MOVE_OUT = r"move it out of the task directory \(for example into <task-id>\.artifacts/\)"


@pytest.mark.parametrize("reader, message", _READERS, ids=_READER_IDS)
@pytest.mark.parametrize("copy_name, updates", [
    ("forged", {"run_nonce": "n2"}),
    ("claims", {"worktree_path": "/virtual/checkout", "review_profile": "infra", "review_head": HEAD,
                "review_attempt": 1}),
    ("status_nulled", {"status": None}),
    ("review_mode_omitted", {"review_mode": "__omit__"}),
    ("mid_run", {"status": "running"}),
    ("true_as_one", {"review": 1}),
    ("false_as_zero", {"retried": 0}),
])
def test_divergent_copy_still_blocks_admission(tmp_path, monkeypatch, reader, message, copy_name, updates):
    """Defect class: a copy differing from its named record in any field is skipped as if it were identical."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    errors = (ValueError, recorder.BranchFactsError, recorder.RecordError)
    _plant_record_and_copy(tmp_path, f"worker.{copy_name}.json", **updates)
    with pytest.raises(errors, match=message.replace("COPY", copy_name)) as caught:
        admission_readers(tmp_path)[reader]()
    assert re.search(_MOVE_OUT, str(caught.value))


@pytest.mark.parametrize("reader, message", _READERS, ids=_READER_IDS)
def test_orphaned_or_renamed_record_still_blocks_admission(tmp_path, monkeypatch, reader, message):
    """Defect class: a record with no correctly named twin (or an archived-only one) is skipped as a copy."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    errors = (ValueError, recorder.BranchFactsError, recorder.RecordError)
    _plant_record_and_copy(tmp_path, "worker.copy.json")
    (tmp_path / "worker.json").rename(tmp_path / "worker.renamed.json")
    with pytest.raises(errors, match=message.replace("COPY", "(copy|renamed)")):
        admission_readers(tmp_path)[reader]()
    (tmp_path / "worker.renamed.json").unlink()
    (tmp_path / "archive").mkdir()
    (tmp_path / "archive" / "worker.json").write_text((tmp_path / "worker.copy.json").read_text())
    with pytest.raises(errors, match=message.replace("COPY", "copy")):
        admission_readers(tmp_path)[reader]()


def test_receipt_marker_cannot_hide_legacy_review_claim(tmp_path, monkeypatch):
    """A receipt marker cannot remove a lifecycle claim from admission's inventory."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    record = dict(schema="agy-read-only.v1", task_id="legacy-review", agent="claude", status="done",
                  review_profile="infra", review_mode="cross_family", repository="org/repo", worktree_branch="topic")
    (tmp_path / "legacy-review.receipt.json").write_text(json.dumps(record))

    assert [row["task_id"] for _, row in review_lineage.review_records(tmp_path, repository="org/repo")] == [
        "legacy-review"
    ]
    assert [row["task_id"] for row in store.list_tasks(include_archive=True, strict=True)] == ["legacy-review"]


@pytest.mark.parametrize(("marker", "value"), [
    ("pr", 12192),
    ("review_attempt", {"review_id": "legacy"}),
    ("require_review_verdict", True),
    ("review_profile", "infra"),
    ("review_author_model", CURRENT_SOL),
    ("review_risk", "high"),
    ("review_mode", "cross_family"),
    ("type", "review"),
])
def test_legacy_review_flags_remain_visible_to_lineage(tmp_path, marker, value):
    """Every established review flag retains a legacy row in lineage inventory."""
    (tmp_path / "legacy-review.json").write_text(json.dumps({"repository": "org/repo", marker: value}))

    assert [path.name for path, _ in review_lineage.review_records(tmp_path, repository="org/repo")] == [
        "legacy-review.json"
    ]


@pytest.mark.parametrize("damaged", [
    b'{"schema_version":2,"task_id":"damaged",',
    b'{"schema_version":3,"task_id":"damaged"}',
    b'{"schema_version":"2","task_id":"damaged"}',
    b'{"schema_version":2,"task_id":"forged"}',
    '{"schema_version":2,"task_id":"damaged"}'.encode("utf-16"),
    b'\xef\xbb\xbf{"schema_version":2,"task_id":"damaged"}',
    b'\xef\xbb\xbf\n{"schema_version":2,"task_id":"damaged"}',
    b'\xef\xbb\xbf\t  {"schema_version":2,"task_id":"damaged"}',
    '\ufeff\u00a0{"schema_version":2,"task_id":"damaged"}'.encode("utf-8"),
    b'\x00\x00{"schema_version":2,"task_id":"damaged"}',
])
def test_damaged_record_still_refuses_admission(tmp_path, monkeypatch, damaged):
    """Corruption or forged identity must not disappear from admission scans."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    archive = tmp_path / "archive"
    archive.mkdir()
    legacy = archive / "legacy.20261030T000000Z.1.archived.json"
    legacy.write_text(json.dumps(dict(task_id="legacy", status="done", review_profile="infra", repository="org/repo")))
    assert read_task_record(legacy)["task_id"] == "legacy"
    assert [record["task_id"] for _, record in admission_readers(tmp_path)[0]()] == ["legacy"]
    (tmp_path / "damaged.json").write_bytes(damaged)
    for reader in admission_readers(tmp_path):
        with pytest.raises((ValueError, recorder.RecordError)):
            reader()


@pytest.mark.parametrize("phase", ["provider_exit", "settlement_cutoff", "terminal_write"])
@pytest.mark.parametrize("damage", ["deleted", "truncated", "non_object", "missing_nonce", "replaced_nonce", "recursion"])
def test_mid_run_record_damage_publishes_typed_terminal_failure(sandbox, monkeypatch, phase, damage):
    """Record loss/corruption cannot strand a supervisor or overwrite a replacement run."""
    from tests.dispatcher import stub_provider

    monkeypatch.setenv("LU_TASKS_DIR", str(sandbox.tasks))
    monkeypatch.setattr(worker.providers, "load", lambda _agent: stub_provider)
    spec = TaskSpec("damage-probe", "codex", "echo", None, "read-only", sandbox.repo,
                    sandbox.repo / "damage-probe.prompt", sandbox.tasks / "damage-probe.result")
    spec.prompt_file.write_bytes(b"literal final response")
    record = store.new_record(spec, {"key": "public", "github": str(sandbox.remote)}, "main",
                              run_git(sandbox.repo, "rev-parse", "HEAD"), {"research_owned_path": []})
    record["prompt_file"] = str(sandbox.tasks / "damage-probe.prompt")
    path = store.create(record, b"literal final response")
    (sandbox.tasks / "logs").mkdir()
    original = worker.communicate if phase == "provider_exit" else getattr(
        store, "begin_settlement" if phase == "settlement_cutoff" else "_write"
    )
    damaged = False

    def damage_record():
        nonlocal damaged
        if damaged:
            return
        damaged = True
        if damage == "deleted":
            path.unlink()
        elif damage == "truncated":
            path.write_text('{"schema_version":2,')
        elif damage == "non_object":
            path.write_text("[]")
        elif damage == "recursion":
            path.write_text("[" * 100000)
        elif damage == "missing_nonce":
            path.write_text("{}")
        else:
            path.write_text(json.dumps(dict(record, run_nonce="replacement")))

    def interrupted(*args, **kwargs):
        if phase == "terminal_write":
            if args[1].get("status") not in store.ACTIVE:
                damage_record()
            return original(*args, **kwargs)
        result = original(*args, **kwargs)
        damage_record()
        return result

    monkeypatch.setattr(worker if phase == "provider_exit" else store,
                        "communicate" if phase == "provider_exit" else (
                            "begin_settlement" if phase == "settlement_cutoff" else "_write"), interrupted)
    reaped = []
    monkeypatch.setattr(worker, "_reap_settled", lambda *_args, **_kwargs: reaped.append(True))
    previous_term, previous_int = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
    if damage == "replaced_nonce":
        with pytest.raises(store.TaskRecordError, match="TASK_RECORD_REPLACED"):
            worker.supervise(path, {}, 10)
        assert json.loads(path.read_text())["run_nonce"] == "replacement"
    else:
        worker.supervise(path, {}, 10)
        terminal = store.read("damage-probe", record["run_nonce"])
        assert terminal["status"] == "crashed"
        assert terminal["error"] == "TASK_RECORD_DAMAGED"
        assert terminal["finished_at"]
        assert terminal["worktree_disposition_reason"] == "task_record_damaged"
        assert worker._identity(terminal["provider_pgid"]) is None
    assert damaged
    assert reaped == []
    assert signal.getsignal(signal.SIGTERM) is previous_term
    assert signal.getsignal(signal.SIGINT) is previous_int


def test_failed_record_recovery_types_os_errors_and_keeps_a_removed_tree(tmp_path, monkeypatch):
    """Defect class: an OSError subclass escaping without a typed outcome, or a removed disposition overwritten."""
    record = dict(schema_version=2, task_id="probe", run_nonce="n1", status="running")
    unwritable = tmp_path / "unwritable.json"
    unwritable.mkdir()
    with pytest.raises(store.TaskRecordError, match=r"^TASK_RECORD_IO_ERROR: IsADirectoryError$"):
        store.publish_failed_record(dict(record), unwritable)
    unreadable = tmp_path / "unreadable.json"
    unreadable.write_text("{")
    real_open = store.os.open

    def denied(path, *args, **kwargs):
        if Path(path) == unreadable:
            raise PermissionError("test denial")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(store.os, "open", denied)
    with pytest.raises(store.TaskRecordError, match=r"^TASK_RECORD_IO_ERROR: PermissionError$"):
        store.publish_failed_record(dict(record), unreadable)
    monkeypatch.undo()
    assert unreadable.read_text() == "{"
    reaped = tmp_path / "probe.json"
    reaped.write_text('{"schema_version":2,')
    store.publish_failed_record(dict(record, worktree_disposition="removed", worktree_disposition_reason="merged"), reaped)
    terminal = json.loads(reaped.read_text())
    assert (terminal["status"], terminal["error"]) == ("crashed", "TASK_RECORD_DAMAGED")
    assert (terminal["worktree_disposition"], terminal["worktree_disposition_reason"]) == ("removed", "merged")


REPLY = '{"verdict": "REQUEST_CHANGES", "findings": [{"id": "F1"}]}\n'


def _review_of_takeover(tmp_path, monkeypatch, *, review_branch="codex/inherited", review_pr=None):
    """A running takeover author (publish branch unlike its worktree branch) and its done review at its head."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.delenv(worker.write_boundary.BROKER_ENV, raising=False)
    (tmp_path / "tasks").mkdir()
    tree = tmp_path / "author-tree"
    tree.mkdir()
    run_git(tree, "init", "-b", "codex/author")
    run_git(tree, "-c", "user.email=s@example.invalid", "-c", "user.name=S", "commit", "--allow-empty", "-m", "head")
    head = run_git(tree, "rev-parse", "HEAD")
    common = dict(schema_version=2, repository_id="org/repo")
    for task_id, record in {
        "author": dict(status="running", run_nonce="p1", worktree_branch="codex/author",
                       publish_branch="codex/inherited", worktree_path=str(tree)),
        "stranger": dict(status="running", run_nonce="s1", worktree_branch="codex/inherited",
                         worktree_path=str(tree)),
        "author-review": dict(status="done", run_nonce="r1", parent_task_id="author", mode="read-only",
                              review_branch=review_branch, pinned_head=head, pr=review_pr,
                              result_file=str(tmp_path / "tasks/author-review.result"),
                              result_sha256=hashlib.sha256(REPLY.encode()).hexdigest()),
    }.items():
        (tmp_path / "tasks" / f"{task_id}.json").write_text(json.dumps(dict(common, task_id=task_id, **record)))
    (tmp_path / "tasks/author-review.result").write_text(REPLY)
    return tree


@pytest.mark.parametrize("review_branch", ["codex/inherited", "codex/author"])
def test_takeover_author_reads_its_own_exact_head_review_reply(tmp_path, monkeypatch, review_branch):
    """Defect: a takeover worker is refused its sealed reply when the review is on its new branch."""
    _review_of_takeover(tmp_path, monkeypatch, review_branch=review_branch)
    monkeypatch.setenv(ownership.TASK_ID_ENV, "author")
    record, code = worker.wait("author-review", "r1", reply=True)
    assert (code, record.get("result"), record.get("result_unavailable")) == (0, REPLY, None)
    # Without --reply the output stays an exact copy of the record (saved wait output, task_record_store).
    assert worker.wait("author-review", "r1")[0] == json.loads((tmp_path / "tasks/author-review.json").read_text())


def test_takeover_author_gets_no_review_reply_for_another_branch(tmp_path, monkeypatch):
    """A matching head cannot authorize a reply on a branch outside the parent's recorded branches."""
    _review_of_takeover(tmp_path, monkeypatch, review_branch="codex/other")
    monkeypatch.setenv(ownership.TASK_ID_ENV, "author")
    record, _code = worker.wait("author-review", "r1", reply=True)
    assert ("result" in record, record["result_unavailable"]) == (False, "review_not_of_parent_branch")


def test_unrelated_worker_gets_no_review_reply(tmp_path, monkeypatch):
    """Control: a running task that did not dispatch the review is refused its reply, even on the same branch."""
    _review_of_takeover(tmp_path, monkeypatch)
    monkeypatch.setenv(ownership.TASK_ID_ENV, "stranger")
    record, _code = worker.wait("author-review", "r1", reply=True)
    assert ("result" in record, record["result_unavailable"]) == (False, "caller_not_parent")


def test_stale_nonce_or_moved_head_gets_no_review_reply(tmp_path, monkeypatch):
    """Control: the parent's wait under another run's nonce, or after its head moved, is refused the reply."""
    tree = _review_of_takeover(tmp_path, monkeypatch)
    monkeypatch.setenv(ownership.TASK_ID_ENV, "author")
    with pytest.raises(ValueError, match="run nonce mismatch"):
        worker.wait("author-review", "stale", reply=True)
    run_git(tree, "-c", "user.email=s@example.invalid", "-c", "user.name=S", "commit", "--allow-empty", "-m", "fix")
    record, _code = worker.wait("author-review", "r1", reply=True)
    assert ("result" in record, record["result_unavailable"]) == (False, "head_moved")


def _bound_attempt_of(tmp_path, monkeypatch, reply: bytes) -> None:
    """A running worker and its done bound review attempt, admitted with no branch, PR or pinned head (#1812)."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.delenv(worker.write_boundary.BROKER_ENV, raising=False)
    (tmp_path / "tasks").mkdir()
    common = dict(schema_version=2, repository_id="org/repo")
    for task_id, record in {
        "worker": dict(status="running", run_nonce="p1", worktree_branch="codex/worker"),
        "stranger": dict(status="running", run_nonce="s1", worktree_branch="codex/worker"),
        "worker-plan-a1": dict(status="done", run_nonce="r1", parent_task_id="worker", mode="read-only",
                               review_attempt=dict(review_id="plan-a1", attempt_id="a1", manifest_sha256="0" * 64),
                               result_sha256=hashlib.sha256(reply).hexdigest()),
    }.items():
        (tmp_path / "tasks" / f"{task_id}.json").write_text(json.dumps(dict(common, task_id=task_id, **record)))
    (tmp_path / "tasks/worker-plan-a1.result").write_bytes(reply)


def test_running_parent_reads_its_bound_attempt_reply(tmp_path, monkeypatch):
    """Defect class: a bound attempt's own running parent refused its sealed reply (not_a_done_review, #1812)."""
    reply = b'{"verdict": "APPROVE"}\r\n'
    _bound_attempt_of(tmp_path, monkeypatch, reply)
    monkeypatch.setenv(ownership.TASK_ID_ENV, "worker")
    record, code = worker.wait("worker-plan-a1", "r1", reply=True)
    assert (code, record.get("result_unavailable")) == (0, None)
    assert hashlib.sha256(record["result"].encode()).hexdigest() == record["result_sha256"]


def test_non_parent_gets_no_bound_attempt_reply(tmp_path, monkeypatch):
    """Control (#1812): a running task in the same repository that did not dispatch the attempt is refused."""
    _bound_attempt_of(tmp_path, monkeypatch, b'{"verdict": "APPROVE"}\n')
    monkeypatch.setenv(ownership.TASK_ID_ENV, "stranger")
    record, _code = worker.wait("worker-plan-a1", "r1", reply=True)
    assert ("result" in record, record["result_unavailable"]) == (False, "caller_not_parent")


def test_unborn_head_with_revision_named_path_gets_no_review_reply(tmp_path, monkeypatch):
    """Defect: an unborn HEAD with a path named HEAD^{commit} is reported as a moved head."""
    tree = _review_of_takeover(tmp_path, monkeypatch)
    monkeypatch.setenv(ownership.TASK_ID_ENV, "author")
    run_git(tree, "update-ref", "-d", "HEAD")
    (tree / "HEAD^{commit}").touch()

    record, _code = worker.wait("author-review", "r1", reply=True)

    assert ("result" in record, record["result_unavailable"]) == (False, "parent_head_unavailable")


def _forge_pr(monkeypatch, number, branch, head, **changes):
    """The review's pull request as GitHub shows it."""
    from lu_machinery.orchestration import pr_ownership

    pr = dict(number=number, headRefName=branch, headRefOid=head, isCrossRepository=False, **changes)
    monkeypatch.setattr(pr_ownership, "_gh_pr", lambda repo, asked, **_: dict(pr))
    return pr


def _write_ownership_state(tmp_path: Path, handoffs: dict[str, dict]) -> Path:
    state_file = tmp_path / "pr_ownership" / "state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({
        "schema": 1,
        "last_tick": None,
        "episodes": {},
        "handoffs": handoffs,
        "history": [],
        "outbox": [],
        "heal_attempts": {},
    }))
    return state_file


def test_running_parent_reads_replacement_pr_reply_with_accepted_ownership(tmp_path, monkeypatch, capsys):
    """Defect class: PR branch replacement denies the running owner's sealed review reply."""
    tree = _review_of_takeover(tmp_path, monkeypatch, review_branch="codex/replacement", review_pr=1277)
    _forge_pr(monkeypatch, 1277, "codex/replacement", run_git(tree, "rev-parse", "HEAD"))
    monkeypatch.setenv(ownership.TASK_ID_ENV, "author")
    argv = ["wait", "author-review", "--run-nonce", "r1", "--reply"]

    assert cli.main(argv) == 0
    refused = json.loads(capsys.readouterr().out)
    assert ("result" in refused, refused["result_unavailable"]) == (False, "review_not_of_parent_branch")

    _write_ownership_state(tmp_path, {"org/repo#1277": {
        "successor": "author",
        "predecessor": None,
        "accepted_at": "2026-11-23T15:00:00+00:00",
        "head": run_git(tree, "rev-parse", "HEAD"),
        "custody": [],
        "rerun_allowance": "unspent",
    }})
    assert cli.main(argv) == 0
    record = json.loads(capsys.readouterr().out)
    assert (record.get("result"), record.get("result_unavailable")) == (REPLY, None)


@pytest.mark.parametrize(("field", "value", "expected"), [
    (None, None, None),
    ("parent_run_nonce", "earlier-run", "review_not_of_parent_branch"),
    ("headRefOid", "c" * 40, "head_moved"),
    ("headRefName", "codex/another", "review_not_of_parent_branch"),
])
def test_a_run_reads_the_review_it_ordered_on_its_second_branch(tmp_path, monkeypatch, field, value, expected):
    """Defect class (#3414): a task that finished a PR on a second branch cannot read its own completed review."""
    tree = _review_of_takeover(tmp_path, monkeypatch, review_branch="codex/second", review_pr=3411)
    pr = _forge_pr(monkeypatch, 3411, "codex/second", run_git(tree, "rev-parse", "HEAD"))
    path = tmp_path / "tasks/author-review.json"
    review = {**json.loads(path.read_text()), "parent_run_nonce": "p1"}
    if field in pr:
        _forge_pr(monkeypatch, 3411, pr["headRefName"], pr["headRefOid"])
        monkeypatch.setattr("lu_machinery.orchestration.pr_ownership._gh_pr", lambda repo, number, **_: {**pr, field: value})
    elif field:
        review[field] = value
    path.write_text(json.dumps(review))
    monkeypatch.setenv(ownership.TASK_ID_ENV, "author")
    record, _code = worker.wait("author-review", "r1", reply=True)
    assert (record.get("result"), record.get("result_unavailable")) == (None if expected else REPLY, expected)


def _review_with_pr_successor(
    tmp_path,
    monkeypatch,
    *,
    parent_status="timeout",
    archive_parent=False,
    review_pr=1277,
    review_branch="release/start-0.1.63",
    review_repo="org/repo",
    successor_status="running",
    successor_repo="org/repo",
    successor_publish_branch="release/start-0.1.63",
    successor_worktree_branch="codex/successor",
    write_handoff=True,
    handoff_repo="org/repo",
    handoff_pr=1277,
    handoff_entry=None,
):
    """A settled (or active) parent's PR review and a running takeover successor at its head."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.delenv(worker.write_boundary.BROKER_ENV, raising=False)
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    tree = tmp_path / "successor-tree"
    tree.mkdir()
    run_git(tree, "init", "-b", successor_worktree_branch)
    run_git(tree, "-c", "user.email=s@example.invalid", "-c", "user.name=S", "commit", "--allow-empty", "-m", "head")
    head = run_git(tree, "rev-parse", "HEAD")

    parent_record = {
        "schema_version": 2,
        "task_id": "parent",
        "status": parent_status,
        "run_nonce": "p1",
        "repository_id": review_repo,
        "worktree_branch": "codex/parent",
        "worktree_path": str(tmp_path / "parent-tree"),
    }
    parent_dir = tasks / "archive" if archive_parent else tasks
    parent_dir.mkdir(exist_ok=True)
    (parent_dir / "parent.json").write_text(json.dumps(parent_record))

    successor_record: dict = {
        "schema_version": 2,
        "task_id": "successor",
        "status": successor_status,
        "run_nonce": "s1",
        "repository_id": successor_repo,
        "worktree_branch": successor_worktree_branch,
        "worktree_path": str(tree),
    }
    if successor_publish_branch is not None:
        successor_record["publish_branch"] = successor_publish_branch
    (tasks / "successor.json").write_text(json.dumps(successor_record))

    review_record: dict = {
        "schema_version": 2,
        "task_id": "pr-review",
        "status": "done",
        "run_nonce": "r1",
        "parent_task_id": "parent",
        "mode": "read-only",
        "repository_id": review_repo,
        "review_branch": review_branch,
        "pinned_head": head,
        "result_file": str(tasks / "pr-review.result"),
        "result_sha256": hashlib.sha256(REPLY.encode()).hexdigest(),
    }
    if review_pr is not None:
        review_record["pr"] = review_pr
    (tasks / "pr-review.json").write_text(json.dumps(review_record))
    (tasks / "pr-review.result").write_text(REPLY)

    if write_handoff:
        entry = handoff_entry if handoff_entry is not None else {
            "successor": "successor",
            "predecessor": None,
            "accepted_at": "2026-11-23T15:00:00+00:00",
            "head": head,
            "custody": [],
            "rerun_allowance": "unspent",
        }
        _write_ownership_state(tmp_path, {f"{handoff_repo.casefold()}#{handoff_pr}": entry})
    _forge_pr(monkeypatch, review_pr, "release/start-0.1.63", head)
    return tree, head


@pytest.mark.parametrize(("parent_status", "archive_parent", "successor_repo"), [
    ("running", False, "org/repo"),
    ("timeout", False, "org/repo"),
    ("done", True, "Org/Repo"),
    ("no_deliverable", False, "org/repo"),
])
def test_pr_successor_reads_exact_head_review_reply(
    tmp_path, monkeypatch, parent_status, archive_parent, successor_repo
):
    """Defect class: the PR's owner in main's ledger is refused the open review that the old holder ordered."""
    _review_with_pr_successor(
        tmp_path, monkeypatch, parent_status=parent_status, archive_parent=archive_parent,
        successor_repo=successor_repo,
    )
    monkeypatch.setenv(ownership.TASK_ID_ENV, "successor")

    record, code = worker.wait("pr-review", "r1", reply=True)
    assert (code, record.get("result"), record.get("result_unavailable")) == (0, REPLY, None)
    # Without --reply the output stays an exact copy of the record.
    assert worker.wait("pr-review", "r1")[0] == json.loads((tmp_path / "tasks/pr-review.json").read_text())

    # Digest verification still applies on the successor path.
    (tmp_path / "tasks/pr-review.result").write_text("tampered\n")
    tampered, _code = worker.wait("pr-review", "r1", reply=True)
    assert "result" not in tampered
    assert tampered["result_unavailable"].startswith("result_unreadable: terminal_result_digest_mismatch")


@pytest.mark.parametrize("case", [
    "no_state",
    "other_pr",
    "other_repo",
    "other_successor",
    "decision_custody",
    "keeper_custody",
    "review_without_pr",
    "review_bool_pr",
])
def test_pr_successor_without_accepted_ownership_gets_no_review_reply(tmp_path, monkeypatch, case):
    """Control: a caller without accepted task ownership of the review's PR stays refused."""
    from lu_machinery.orchestration import pr_ownership

    kwargs: dict = {}
    if case == "no_state":
        kwargs["write_handoff"] = False
    elif case == "other_pr":
        kwargs["handoff_pr"] = 9999
    elif case == "other_repo":
        kwargs["handoff_repo"] = "org/other"
    elif case == "other_successor":
        kwargs["handoff_entry"] = {
            "successor": "someone-else",
            "predecessor": None,
            "accepted_at": "2026-11-23T15:00:00+00:00",
            "head": HEAD,
            "custody": [],
            "rerun_allowance": "unspent",
        }
    elif case == "decision_custody":
        kwargs["handoff_entry"] = {
            "successor": "successor",
            "predecessor": None,
            "accepted_at": "2026-11-23T15:00:00+00:00",
            "head": HEAD,
            "custody": [],
            "rerun_allowance": "unspent",
            "reason": "held for decision",
            "decision_owner": "successor",
            "pr_state": "OPEN",
        }
    elif case == "keeper_custody":
        digest = pr_ownership._keeper_custody_digest(
            repository="org/repo", pr=1277, base="main", head=HEAD, worker_task="parent",
            worker_nonce="p1", review_classification="trivial", verdict_receipt=None,
        )
        kwargs["handoff_entry"] = {
            "successor": pr_ownership.SENDER,
            "predecessor": "parent",
            "accepted_at": "2026-11-23T15:00:00+00:00",
            "acknowledged_at": "2026-11-23T15:00:00+00:00",
            "custody": list(pr_ownership.KEEPER_CUSTODY_COVERS),
            "custody_mode": "keeper",
            "keeper_state": "active",
            "repository": "org/repo",
            "pr": 1277,
            "base": "main",
            "head": HEAD,
            "worker_task": "parent",
            "worker_nonce": "p1",
            "review_classification": "trivial",
            "verdict_receipt": None,
            "custody_sha256": digest,
            "rerun_allowance": "unspent",
        }
    elif case == "review_without_pr":
        kwargs["review_pr"] = None
    elif case == "review_bool_pr":
        kwargs["review_pr"] = True
    _review_with_pr_successor(tmp_path, monkeypatch, **kwargs)
    monkeypatch.setenv(ownership.TASK_ID_ENV, pr_ownership.SENDER if case == "keeper_custody" else "successor")

    record, _code = worker.wait("pr-review", "r1", reply=True)
    assert ("result" in record, record["result_unavailable"]) == (False, "caller_not_parent")


def test_corrupt_ownership_state_fails_closed_for_pr_successor(tmp_path, monkeypatch):
    """Defect class: unreadable or malformed ownership state must fail closed with a typed reason."""
    _review_with_pr_successor(tmp_path, monkeypatch, write_handoff=False)
    state_file = tmp_path / "pr_ownership" / "state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text("{corrupt")
    monkeypatch.setenv(ownership.TASK_ID_ENV, "successor")

    record, _code = worker.wait("pr-review", "r1", reply=True)
    assert ("result" in record, record["result_unavailable"]) == (False, "ownership_state_unavailable")


def test_pr_successor_refused_on_moved_head_branch_mismatch_or_bad_caller(tmp_path, monkeypatch):
    """Control: successor reply requires the PR's live head to be the reviewed one, and the review's run nonce."""
    _review_with_pr_successor(tmp_path, monkeypatch)
    monkeypatch.setenv(ownership.TASK_ID_ENV, "successor")

    # Omitted nonce refuses.
    no_nonce, _code = worker.wait("pr-review", None, reply=True)
    assert ("result" in no_nonce, no_nonce["result_unavailable"]) == (False, "run_nonce_required")

    # Wrong nonce raises before reply.
    with pytest.raises(ValueError, match="run nonce mismatch"):
        worker.wait("pr-review", "stale", reply=True)

    # Head moved refuses.
    _forge_pr(monkeypatch, 1277, "release/start-0.1.63", "c" * 40)
    moved, _code = worker.wait("pr-review", "r1", reply=True)
    assert ("result" in moved, moved["result_unavailable"]) == (False, "head_moved")

    # An unreadable pull request refuses.
    def unreadable(*_args, **_kwargs):
        raise OSError("forge away")

    monkeypatch.setattr("lu_machinery.orchestration.pr_ownership._gh_pr", unreadable)
    unread, _code = worker.wait("pr-review", "r1", reply=True)
    assert ("result" in unread, unread["result_unavailable"]) == (False, "successor_head_unavailable")


@pytest.mark.parametrize(("kwargs", "expected"), [
    ({"review_branch": "codex/another"}, "review_not_of_successor_branch"),
    ({"successor_repo": "org/other"}, "review_not_of_successor_branch"),
    ({"successor_status": "done"}, "successor_not_running"),
])
def test_pr_successor_refused_on_branch_repo_or_settled_caller(tmp_path, monkeypatch, kwargs, expected):
    """Control: the review must be of the PR's head branch, in the successor's repository, while the successor runs."""
    _review_with_pr_successor(tmp_path, monkeypatch, **kwargs)
    monkeypatch.setenv(ownership.TASK_ID_ENV, "successor")

    record, _code = worker.wait("pr-review", "r1", reply=True)
    assert ("result" in record, record["result_unavailable"]) == (False, expected)


def test_pr_successor_refused_when_its_own_record_is_missing(tmp_path, monkeypatch):
    """Control: a successor without a task record fails closed with a typed reason."""
    _review_with_pr_successor(tmp_path, monkeypatch)
    monkeypatch.setenv(ownership.TASK_ID_ENV, "successor")
    (tmp_path / "tasks/successor.json").unlink()
    missing_successor, _code = worker.wait("pr-review", "r1", reply=True)
    assert ("result" in missing_successor, missing_successor["result_unavailable"]) == (
        False, "successor_record_unavailable"
    )


def test_review_record_repository_fields_can_straddle_transfer(monkeypatch):
    """A historical repository_id and current repository field are consistent for one fleet row."""
    moved = transferred_catalog(monkeypatch)
    assert worker._record_repo_id({
        "repository_id": moved.github, "repository": moved.alternate_github,
    }) == moved.github


def test_review_ownership_finds_historical_acceptance_by_current_slug(tmp_path, monkeypatch):
    """The review's current slug must find the ledger key stored under the old slug."""
    moved = transferred_catalog(monkeypatch)
    _review_with_pr_successor(tmp_path, monkeypatch, handoff_repo=moved.github)

    assert worker._review_pr_ownership_refusal(
        {"pr": 1277}, moved.alternate_github, "successor", not_owner="caller_not_parent",
    ) is None


def test_running_author_reads_exact_head_review_reply_across_transfer(tmp_path, monkeypatch):
    """A running author's review can name the current slug while the author record names the old slug."""
    moved = transferred_catalog(monkeypatch)
    _review_of_takeover(tmp_path, monkeypatch)
    record_path = tmp_path / "tasks" / "author-review.json"
    review = json.loads(record_path.read_text())
    record_path.write_text(json.dumps({**review, "repository_id": moved.alternate_github}))
    monkeypatch.setenv(ownership.TASK_ID_ENV, "author")

    record, code = worker.wait("author-review", "r1", reply=True)
    assert (code, record.get("result"), record.get("result_unavailable")) == (0, REPLY, None)


def test_pr_successor_reads_exact_head_review_reply_across_transfer(tmp_path, monkeypatch):
    """An accepted successor on the current slug can read the original exact-head review."""
    moved = transferred_catalog(monkeypatch)
    _review_with_pr_successor(
        tmp_path, monkeypatch, review_repo=moved.github, handoff_repo=moved.github,
        successor_repo=moved.alternate_github,
    )
    monkeypatch.setenv(ownership.TASK_ID_ENV, "successor")

    record, code = worker.wait("pr-review", "r1", reply=True)
    assert (code, record.get("result"), record.get("result_unavailable")) == (0, REPLY, None)


def test_review_reply_slug_readers_reject_kelvin_sign_lookalikes(tmp_path, monkeypatch):
    """Defect class: non-ASCII Kelvin-sign (U+212A) look-alike slugs fold into real repository IDs."""
    real_slug = "learn-ukrainian/machinery"
    kelvin_slug = "learn-u\u212arainian/machinery"

    # _record_repo_id rejects non-ASCII repository_id or repository before casefold.
    assert worker._record_repo_id({"repository_id": kelvin_slug, "repository": real_slug}) is None
    assert worker._record_repo_id({"repository_id": real_slug, "repository": kelvin_slug}) is None
    assert worker._record_repo_id({"repository_id": kelvin_slug}) is None
    assert worker._record_repo_id({"repository_id": real_slug, "repository": "Learn-Ukrainian/Machinery"}) == real_slug

    # _review_pr_ownership_refusal rejects non-ASCII repo_id and non-ASCII PR digits in handoff keys.
    _review_with_pr_successor(
        tmp_path,
        monkeypatch,
        review_repo=real_slug,
        handoff_repo=real_slug,
        successor_repo=kelvin_slug,
    )
    assert worker._review_pr_ownership_refusal(
        {"pr": 1277}, kelvin_slug, "successor", not_owner="caller_not_parent",
    ) == "caller_not_parent"
    assert worker._review_pr_ownership_refusal(
        {"pr": 1277}, "Learn-Ukrainian/Machinery", "successor", not_owner="caller_not_parent",
    ) is None
    _write_ownership_state(tmp_path, {
        f"{real_slug}#1277": {
            "successor": "successor",
            "predecessor": None,
            "accepted_at": "2026-11-23T15:00:00+00:00",
            "head": "a" * 40,
            "custody": [],
            "rerun_allowance": "unspent",
        },
        f"{real_slug}#٤٢": {
            "successor": "successor",
            "predecessor": None,
            "accepted_at": "2026-11-23T15:00:00+00:00",
            "head": "a" * 40,
            "custody": [],
            "rerun_allowance": "unspent",
        },
    })
    assert worker._review_pr_ownership_refusal(
        {"pr": 42}, real_slug, "successor", not_owner="caller_not_parent",
    ) == "caller_not_parent"

    # End-to-end wait(..., reply=True) refuses a successor whose repository_id uses a Kelvin sign.
    monkeypatch.setenv(ownership.TASK_ID_ENV, "successor")
    record, _code = worker.wait("pr-review", "r1", reply=True)
    assert ("result" in record, record["result_unavailable"]) == (False, "review_not_of_successor_branch")

    # Direct running-parent path also refuses matching non-ASCII repository_id or conflicting repository claims.
    tasks = tmp_path / "tasks"
    parent_rec = json.loads((tasks / "parent.json").read_text())
    review_rec = json.loads((tasks / "pr-review.json").read_text())
    parent_rec.update(status="running", worktree_path=str(tmp_path / "successor-tree"),
                      worktree_branch=review_rec["review_branch"], repository_id=kelvin_slug)
    review_rec.update(repository_id=kelvin_slug)
    (tasks / "parent.json").write_text(json.dumps(parent_rec))
    (tasks / "pr-review.json").write_text(json.dumps(review_rec))
    monkeypatch.setenv(ownership.TASK_ID_ENV, "parent")
    direct_kelvin, _code = worker.wait("pr-review", "r1", reply=True)
    assert ("result" in direct_kelvin, direct_kelvin["result_unavailable"]) == (False, "review_not_of_parent_branch")
    parent_rec.update(repository_id=real_slug, repository="learn-ukrainian/other")
    review_rec.update(repository_id=real_slug)
    (tasks / "parent.json").write_text(json.dumps(parent_rec))
    (tasks / "pr-review.json").write_text(json.dumps(review_rec))
    direct_conflict, _code = worker.wait("pr-review", "r1", reply=True)
    assert ("result" in direct_conflict, direct_conflict["result_unavailable"]) == (False, "review_not_of_parent_branch")


@pytest.mark.parametrize(
    ("fields", "path"),
    [
        ({"hard_timeout": float("nan")}, '["hard_timeout"]'),
        ({"usage": {"cost_usd": [1.0, float("inf")]}}, '["usage", "cost_usd", 1]'),
        ({"options": {float("-inf"): "x"}}, '["options", "-inf"]'),
    ],
)
def test_task_record_write_refuses_non_finite_numbers_and_names_the_field(tmp_path, fields, path):
    """Defect class (#1440): a task record is written with NaN or Infinity, which strict JSON readers refuse,
    or settlement of such a record (provider ``usage``) publishes no terminal failure."""
    target = tmp_path / "worker.json"
    record = {"task_id": "worker", "run_nonce": "nonce", "status": "failed"}
    store.replace(dict(record), target)
    before = target.read_bytes()
    with pytest.raises(store.TaskRecordError) as refused:
        store.replace({**record, **fields}, target)
    assert refused.value.code == f"TASK_RECORD_NON_FINITE: {path}"
    assert target.read_bytes() == before
    # Settlement's fallback publishes the terminal failure with the field cleared and named.
    store.publish_failed_record({**record, **fields, "status": "running"}, target)
    published = json.loads(target.read_text())
    assert (published["status"], published["error"], published[next(iter(fields))]) == (
        "crashed", f"TASK_RECORD_NON_FINITE: {path}", None)
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["worker.json", "worker.json.lock"]


def test_oversized_terminal_record_publishes_bounded_failure(tmp_path, monkeypatch):
    """An oversized settlement leaves the run without a readable terminal failure."""
    monkeypatch.setenv("LU_TASK_RECORD_MAX_BYTES", "640")
    target = tmp_path / "worker.json"
    record = {"task_id": "worker", "run_nonce": "nonce", "status": "running"}
    store.replace(record, target)
    before = target.read_bytes()
    monkeypatch.setenv("LU_TASK_RECORD_MAX_BYTES", str(len(before) - 1))
    with pytest.raises(store.TaskRecordTooLarge):
        store.replace(record, target)
    assert target.read_bytes() == before

    monkeypatch.setenv("LU_TASK_RECORD_MAX_BYTES", "640")
    terminal = {**record, "status": "done", "usage": {"rows": ["é" * 100]}, "note": "a" * 300}
    with pytest.raises(store.TaskRecordError) as refused:
        store.replace(terminal, target, require_existing=True)
    assert refused.value.code == 'TASK_RECORD_TOO_LARGE: ["usage"]'
    assert target.read_bytes() == before

    store.publish_failed_record(terminal, target)

    published = json.loads(target.read_bytes())
    assert published["status"] == "crashed"
    assert published["error"] == 'TASK_RECORD_TOO_LARGE: ["usage"]'
    assert published["usage"] is None
    assert published["note"] == "a" * 300
    assert published["run_nonce"] == "nonce"
    assert published["worktree_disposition_reason"] == "task_record_damaged"
    assert len(target.read_bytes()) <= 640


@pytest.mark.parametrize(
    ("flag", "value"),
    [("hard-timeout", "nan"), ("hard-timeout", "inf"), ("hard-timeout", "-inf"), ("hard-timeout", "1e400"),
     ("max-tokens", "inf"), ("max-budget-usd", "nan")],
)
def test_dispatch_refuses_a_non_finite_numeric_option_at_parse_time(flag, value, capsys):
    """Defect class (#1440): ``--hard-timeout nan`` or ``inf`` reaches the task record as a non-finite number."""
    argv = ["dispatch", "--agent", "codex", "--model", "m", "--prompt", "p"]
    parsed = cli.build_parser().parse_args([*argv, "--hard-timeout=7200.5", "--max-tokens=100", "--max-budget-usd=abc"])
    assert (parsed.hard_timeout, parsed.max_tokens, parsed.max_budget_usd) == (7200.5, "100", "abc")
    with pytest.raises(SystemExit) as exited:
        cli.build_parser().parse_args([*argv, f"--{flag}={value}"])
    assert exited.value.code == 2
    assert f"--{flag}: must be a finite number" in capsys.readouterr().err
    if flag == "max-budget-usd":  # the orchestrator wrapper parses the same flag before it dispatches
        from lu_machinery.orchestration import orchestrator_control

        with pytest.raises(SystemExit) as exited:
            orchestrator_control.build_parser().parse_args(["dispatch", "--task-id", "t", f"--{flag}={value}"])
        assert exited.value.code == 2
        assert f"--{flag}: must be a finite number" in capsys.readouterr().err


pytestmark = pytest.mark.usefixtures("configured_roots")


@pytest.mark.parametrize("case", ["captured", "read-failed", "no-remote", "read-only"])
def test_write_records_store_start_refs_or_none_and_never_guess(monkeypatch, case):
    """Defect class: a write record without proof of the remote's branch tips at task start reaching settlement
    with something that looks like that proof, so another branch's commits get credited (#1615, AC-09, AC-12).
    Approved by claude-cto for issue #1615."""
    from lu_machinery.dispatcher import git

    tips = ["a" * 40, "b" * 40]
    calls = []

    def read(task_id, remote):
        calls.append((task_id, remote))
        if case == "read-failed":
            raise ValueError("remote branch advertisement is malformed")
        return list(tips)

    monkeypatch.setattr(git, "task_start_remote_refs", read)
    record = {"task_id": "writer", "mode": "read-only" if case == "read-only" else "workspace-write",
              "worktree_remote_url": None if case == "no-remote" else "https://github.com/org/repo.git"}
    store.capture_task_start_remote_refs(record)
    expected = {"captured": tips, "read-failed": None, "no-remote": None}
    if case == "read-only":
        assert "task_start_remote_refs" not in record and not calls
    else:
        assert record["task_start_remote_refs"] == expected[case]
        assert calls == ([] if case == "no-remote" else [("writer", "https://github.com/org/repo.git")])


@pytest.mark.parametrize("damage", ["empty", "unreadable"])
def test_worktrees_listing_refuses_an_empty_or_unreadable_store(tmp_path, monkeypatch, capsys, damage):
    """Defect class: an empty (wrongly bound) or unreadable task store lists every tree as having no task
    record, instead of failing (#2210)."""
    from lu_machinery.dispatcher import git
    from lu_machinery.orchestration import worktree_claims

    primary, tasks = tmp_path / "primary", tmp_path / "tasks"
    tasks.mkdir()
    if damage == "unreadable":
        (tasks / "writer.json").write_text("{not json")
    monkeypatch.setattr(store, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(git, "resolve_repo", lambda _key: (primary, None))
    monkeypatch.setattr(worktree_claims, "repository_registration",
                        lambda _root: (primary, {primary, primary / ".worktrees/dispatch/claude/writer"}))

    assert cli.main(["worktrees"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert ("holds no task record" if damage == "empty" else "task store unreadable") in captured.err


ORCHESTRATOR_PR_REPO = "org/repo"
ORCHESTRATOR_PR_BRANCH = "codex/child"


@pytest.fixture
def orchestrator_turn_reply(tmp_path, monkeypatch, capsys):
    from lu_machinery.orchestration import pr_ownership

    tasks = tmp_path / "tasks"
    tasks.mkdir()
    archive = tasks / "archive"
    archive.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv(ownership.TASK_ID_ENV, "lead")
    monkeypatch.delenv(worker.write_boundary.BROKER_ENV, raising=False)
    parent = dict(status="running", run_nonce="turn-nonce", orchestrator={"stream": "epic:15"})
    child = dict(status="running", run_nonce="child-nonce", mode="workspace-write", publish_branch=ORCHESTRATOR_PR_BRANCH,
                 worktree_branch="codex/child-worktree", parent_task_id="lead", parent_run_nonce="turn-nonce")
    review = dict(status="done", run_nonce="review-nonce", mode="read-only", pr=42, review_branch=ORCHESTRATOR_PR_BRANCH,
                  pinned_head=HEAD, parent_task_id="lead", parent_run_nonce="turn-nonce",
                  result_sha256=hashlib.sha256(REPLY.encode()).hexdigest())
    pr = dict(number=42, headRefName=ORCHESTRATOR_PR_BRANCH, headRefOid=HEAD, isCrossRepository=False)
    (tasks / "review.result").write_text(REPLY, encoding="utf-8")

    def wait(case):
        case(parent, child, review, pr, tasks)
        records: dict[str, dict] = {"lead": parent, "child": child, "review": review}
        for task_id, fields in records.items():
            path = (archive if fields["status"] == "done" and task_id == "child" else tasks) / f"{task_id}.json"
            record = {"schema_version": 2, "task_id": task_id, "repository_id": ORCHESTRATOR_PR_REPO, **fields}
            path.write_text(json.dumps(record), encoding="utf-8")

        def gh_pr(repo, number, *, fields):
            assert (repo, number) == (ORCHESTRATOR_PR_REPO, 42)
            return pr

        monkeypatch.setattr(pr_ownership, "_gh_pr", gh_pr)
        assert cli.main(["wait", "review", "--run-nonce", "review-nonce", "--reply"]) == 0
        return json.loads(capsys.readouterr().out)

    return wait


@pytest.mark.parametrize("child_changes", [
    {"status": "running"}, {"status": "done"}, {"parent_task_id": "another-lead"}, {"parent_run_nonce": "previous-turn"},
])
def test_branchless_orchestrator_reads_the_review_it_ordered(orchestrator_turn_reply, child_changes):
    """Defect #2566, #3414: a lead is refused the sealed reply of its own review for lack of a PR checkout or authorship."""
    result = orchestrator_turn_reply(lambda parent, child, review, pr, tasks: child.update(child_changes))
    assert (result.get("result"), result.get("result_unavailable")) == (REPLY, None)


def test_branchless_orchestrator_reads_review_reply_under_accepted_custody(orchestrator_turn_reply):
    """Defect #2566: a lead with accepted PR custody is refused its own sealed review reply."""
    from lu_machinery.orchestration import pr_ownership

    def custody(parent, child, review, pr, tasks):
        child["parent_task_id"] = "another-lead"
        _write_ownership_state(tasks.parent, {
            f"{ORCHESTRATOR_PR_REPO}#42": {
                "successor": "lead", "predecessor": "child", "head": HEAD,
                "accepted_at": "2026-12-12T02:00:00+00:00", "custody": list(pr_ownership.CUSTODY_COVERS),
            },
        })

    result = orchestrator_turn_reply(custody)
    assert (result.get("result"), result.get("result_unavailable")) == (REPLY, None)


@pytest.mark.parametrize(("subject", "field", "value", "refusal"), [
    ("lead", "repository_id", "org/other", "review_not_of_parent_branch"),
    ("lead", "status", "done", "parent_not_running"),
    ("lead", "settling_at", "2026-12-12T02:05:00+00:00", "parent_not_running"),
    ("review", "parent_run_nonce", "previous-turn", "review_not_of_parent_branch"),
    ("review", "pr", None, "review_not_of_parent_branch"),
    ("pr", "isCrossRepository", True, "review_not_of_parent_branch"),
    ("pr", "headRefOid", "b" * 40, "head_moved"),
    ("review", "result_sha256", "0" * 64, "result_unreadable"),
    ("review", "result_sha256", None, "result_unreadable"),
])
def test_orchestrator_reply_refuses_an_unproven_run_pr_or_review(orchestrator_turn_reply, subject, field, value, refusal):
    """Defect class: the lead receives a reply without live turn, run, head or seal evidence."""
    def change(parent, child, review, pr, tasks):
        selected = {"lead": parent, "child": child, "review": review, "pr": pr}[subject]
        if value is None:
            del selected[field]
        else:
            selected[field] = value

    result = orchestrator_turn_reply(change)
    assert "result" not in result
    assert result["result_unavailable"].split(":", 1)[0] == refusal


def test_relayed_dispatch_idempotency_ledger_persists_in_artifacts_and_reconciles_crashes(tmp_path, monkeypatch):
    """Defect class: coordinator relayed-dispatch idempotency either writes a stray top-level *.json
    that breaks strict task admission scans, duplicates a child after a mid-launch drop, leaks cap
    slots on abort, or silently accepts a conflicting payload under the same idempotency key."""
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path))
    parent_id, parent_nonce = "turn-coord-1", "a" * 32
    parent = {
        "schema_version": 2, "task_id": parent_id, "run_nonce": parent_nonce,
        "status": "running", "mode": "workspace-write", "orchestrator": {"stream": "epic:11254"},
    }
    (tmp_path / f"{parent_id}.json").write_text(json.dumps(parent), encoding="utf-8")
    fp1 = hashlib.sha256(b"req-1").hexdigest()
    fp2 = hashlib.sha256(b"req-2").hexdigest()

    # Reserve key-1, commit it, and verify strict admission scans stay completely clean.
    res1 = store.reserve_relayed_dispatch(parent_id, parent_nonce, "key-1", fp1, cap=2, live_child_count=0)
    assert res1["outcome"] == "reserved"
    child1_id, child1_nonce = res1["task_id"], "1" * 32
    store.commit_relayed_dispatch(parent_id, parent_nonce, "key-1", child1_id, child1_nonce)
    assert (tmp_path / f"{parent_id}.artifacts" / f"coordinator-dispatches-{parent_nonce}.json").is_file()
    assert [r["task_id"] for r in store.list_tasks(include_archive=True, strict=True)] == [parent_id]

    # Exact replay returns the committed child handle even when live_child_count == cap.
    replay = store.reserve_relayed_dispatch(parent_id, parent_nonce, "key-1", fp1, cap=2, live_child_count=2)
    assert replay == {"outcome": "replay", "task_id": child1_id, "run_nonce": child1_nonce, "idempotency_key": "key-1"}

    # Same key with different request fingerprint refuses cleanly.
    with pytest.raises(ValueError, match="relay_idempotency_conflict"):
        store.reserve_relayed_dispatch(parent_id, parent_nonce, "key-1", fp2, cap=2, live_child_count=0)

    # Mid-launch drop: reservation stays pending, child record already landed on disk -> retry promotes it.
    res2 = store.reserve_relayed_dispatch(parent_id, parent_nonce, "key-2", fp2, cap=2, live_child_count=1)
    assert res2["outcome"] == "reserved"
    child2_id, child2_nonce = res2["task_id"], "2" * 32
    child2 = {
        "schema_version": 2, "task_id": child2_id, "run_nonce": child2_nonce, "status": "running",
        "parent_task_id": parent_id, "parent_run_nonce": parent_nonce,
    }
    (tmp_path / f"{child2_id}.json").write_text(json.dumps(child2), encoding="utf-8")
    reconciled = store.reserve_relayed_dispatch(parent_id, parent_nonce, "key-2", fp2, cap=2, live_child_count=2)
    assert reconciled == {"outcome": "replay", "task_id": child2_id, "run_nonce": child2_nonce, "idempotency_key": "key-2"}

    # Cap enforcement refuses a new key at cap without modifying the ledger.
    fp3 = hashlib.sha256(b"req-3").hexdigest()
    with pytest.raises(store.RefusalError) as caught:
        store.reserve_relayed_dispatch(parent_id, parent_nonce, "key-3", fp3, cap=2, live_child_count=2)
    assert caught.value.refusal_reason is store.RefusalReason.TURN_CHILD_CAP

    # Pending reservation that fails before child creation releases its slot on abort.
    res3 = store.reserve_relayed_dispatch(parent_id, parent_nonce, "key-3", fp3, cap=3, live_child_count=2)
    with store.track_relayed_dispatch(parent_id, parent_nonce, "key-3"):
        assert store.count_pending_relayed_dispatches(parent_id, parent_nonce) == 1
        in_flight = store.reserve_relayed_dispatch(parent_id, parent_nonce, "key-3", fp3, cap=3, live_child_count=2)
        assert in_flight["outcome"] == "in_progress"
    assert store.abort_relayed_dispatch(parent_id, parent_nonce, "key-3", res3["task_id"]) is None
    assert store.count_pending_relayed_dispatches(parent_id, parent_nonce) == 0


@pytest.fixture
def aged_store(tmp_path, monkeypatch):
    """A task store holding files from before a run: ``begin()`` starts one, and every later write is newer."""
    root = tmp_path / "tasks"
    (root / "archive").mkdir(parents=True)
    monkeypatch.setattr(store, "tasks_dir", lambda: root)
    monkeypatch.setattr(store, "_RUN_CUTOFF_MARGIN_S", 0.0)

    def write(name, **fields):
        path = root / name
        path.write_text(json.dumps({"schema_version": 2, "task_id": path.stem, "run_nonce": "c" * 32,
                                    "status": "running", **fields}))
        return path

    def begin(name="turn.json", **fields):
        run = {"schema_version": 2, "task_id": "turn", "run_nonce": "a" * 32, "status": "running",
               "started_at": store.now(), **fields}
        # A file's time comes from a coarser clock than the run's: go on once that clock has passed the start.
        started = store.parse_utc_timestamp(run["started_at"]).timestamp()
        while write(name, **run).stat().st_ctime < started:
            pass
        return run

    return SimpleNamespace(root=root, write=write, begin=begin)


def test_list_warm_index_skips_payload_and_date_parse_for_old_records(aged_store, monkeypatch, capsys):
    """An indexed listing must not decode every old date or reopen unchanged terminal records."""
    monkeypatch.setattr(task_record_store, "_TASK_INDEX_MIN_FILES", 1)
    old = "2024-01-01T00:00:00Z"
    recent = store.now()
    for name, end in (("old", old), ("recent", recent)):
        path = aged_store.write(name + ".json", status="done", finished_at=end, model="m", server="s")
        os.utime(path, (1, 1))
    assert cli.main(["list"]) == 0
    expected = json.loads(capsys.readouterr().out)
    assert [(r["task_id"], r["model"], r["server"]) for r in expected] == [("recent", "m", "s")]

    # Simulate the original v1 store. Its dates are sufficient to upgrade
    # history but the in-window row needs model and server from its payload.
    index = task_record_store._task_index_path(aged_store.root, is_archive=False)
    lines = index.read_text().splitlines()
    index.write_text("".join("\t".join(line.split("\t")[:16]) + "\n" for line in lines))
    read = task_record_store._read_regular_with_stat

    def recent_only(path, *args):
        assert path.name == "recent.json"
        return read(path, *args)

    monkeypatch.setattr(task_record_store, "_read_regular_with_stat", recent_only)
    assert cli.main(["list"]) == 0
    assert json.loads(capsys.readouterr().out) == expected

    def unexpected(*args, **kwargs):
        pytest.fail("warm listing reparsed history or reopened a settled payload")

    monkeypatch.setattr(task_record_store, "_read_regular_with_stat", unexpected)
    monkeypatch.setattr(store, "parse_utc_timestamp", unexpected)
    monkeypatch.setattr(task_record_store, "parse_utc_timestamp", unexpected)
    monkeypatch.setattr(task_record_store, "_decode_task_index_rest", unexpected)
    assert cli.main(["list"]) == 0
    assert json.loads(capsys.readouterr().out) == expected


def test_list_invalidates_cached_projection_on_damage_repair_or_removal(aged_store, monkeypatch, capsys):
    """Same-size in-place damage or a leftover reply must not keep an ended task visible."""
    monkeypatch.setattr(task_record_store, "_TASK_INDEX_MIN_FILES", 1)

    def models():
        assert cli.main(["list"]) == 0
        return [r["model"] for r in json.loads(capsys.readouterr().out, parse_constant=pytest.fail)]

    path = aged_store.write("task.json", status="done", model="one", finished_at=store.now())
    os.utime(path, (1, 1))
    assert models() == ["one"]
    saved = path.read_bytes()
    path.write_bytes(b"!" * len(saved))
    os.utime(path, (1, 1))
    assert models() == []
    path.write_bytes(saved.replace(b'"one"', b'"two"'))
    os.utime(path, (1, 1))
    assert models() == ["two"]
    path.with_suffix(".result").write_text("ended")
    path.unlink()
    assert models() == []


def test_list_projects_recent_and_live_tasks_without_reopening_indexed_history(aged_store, monkeypatch, capsys):
    """Old payloads dominate list even when the index proves their age, or the window drops a long-running task."""
    monkeypatch.setattr(task_record_store, "_TASK_INDEX_MIN_FILES", 1)
    now = datetime.now(UTC)
    old = (now - timedelta(days=2)).isoformat()
    recent = (now - timedelta(hours=23)).isoformat()
    history = aged_store.write("history.json", status="done", started_at=old, finished_at=old)
    os.utime(history, (1, 1))
    aged_store.write("live.json", started_at=old, model="m", agent="codex", server="peer", prompt="private")
    aged_store.write("finished.json", status="failed", started_at=old, finished_at=recent, model=float("inf"))
    aged_store.write("legacy.json", schema_version=1, status="done", started_at=old)
    aged_store.write("archive/earlier.json", status="done", started_at=old, finished_at=old)

    def listed(*args):
        assert cli.main(["list", *args]) == 0
        return json.loads(capsys.readouterr().out, parse_constant=pytest.fail)

    assert listed() == [
        dict(task_id="finished", status="failed", agent=None, model=None, server=None,
             started_at=old, finished_at=recent),
        dict(task_id="live", status="running", agent="codex", model="m", server="peer",
             started_at=old, finished_at=None),
    ]
    assert [r["task_id"] for r in listed("--full", "--all")] == ["finished", "history", "legacy", "live", "earlier"]
    assert listed("--full", "--status", "running")[0]["prompt"] == "private"
    read = task_record_store.read_task_record_bytes_with_stat

    def check_read(path, **kwargs):
        assert path != history
        return read(path, **kwargs)

    monkeypatch.setattr(task_record_store, "read_task_record_bytes_with_stat", check_read)
    assert [r["task_id"] for r in listed()] == ["finished", "live"]


def test_list_recovers_replaced_spawn_before_filtering_despite_damaged_neighbors(aged_store, monkeypatch, capsys):
    """A stale terminal index hides a replacement, or a malformed file prevents active recovery and strict JSON."""
    tasks = aged_store.root
    monkeypatch.setattr(task_record_store, "_TASK_INDEX_MIN_FILES", 1)

    def listed(*args):
        assert cli.main(["list", *args]) == 0
        return json.loads(capsys.readouterr().out, parse_constant=pytest.fail)

    old = "2024-01-01T00:00:00Z"
    path = aged_store.write("past.json", status="done", started_at=old, finished_at=old)
    os.utime(path, (1, 1))
    assert listed() == []
    replacement = tasks / "new"
    replacement.write_text(json.dumps(dict(schema_version=2, task_id=path.stem, status="spawning",
                                          started_at=old, run_nonce="b" * 32, pid=None)))
    os.utime(replacement, (1, 1))
    replacement.replace(path)
    (tasks / "broken.json").write_text('{"task_id":')
    (tasks / "foreign.json").write_text('{"schema_version":2,"task_id":"other","status":"running"}')
    aged_store.write("bad-status.json", status=["running"])
    rows = listed("--status", "crashed")
    assert [(r["task_id"], r["status"]) for r in rows] == [("past", "crashed")]
    assert json.loads(path.read_text())["returncode_reason"] == "spawn_process_missing"
    assert listed("--status", "spawning") == []


CHILD = {"parent_task_id": "turn", "parent_run_nonce": "a" * 32}


def test_settlement_readers_do_not_open_records_older_than_the_run(aged_store, tmp_path, monkeypatch):
    """Defect class: a settling supervisor reads the whole task history (#3474: 46 of them stopped a server)."""
    tree = tmp_path / "tree"
    tree.mkdir()
    old = {aged_store.write(f"old-{index}.json", worktree_path=str(tree)).name for index in range(3)}
    old.add(aged_store.write("archive/old-archived.json").name)
    (aged_store.root / "old-damaged.json").write_text("{")
    old.add("old-damaged.json")
    moved = aged_store.write("old-moved.json")
    turn = aged_store.begin(worktree_path=str(tree))
    aged_store.write("child.json", worktree_path=str(tree), **CHILD)
    os.link(moved, aged_store.root / "archive" / moved.name)  # the archiver's move, which renews ctime
    moved.unlink()
    old.add(moved.name)
    opened, real_open = [], os.open

    def spy(path, *args, **kwargs):
        opened.append(Path(os.fspath(path)).name if not isinstance(path, int) else path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy)
    monkeypatch.setattr(worker_leftovers.ProcFsReader, "cgroup_procs", lambda _self, _cgroup: [2**22 + 1])
    readers = {
        "children": lambda: worker._scan_turn_children(turn)["live"] == ["child"],
        "running": lambda: worker._running_children(turn) == ["child"],
        "borrowed": lambda: worker._borrowed(turn) is True,
        "cgroup": lambda: worker._cgroup_holds_other_active_task(turn, "/scope") is False,
        "note": lambda: store._handoff_ref_reuse_refusal(turn, "epic:1", {"note"}) is None,
        "claims": lambda: "claimed by active task child" in worktree_claims.active_worktree_claim_refusal(
            tree, tasks_dir=aged_store.root, repo_root=tmp_path, owner_task_id="turn", not_before=store.run_cutoff(turn)),
        "preservation": lambda: [path.name for path, _ in ignored_task_output.matching_worktree_records(
            tree, aged_store.root, repo_root=tmp_path, not_before=store.run_cutoff(turn))] == ["child.json", "turn.json"],
    }
    for name, answers in readers.items():
        opened.clear()
        assert answers(), name
        assert "child.json" in opened and not old & set(opened), name


@pytest.mark.parametrize("arrival", ["written", "rewritten", "archived", "moved_in", "linked", "misnamed"])
def test_damaged_file_that_arrived_during_the_turn_still_blocks_done(aged_store, tmp_path, arrival):
    """Defect class: the age check hides a damaged or misnamed file that could be this turn's live child."""
    path = aged_store.root / "suspect.json"
    label = "suspect.json"
    target = tmp_path / "target.json"
    target.write_text("{}")
    outside = tmp_path / "outside.json"
    outside.write_text("{")
    if arrival == "rewritten":
        path.write_text("{")
    if arrival == "linked":  # the link itself is older than the turn; what it names is not
        path.symlink_to(target)
    turn = aged_store.begin()
    if arrival in ("written", "rewritten", "archived"):
        path.write_text('{"parent_task_id": "turn"')
        if arrival == "archived":  # the archiver's move: link, then unlink
            label = f"archive/{path.name}"
            os.link(path, aged_store.root / label)
            path.unlink()
    elif arrival == "moved_in":  # it keeps the old time of its last write
        outside.rename(path)
    elif arrival == "linked":
        target.write_text(json.dumps({"schema_version": 2, "task_id": "suspect", **CHILD}))
    else:
        aged_store.write("suspect.json", task_id="another-child", **CHILD)
    scan = worker._scan_turn_children(turn)
    assert scan["unreadable"] == [label]
    assert worker._child_state_refusal(scan) is not None


def test_damaged_claim_written_during_the_run_still_keeps_its_tree(aged_store, tmp_path):
    """Defect class: the age check lets a tree go while a damaged record from this run's lifetime names it."""
    tree = tmp_path / "tree"
    tree.mkdir()
    turn = aged_store.begin(worktree_path=str(tree))
    (aged_store.root / "borrower.json").write_text(f'{{"worktree_path": "{tree}", "status": "running"')
    cutoff = store.run_cutoff(turn)
    assert "unreadable" in worktree_claims.active_worktree_claim_refusal(
        tree, tasks_dir=aged_store.root, repo_root=tmp_path, owner_task_id="turn", not_before=cutoff)
    with pytest.raises(ValueError, match="unreadable"):
        ignored_task_output.matching_worktree_records(tree, aged_store.root, repo_root=tmp_path, not_before=cutoff)


@pytest.mark.parametrize("name", ["adopted.json", "archive/adopted.json", "renamed.json"])
def test_adopted_child_older_than_its_new_turn_is_still_found(aged_store, name):
    """Defect class: a successor loses a live child it took over, or a copy that contradicts it, for being older."""
    (aged_store.root / "old-damaged.json").write_text("{")
    child = aged_store.begin(name, task_id="adopted", run_nonce="c" * 32,
                             parent_task_id="earlier-turn", parent_run_nonce="b" * 32)
    aged_store.write("copy.json", **child)  # identical until the child's record moves on
    turn = aged_store.begin(**{lineage.ADOPTED_CHILDREN_KEY: [{"task_id": "adopted", "run_nonce": "c" * 32}]})
    aged_store.write(name, **child, last_output="later")
    scan = worker._scan_turn_children(turn)
    if name == "renamed.json":  # its start is unknown, so every older file is read, and the damaged one refuses
        assert scan["unreadable"] == ["copy.json", "old-damaged.json", name]
    else:
        assert scan["live"] == ["adopted"] and scan["unreadable"] == ["copy.json"]


@pytest.mark.parametrize("started_at", [None, "yesterday", "2999-01-01T00:00:00+00:00"])
def test_run_without_a_usable_start_time_reads_every_record(aged_store, started_at):
    """Defect class: a missing, malformed or future start time makes the age check skip a live child."""
    aged_store.write("child.json", **CHILD)
    turn = {**aged_store.begin(), "started_at": started_at}
    assert worker._scan_turn_children(turn)["live"] == ["child"]
    assert worker._running_children(turn) == ["child"]


def test_child_count_of_a_turn_reads_older_records_only_when_its_start_is_unknown(aged_store):
    """Defect class: a turn's dispatch reads the whole history, or skips a file that could be its live child."""
    (aged_store.root / "old-damaged.json").write_text("{")
    turn = aged_store.begin()
    aged_store.write("child.json", **CHILD)

    def count(nonce=turn["run_nonce"]):
        return dispatch_admission.count_turn_children(aged_store.root, "turn", nonce)

    assert count() == 1
    with pytest.raises(ValueError, match="old-damaged"):  # any run of this task id may be the parent
        count(nonce=None)
    (aged_store.root / "turn.json").unlink()
    with pytest.raises(ValueError, match="old-damaged"):
        count()


@pytest.mark.parametrize("reader", [
    "child_count", "live_turns", "lease_holder", "lease_release", "review_attempt", "control_inbox", "seat_work"])
def test_reader_of_the_whole_store_does_not_hold_every_record(aged_store, reader):
    """Defect class: a dispatch keeps every parsed record in memory (#3474: 1.7 GB with 30,000 records)."""
    size, records = 200_000, 50
    for index in range(records):
        aged_store.write(f"old-{index}.json", status="done", started_at=store.now(), last_output="x" * size,
                         parent_task_id="turn")
    read = {
        "child_count": lambda: dispatch_admission.count_turn_children(aged_store.root, "turn") == 0,
        "live_turns": lambda: dispatch_admission._verified_live_orchestrators(
            aged_store.root, pid_alive=None, record_liveness=None, now=datetime.now(UTC)) == (),
        "lease_holder": lambda: host_admission._held_turn_lease_note("epic:1", lease_digest="0" * 64) is None,
        "lease_release": lambda: host_admission._release_cleared_predecessor("epic:1", "lease_digest=" + "0" * 64) is False,
        "review_attempt": lambda: store.check_review_attempt({"review_id": "review", "attempt_id": "1"}) is None,
        "control_inbox": lambda: [state["task_id"] for state in orchestrator_control.discover_task_states(
            aged_store.root, limit=2)] == ["old-49", "old-48"],
        "seat_work": lambda: context_guard.seat_work_reader(
            aged_store.root, print)() == context_guard.SeatWork(live=0),
    }[reader]
    assert read()  # its imports are not what is measured
    tracemalloc.start()
    try:
        assert read()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < size * records / 4


_KUBEDOJO_REPO = "kube-dojo/kube-dojo.github.io"
_KUBEDOJO_LESSON_PATHS = (
    "src/content/docs/prerequisites/git-deep-dive/module-2-advanced-merging.md",
    "docs/citation-seeds/prerequisites-git-deep-dive-module-2-advanced-merging.json",
    "docs/content-upgrade/page-reviews.json",
    "docs/content-upgrade/reviews/2027-01-01-git-deep-dive-module-2-correction-editorial.md",
    "scripts/labs/proofs/gdd-2-advanced-merging.json",
)


def _record_kubedojo_setup(monkeypatch, tmp_path, synthetic_opsec, *, repository=_KUBEDOJO_REPO,
                           changed_paths=_KUBEDOJO_LESSON_PATHS, author_task_id="kd-writer-1",
                           reviewer_task_id="kd-reviewer-2", model="gemini-4-neon-high", family="google",
                           extra_comments=()):
    import dataclasses

    from lu_machinery.orchestration.fleet_repos import FleetRepo
    from tests.opsec_fixtures import synthetic_rules
    from tests.review.record_support import APPROVAL_REPLY, BRANCH, SHA, facts_for, setup_record, write_task

    (synthetic_opsec / "rules.json").write_text(json.dumps(synthetic_rules(
        rule="3-absolute-path", level=3, pattern=r"(?<![<\w:])/[A-Za-z][^\s`'\"<>),;\]}|*]*",
    )))

    tasks, comments, _calls = setup_record(monkeypatch, tmp_path)
    comments.extend(extra_comments)
    catalog = {
        **recorder.load_fleet_repos(),
        "kube-dojo": FleetRepo("kube-dojo", _KUBEDOJO_REPO, "kube-dojo", "public-product"),
        "machinery": FleetRepo("machinery", "agentic-machinery/machinery", "machinery", "public-infra"),
    }
    monkeypatch.setattr(recorder, "load_fleet_repos", lambda: catalog)
    monkeypatch.setattr(recorder, "_pr_files_and_tier", lambda *_a, **_k: ([{"filename": p} for p in changed_paths], "medium"))
    statuses: list[dict[str, object]] = []
    monkeypatch.setattr(recorder, "post_commit_status", lambda **kwargs: statuses.append(kwargs))

    facts = dataclasses.replace(
        facts_for({family}, changed_paths=changed_paths),
        repository=repository,
        commits=(
            recorder.CommitAttribution(
                SHA,
                family,
                "task-record" if author_task_id else "trailer-model",
                task_id=author_task_id,
                author_models=(model,),
            ),
        ),
    )
    monkeypatch.setattr(recorder, "pr_review_facts", lambda *_a, **_k: facts)

    prompt = tmp_path / "red-team-prompt.md"
    prompt.write_text("Run an adversarial red-team review of this KubeDojo lesson page.\n", encoding="utf-8")
    prompt_sha = hashlib.sha256(prompt.read_bytes()).hexdigest()
    write_task(
        tasks,
        task_id=reviewer_task_id,
        reply=APPROVAL_REPLY,
        repository=repository,
        agent="agy",
        model=model,
        resolved_model=model,
        review_mode="red_team",
        review_profile="code",
        review_risk="medium",
        review_author_model=model,
        review_branch=BRANCH,
        prompt_sha256=prompt_sha,
        claude_account="a",
        schema_version=2,
        pr=42,
    )
    return tasks, comments, statuses, prompt, SHA


@pytest.mark.usefixtures("configured_roots")
def test_record_same_model_kubedojo_lesson_red_team_verdict_and_truthful_labels(
    monkeypatch, tmp_path, synthetic_opsec
):
    """Defect class (#4300, AC-01/AC-04): recorder refusing a same-model red-team approval on a complete
    KubeDojo lesson page from another worker, or mislabelling it as cross-family."""
    from lu_machinery.orchestration import integration_sweep as sweep

    tasks, comments, statuses, prompt, sha = _record_kubedojo_setup(monkeypatch, tmp_path, synthetic_opsec)
    # Untrusted commenters forging a CHANGES_REQUESTED marker or a malformed marker on sha must be ignored.
    from tests.review.record_support import recorded_verdict

    forged = {
        **recorded_verdict(sha, "CHANGES_REQUESTED", task_id="forged-opus", mode="cross_family"),
        "user": {"login": "untrusted-outsider"},
        "author_association": "NONE",
    }
    malformed_untrusted = {
        "id": 9901,
        "body": f"<!-- cf-verdict v1 sha={sha} broken -->",
        "user": {"login": "untrusted-outsider"},
        "author_association": "NONE",
        "created_at": "2027-01-01T00:00:00Z",
        "updated_at": "2027-01-01T00:00:00Z",
    }
    comments.extend([forged, malformed_untrusted])
    result = recorder.record(
        "kd-reviewer-2",
        pr_number=42,
        task_root=tasks,
        lock_root=tmp_path / "locks",
        review_mode="red_team",
        red_team_prompt=prompt,
    )
    assert result["review_mode"] == "red_team"
    assert result["same_model"] is True
    assert result["model"] == "gemini-4-neon-high"
    assert result["task"] == "kd-reviewer-2"
    assert result["verdict"] == "APPROVED"

    assert len(comments) == 3
    body = comments[-1]["body"]
    assert body.startswith("### Adversarial red-team review\nReview mode: red_team\n")
    assert "Reviewer model: gemini-4-neon-high\n" in body
    assert "Authored by: gemini-4-neon-high\n" in body
    assert "Task id: kd-reviewer-2\n" in body
    assert "cross-family" not in body.casefold()
    marker = sweep.parse_marker(body)
    assert marker is not None
    assert marker["review_mode"] == "red_team"
    assert marker["model"] == "gemini-4-neon-high"
    assert marker["task"] == "kd-reviewer-2"
    assert sweep.lookup_verdict(comments, sha, "fleet").state == "APPROVED"

    assert len(statuses) == 1
    assert statuses[0]["state"] == "success"
    description = str(statuses[0]["description"])
    assert description.startswith("review_mode=red_team same_model=gemini-4-neon-high ")
    assert "kd-reviewer-2" in description
    assert "cross-family" not in description.casefold()


@pytest.mark.usefixtures("configured_roots")
def test_record_red_team_holds_review_budget_lock_across_in_flight_scan_and_post(
    monkeypatch, tmp_path, synthetic_opsec
):
    """Defect class (#4300, AC-05): red-team publication racing with concurrent outside-review dispatch
    because review_budget_lock was not held from require_no_outside_review_in_flight through _post_verdict."""
    import contextlib

    tasks, _comments, _statuses, prompt, _sha = _record_kubedojo_setup(monkeypatch, tmp_path, synthetic_opsec)
    events: list[str] = []
    held = [False]

    @contextlib.contextmanager
    def fake_budget_lock(repository, *, tasks_root=None):
        events.append("lock-enter")
        held[0] = True
        try:
            yield
        finally:
            held[0] = False
            events.append("lock-exit")

    real_in_flight = recorder.require_no_outside_review_in_flight
    real_post = recorder._post_verdict

    def checked_in_flight(*args, **kwargs):
        assert held[0], "review_budget_lock must be held during in-flight outside review scan"
        events.append("scan")
        return real_in_flight(*args, **kwargs)

    def checked_post(*args, **kwargs):
        assert held[0], "review_budget_lock must remain held during verdict publication"
        events.append("post")
        return real_post(*args, **kwargs)

    monkeypatch.setattr(git, "review_budget_lock", fake_budget_lock)
    monkeypatch.setattr(recorder, "require_no_outside_review_in_flight", checked_in_flight)
    monkeypatch.setattr(recorder, "_post_verdict", checked_post)

    recorder.record(
        "kd-reviewer-2",
        pr_number=42,
        task_root=tasks,
        lock_root=tmp_path / "locks",
        review_mode="red_team",
        red_team_prompt=prompt,
    )
    assert events == ["lock-enter", "scan", "post", "lock-exit"]


@pytest.mark.usefixtures("configured_roots")
@pytest.mark.parametrize(
    ("setup_overrides", "expected"),
    [
        ({"reviewer_task_id": "kd-writer-1"}, "SELF_REVIEW_DETECTED"),
        ({"author_task_id": None}, "AUTHOR_IDENTITY_UNRESOLVED"),
        ({"changed_paths": ()}, "RED_TEAM_REFUSED: reviewer model equals a branch author model"),
        (
            {"changed_paths": (*_KUBEDOJO_LESSON_PATHS, "scripts/labs/run.py")},
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
        (
            {"changed_paths": (*_KUBEDOJO_LESSON_PATHS, "src/data/daily/git-deep-dive-advanced-merging.ts")},
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
        (
            {"changed_paths": ("src/data/daily/packs.ts",)},
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
        (
            {"changed_paths": ("src/data/daily/types.ts",)},
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
        (
            {"changed_paths": ("src/content/docs/uk/prerequisites/git-deep-dive/module-2-advanced-merging.md",)},
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
        (
            {"repository": "agentic-machinery/machinery"},
            "RED_TEAM_REFUSED: reviewer model equals a branch author model",
        ),
    ],
)
def test_record_same_model_kubedojo_lesson_red_team_refuses_self_and_scope_boundaries(
    monkeypatch, tmp_path, synthetic_opsec, setup_overrides, expected
):
    """Defect class (#4300, AC-02/AC-03): recorder failing to block the writer itself, unattributed
    commits, empty diffs, mixed code paths, Ukrainian paths, or another repository."""
    tasks, comments, statuses, prompt, _sha = _record_kubedojo_setup(
        monkeypatch, tmp_path, synthetic_opsec, **setup_overrides,
    )
    reviewer_id = setup_overrides.get("reviewer_task_id", "kd-reviewer-2")
    with pytest.raises(recorder.RecordError, match=expected):
        recorder.record(
            reviewer_id,
            pr_number=42,
            task_root=tasks,
            lock_root=tmp_path / "locks",
            review_mode="red_team",
            red_team_prompt=prompt,
        )
    assert comments == []
    assert statuses == []


@pytest.mark.usefixtures("configured_roots")
def test_record_same_model_kubedojo_lesson_red_team_blocked_by_outside_rejection_and_in_flight(
    monkeypatch, tmp_path, synthetic_opsec
):
    """Defect class (#4300, AC-05): same-model red-team approval bypassing an outside-family rejection or
    an in-flight outside-family review of the same head."""
    from tests.review.record_support import SHA, recorded_verdict, write_task

    rejected = recorded_verdict(SHA, "CHANGES_REQUESTED", task_id="outside-opus", mode="cross_family")
    tasks_rej, comments_rej, statuses_rej, prompt_rej, _ = _record_kubedojo_setup(
        monkeypatch, tmp_path / "rej", synthetic_opsec, extra_comments=(rejected,),
    )
    with pytest.raises(recorder.RecordError, match="outside-family rejection exists for this head"):
        recorder.record(
            "kd-reviewer-2",
            pr_number=42,
            task_root=tasks_rej,
            lock_root=tmp_path / "rej" / "locks",
            review_mode="red_team",
            red_team_prompt=prompt_rej,
        )
    assert len(comments_rej) == 1
    assert statuses_rej == []

    tasks_live, comments_live, statuses_live, prompt_live, sha = _record_kubedojo_setup(
        monkeypatch, tmp_path / "live", synthetic_opsec,
    )
    write_task(
        tasks_live,
        task_id="outside-in-flight",
        repository=_KUBEDOJO_REPO,
        agent="claude",
        model="claude-opus-5-6",
        status="running",
        review_mode="cross_family",
        pinned_head=sha,
        pr=42,
        schema_version=2,
    )
    with pytest.raises(recorder.RecordError, match="outside-family review in flight for this head"):
        recorder.record(
            "kd-reviewer-2",
            pr_number=42,
            task_root=tasks_live,
            lock_root=tmp_path / "live" / "locks",
            review_mode="red_team",
            red_team_prompt=prompt_live,
        )
    assert comments_live == []
    assert statuses_live == []

    # Trusted malformed marker on reviewed SHA still refuses (fail closed on damaged trusted evidence).
    malformed_trusted = {
        "id": 9902,
        "body": f"<!-- cf-verdict v1 sha={SHA} broken -->",
        "user": {"login": "fleet"},
        "author_association": "OWNER",
        "created_at": "2027-01-01T00:00:00Z",
        "updated_at": "2027-01-01T00:00:00Z",
    }
    tasks_bad, comments_bad, statuses_bad, prompt_bad, _ = _record_kubedojo_setup(
        monkeypatch, tmp_path / "bad-marker", synthetic_opsec, extra_comments=(malformed_trusted,),
    )
    with pytest.raises(recorder.RecordError, match="verdict marker data unavailable"):
        recorder.record(
            "kd-reviewer-2",
            pr_number=42,
            task_root=tasks_bad,
            lock_root=tmp_path / "bad-marker" / "locks",
            review_mode="red_team",
            red_team_prompt=prompt_bad,
        )
    assert len(comments_bad) == 1
    assert statuses_bad == []

    # Same fail-closed check on the duplicate-verdict scan in cross_family mode (trusted malformed refuses, untrusted ignored).
    tasks_cf_bad, comments_cf_bad, statuses_cf_bad, _prompt_cf, _ = _record_kubedojo_setup(
        monkeypatch, tmp_path / "cf-bad-marker", synthetic_opsec, extra_comments=(malformed_trusted,),
    )
    cf_rec_path = tasks_cf_bad / "kd-reviewer-2.json"
    cf_rec = json.loads(cf_rec_path.read_text(encoding="utf-8"))
    cf_rec.update(agent="claude", model="claude-opus-5-6", resolved_model="claude-opus-5-6", review_mode="cross_family")
    cf_rec_path.write_text(json.dumps(cf_rec), encoding="utf-8")
    with pytest.raises(recorder.RecordError, match="unparseable marker on reviewed SHA"):
        recorder.record(
            "kd-reviewer-2",
            pr_number=42,
            task_root=tasks_cf_bad,
            lock_root=tmp_path / "cf-bad-marker" / "locks",
        )
    assert len(comments_cf_bad) == 1
    assert statuses_cf_bad == []

    # Finished outside review awaiting verdict publication (status=done, verdict_record.state=pending) still blocks.
    tasks_pend, comments_pend, statuses_pend, prompt_pend, sha_pend = _record_kubedojo_setup(
        monkeypatch, tmp_path / "pending-settle", synthetic_opsec,
    )
    write_task(
        tasks_pend,
        task_id="outside-settling",
        repository=_KUBEDOJO_REPO,
        agent="claude",
        model="claude-opus-5-6",
        status="done",
        review_mode="cross_family",
        pinned_head=sha_pend,
        pr=42,
        schema_version=2,
        verdict_record={"state": "pending"},
    )
    with pytest.raises(recorder.RecordError, match="outside-family review verdict pending publication for this head"):
        recorder.record(
            "kd-reviewer-2",
            pr_number=42,
            task_root=tasks_pend,
            lock_root=tmp_path / "pending-settle" / "locks",
            review_mode="red_team",
            red_team_prompt=prompt_pend,
        )
    assert comments_pend == []
    assert statuses_pend == []
    # Once the outside review's verdict settlement is no longer pending (e.g. recorded and approved), it does not block.
    settling_path = tasks_pend / "outside-settling.json"
    settling_data = json.loads(settling_path.read_text(encoding="utf-8"))
    settling_data["verdict_record"] = {"state": "recorded"}
    settling_path.write_text(json.dumps(settling_data), encoding="utf-8")
    settled_result = recorder.record(
        "kd-reviewer-2",
        pr_number=42,
        task_root=tasks_pend,
        lock_root=tmp_path / "pending-settle" / "locks",
        review_mode="red_team",
        red_team_prompt=prompt_pend,
    )
    assert settled_result["verdict"] == "APPROVED"

    # Resumed/continued sessions stay refused under the fresh-session red-team rule.
    tasks_cont, comments_cont, statuses_cont, prompt_cont, _ = _record_kubedojo_setup(
        monkeypatch, tmp_path / "cont", synthetic_opsec,
    )
    rec_path = tasks_cont / "kd-reviewer-2.json"
    rec_data = json.loads(rec_path.read_text(encoding="utf-8"))
    rec_data["continued_from"] = {"task_id": "kd-reviewer-1", "run_nonce": "a" * 32, "id": "sess-1"}
    rec_path.write_text(json.dumps(rec_data), encoding="utf-8")
    with pytest.raises(recorder.RecordError, match="requires a fresh session"):
        recorder.record(
            "kd-reviewer-2",
            pr_number=42,
            task_root=tasks_cont,
            lock_root=tmp_path / "cont" / "locks",
            review_mode="red_team",
            red_team_prompt=prompt_cont,
        )
    assert comments_cont == []
    assert statuses_cont == []


@pytest.mark.usefixtures("configured_roots")
def test_dispatcher_checks_same_model_kubedojo_lesson_red_team_admission_and_boundaries(monkeypatch, tmp_path):
    """Defect class (#4300, AC-01/AC-02/AC-03/AC-05): dispatcher checks refusing a valid same-model
    KubeDojo lesson red-team review at launch, or admitting self-review, mixed code, Ukrainian content,
    another repository, or an outside-blocked head."""
    from lu_machinery.dispatcher import checks
    from lu_machinery.dispatcher.store import RefusalError
    from tests.review.record_support import recorded_verdict

    # check_review_family allows known same-model in red_team mode (branch facts bind next) and keeps cross_family refused.
    checks.check_review_family("gemini-4-neon-high", "gemini-4-neon-high", review_mode="red_team")
    with pytest.raises(RefusalError, match="known, different"):
        checks.check_review_family("gemini-4-neon-high", "gemini-4-neon-high")
    with pytest.raises(RefusalError, match="known, different"):
        checks.check_review_family("unknown-model", "gemini-4-neon-high", review_mode="red_team")

    def build_repo(name: str, files: dict[str, str], *, trailer: str = "agy/kd-writer-1",
                   repo_slug: str = _KUBEDOJO_REPO) -> tuple[Path, str, Path]:
        root = tmp_path / name
        repo, origin, tasks = root / "repo", root / "origin.git", root / "tasks"
        repo.mkdir(parents=True)
        tasks.mkdir(parents=True)
        (tasks / "kd-writer-1.json").write_text(json.dumps({
            "task_id": "kd-writer-1",
            "agent": "agy",
            "model": "gemini-4-neon-high",
            "repository": repo_slug,
            "status": "done",
        }))
        run_git(repo, "init", "-q", "-b", "main")
        run_git(repo, "config", "user.email", "test@example.invalid")
        run_git(repo, "config", "user.name", "Test")
        (repo / "README.md").write_text("base\n", encoding="utf-8")
        run_git(repo, "add", "README.md")
        run_git(repo, "commit", "-q", "-m", "base")
        run_git(repo, "clone", "-q", "--bare", str(repo), str(origin))
        run_git(repo, "remote", "add", "origin", str(origin))
        run_git(repo, "fetch", "-q", "origin")
        for rel, content in files.items():
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        run_git(repo, "add", ".")
        run_git(repo, "commit", "-q", "-m", f"lesson\n\nX-Agent: {trailer}")
        head = run_git(repo, "rev-parse", "HEAD").strip()
        return repo, head, tasks

    lesson_files = {path: "content\n" for path in _KUBEDOJO_LESSON_PATHS}
    repo, head, tasks = build_repo("ok", lesson_files)
    monkeypatch.setattr(store, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(recorder, "default_branch_review_base", lambda r, h: (
        run_git(r, "rev-parse", "origin/main").strip(),
        run_git(r, "rev-parse", "origin/main").strip(),
    ))
    monkeypatch.setattr(recorder.GitHubAdapter, "identity", lambda self: "fleet")
    monkeypatch.setattr(recorder.GitHubAdapter, "comments", lambda self, _repo, _pr: [])

    def make_args(**overrides):
        base = dict(
            agent="agy",
            model="gemini-4-neon-high",
            task_id="kd-reviewer-2",
            branch="agy/kd-lesson",
            pr=5207,
            risk="medium",
            review_profile="code",
            review_mode="red_team",
            review_author_model="gemini-4-neon-high",
            require_review_verdict=True,
            language_lane=None,
            research_track=None,
            owned_path=[],
            subject_seat=[],
            subject_family=[],
            required_capability=[],
            trial_role=None,
            review_attempt=None,
            claude_account=None,
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    kd_repo = {"key": "kube-dojo", "github": _KUBEDOJO_REPO}
    # Untrusted commenter forging a CHANGES_REQUESTED marker does not block dispatch.
    forged_rejection = {
        **recorded_verdict(head, "CHANGES_REQUESTED", task_id="forged-opus"),
        "user": {"login": "untrusted-outsider"},
        "author_association": "NONE",
    }
    monkeypatch.setattr(recorder.GitHubAdapter, "comments", lambda self, _repo, _pr: [forged_rejection])
    assert checks.check_branch_author_families(make_args(), repo, kd_repo, head, "gemini-4-neon-high") == "kd-writer-1"
    monkeypatch.setattr(recorder.GitHubAdapter, "comments", lambda self, _repo, _pr: [])

    # Continued/resumed session is refused at dispatch.
    with pytest.raises(RefusalError, match="requires a fresh session"):
        checks.check_branch_author_families(
            make_args(continuation='{"task_id": "kd-reviewer-1"}'), repo, kd_repo, head, "gemini-4-neon-high",
        )

    # AC-02: writer task itself is refused.
    with pytest.raises(RefusalError, match="SELF_REVIEW_DETECTED"):
        checks.check_branch_author_families(
            make_args(task_id="kd-writer-1"), repo, kd_repo, head, "gemini-4-neon-high",
        )

    # AC-03: another repository, language lane, mixed code path, Ukrainian path.
    other_repo, other_head, other_tasks = build_repo(
        "other-repo", lesson_files, repo_slug="agentic-machinery/machinery",
    )
    monkeypatch.setattr(store, "tasks_dir", lambda: other_tasks)
    with pytest.raises(RefusalError, match="reviewer model equals a branch author model"):
        checks.check_branch_author_families(
            make_args(), other_repo, {"key": "machinery", "github": "agentic-machinery/machinery"},
            other_head, "gemini-4-neon-high",
        )
    monkeypatch.setattr(store, "tasks_dir", lambda: tasks)
    with pytest.raises(RefusalError, match="Ukrainian-language reviews stay cross-family"):
        checks.check_branch_author_families(
            make_args(language_lane="uk"), repo, kd_repo, head, "gemini-4-neon-high",
        )
    mixed_repo, mixed_head, mixed_tasks = build_repo("mixed", {**lesson_files, "scripts/labs/run.py": "print(1)\n"})
    monkeypatch.setattr(store, "tasks_dir", lambda: mixed_tasks)
    with pytest.raises(RefusalError, match="reviewer model equals a branch author model"):
        checks.check_branch_author_families(make_args(), mixed_repo, kd_repo, mixed_head, "gemini-4-neon-high")

    uk_repo, uk_head, uk_tasks = build_repo("uk", {"src/content/docs/uk/k8s/pods.md": "укр\n"})
    monkeypatch.setattr(store, "tasks_dir", lambda: uk_tasks)
    with pytest.raises(RefusalError, match="reviewer model equals a branch author model"):
        checks.check_branch_author_families(make_args(), uk_repo, kd_repo, uk_head, "gemini-4-neon-high")

    # AC-05: outside rejection or outside review in flight blocks launch.
    monkeypatch.setattr(store, "tasks_dir", lambda: tasks)
    monkeypatch.setattr(
        recorder.GitHubAdapter,
        "comments",
        lambda self, _repo, _pr: [recorded_verdict(head, "CHANGES_REQUESTED", task_id="outside-opus")],
    )
    with pytest.raises(RefusalError, match="outside-family rejection exists for this head"):
        checks.check_branch_author_families(make_args(), repo, kd_repo, head, "gemini-4-neon-high")

    monkeypatch.setattr(recorder.GitHubAdapter, "identity", lambda self: "fleet")
    monkeypatch.setattr(recorder.GitHubAdapter, "comments", lambda self, _repo, _pr: [])
    (tasks / "outside-live.json").write_text(json.dumps({
        "task_id": "outside-live",
        "repository": _KUBEDOJO_REPO,
        "agent": "claude",
        "model": "claude-opus-5-6",
        "status": "running",
        "review_mode": "cross_family",
        "pinned_head": head,
        "pr": 5207,
    }))
    with pytest.raises(RefusalError, match="outside-family review in flight for this head"):
        checks.check_branch_author_families(make_args(), repo, kd_repo, head, "gemini-4-neon-high")
    # check_review_budget (invoked under review_budget_lock right before launch) rechecks in-flight outside reviews.
    monkeypatch.setattr(recorder, "dispatch_budget_check", lambda *a, **k: None)
    with pytest.raises(RefusalError, match="outside-family review in flight for this head"):
        checks.check_review_budget(make_args(), kd_repo, head)
    # Finished outside review awaiting verdict publication (status=done, verdict_record.state=pending) also blocks.
    (tasks / "outside-live.json").write_text(json.dumps({
        "task_id": "outside-live",
        "repository": _KUBEDOJO_REPO,
        "agent": "claude",
        "model": "claude-opus-5-6",
        "status": "done",
        "review_mode": "cross_family",
        "pinned_head": head,
        "pr": 5207,
        "verdict_record": {"state": "pending"},
    }))
    with pytest.raises(RefusalError, match="outside-family review verdict pending publication for this head"):
        checks.check_branch_author_families(make_args(), repo, kd_repo, head, "gemini-4-neon-high")
    with pytest.raises(RefusalError, match="outside-family review verdict pending publication for this head"):
        checks.check_review_budget(make_args(), kd_repo, head)
    (tasks / "outside-live.json").write_text(json.dumps({
        "task_id": "outside-live",
        "repository": _KUBEDOJO_REPO,
        "agent": "claude",
        "model": "claude-opus-5-6",
        "status": "done",
        "review_mode": "cross_family",
        "pinned_head": head,
        "pr": 5207,
        "verdict_record": {"state": "recorded"},
    }))
    # Settlement handoff: once outside-live transitions pending -> recorded after posting CHANGES_REQUESTED,
    # check_review_budget (under review_budget_lock) checks ledger first, then refreshes PR comments and blocks.
    check_order: list[str] = []
    real_in_flight = recorder.require_no_outside_review_in_flight
    monkeypatch.setattr(
        recorder,
        "require_no_outside_review_in_flight",
        lambda *a, **k: (check_order.append("ledger"), real_in_flight(*a, **k))[1],
    )
    monkeypatch.setattr(
        recorder.GitHubAdapter,
        "comments",
        lambda self, _repo, _pr: (
            check_order.append("comments"),
            [recorded_verdict(head, "CHANGES_REQUESTED", task_id="outside-live")],
        )[1],
    )
    with pytest.raises(RefusalError, match="outside-family rejection exists for this head"):
        checks.check_review_budget(make_args(), kd_repo, head)
    assert check_order == ["ledger", "comments"]

    # When the settled outside review approved (no rejection comment), check_review_budget admits.
    monkeypatch.setattr(recorder, "require_no_outside_review_in_flight", real_in_flight)
    monkeypatch.setattr(recorder.GitHubAdapter, "comments", lambda self, _repo, _pr: [])
    checks.check_review_budget(make_args(), kd_repo, head)
    (tasks / "outside-live.json").unlink()
    checks.check_review_budget(make_args(), kd_repo, head)

    # Lesson page plus one .ts file stays refused at dispatch.
    ts_repo, ts_head, ts_tasks = build_repo(
        "lesson-plus-ts", {**lesson_files, "src/data/daily/git-deep-dive-advanced-merging.ts": "export const X = 1;\n"},
    )
    monkeypatch.setattr(store, "tasks_dir", lambda: ts_tasks)
    with pytest.raises(RefusalError, match="reviewer model equals a branch author model"):
        checks.check_branch_author_families(make_args(), ts_repo, kd_repo, ts_head, "gemini-4-neon-high")
    monkeypatch.setattr(store, "tasks_dir", lambda: tasks)

    # AC-05 (branch-only dispatch): resolves the open PR, verifies head, and blocks on recorded outside rejection.
    monkeypatch.setattr(recorder, "_open_pr_number", lambda _active, _branch: 5207)
    monkeypatch.setattr(recorder, "_pr", lambda _active, _branch, _num: {"headRefName": "agy/kd-lesson", "headRefOid": head})
    monkeypatch.setattr(
        recorder.GitHubAdapter,
        "comments",
        lambda self, _repo, _pr: [recorded_verdict(head, "CHANGES_REQUESTED", task_id="outside-opus")],
    )
    with pytest.raises(RefusalError, match="outside-family rejection exists for this head"):
        checks.check_branch_author_families(make_args(pr=None), repo, kd_repo, head, "gemini-4-neon-high")

    # AC-03 (same-family outside lesson): Opus red-teaming a Sonnet code PR in an unlisted repo stays refused.
    sonnet_repo, sonnet_head, sonnet_tasks = build_repo(
        "sonnet-code", {"lu_machinery/example.py": "x = 1\n"}, trailer="claude/claude-sonnet-5-6",
        repo_slug="agentic-machinery/machinery",
    )
    monkeypatch.setattr(store, "tasks_dir", lambda: sonnet_tasks)
    monkeypatch.setattr(recorder.GitHubAdapter, "identity", lambda self: "fleet")
    monkeypatch.setattr(recorder.GitHubAdapter, "comments", lambda self, _repo, _pr: [])
    with pytest.raises(RefusalError, match="known, different"):
        checks.check_branch_author_families(
            make_args(
                agent="claude",
                model="claude-opus-5-6",
                review_author_model="claude-sonnet-5-6",
                task_id="opus-rev",
            ),
            sonnet_repo,
            {"key": "machinery", "github": "agentic-machinery/machinery"},
            sonnet_head,
            "claude-opus-5-6",
        )
    from lu_machinery.fleet import credit_lane

    monkeypatch.setattr(credit_lane, "read_routing_budget", lambda: {"codex": "healthy", "claude": "healthy", "agy": "healthy"})
    with pytest.raises(RefusalError, match="eligible outside-family reviewer takes precedence"):
        checks.check_branch_author_families(
            make_args(
                agent="claude",
                model="claude-opus-5-6",
                review_author_model=None,
                task_id="opus-rev",
            ),
            sonnet_repo,
            {"key": "machinery", "github": "agentic-machinery/machinery"},
            sonnet_head,
            "claude-opus-5-6",
        )


_RED_TEAM_REPO = {"key": "machinery", "github": "agentic-machinery/machinery"}


def _red_team_args(**overrides):
    return SimpleNamespace(**{
        "agent": "agy", "model": "gemini-4-neon-high", "task_id": "code-reviewer", "branch": "topic", "pr": 42,
        "risk": "medium", "review_profile": "code", "review_mode": "red_team", "review_author_model": None,
        "require_review_verdict": True, "language_lane": None, "research_track": None, "owned_path": [],
        "subject_seat": [], "subject_family": [], "required_capability": [], "trial_role": None,
        "review_attempt": None, "claude_account": None, **overrides,
    })


@pytest.fixture
def red_team_admission(configured_roots, monkeypatch, tmp_path):  # noqa: F811
    """Run the dispatcher's red-team admission of ``model`` on a code PR that one other model wrote."""
    from lu_machinery.dispatcher import checks
    from lu_machinery.fleet import credit_lane
    from tests.review.record_support import OTHER, SHA, facts_for

    monkeypatch.setattr(store, "tasks_dir", lambda: tmp_path)
    monkeypatch.setattr(recorder, "default_branch_review_base", lambda *_: (OTHER, OTHER))
    monkeypatch.setattr(recorder, "refuse_excluded_only_range", lambda *_a, **_k: None)
    monkeypatch.setattr(recorder.GitHubAdapter, "identity", lambda self: "fleet")
    monkeypatch.setattr(recorder.GitHubAdapter, "comments", lambda self, _repo, _pr: [])

    def admit(model, *, author, family, healthy, refused=(), **overrides):
        facts = dataclasses.replace(
            facts_for({family}, changed_paths=("docs/example.py",)),
            repository=_RED_TEAM_REPO["github"],
            commits=(recorder.CommitAttribution(SHA, family, "task-record", task_id="code-writer", task_store_id="code-writer",
                                                  author_models=(author,)),),
        )
        monkeypatch.setattr(recorder, "collect_branch_review_facts", lambda **_: facts)
        monkeypatch.setattr(review_lineage, "pr_safety_refused_families", lambda *_a, **_k: frozenset(refused))
        routes = {route: "healthy" if route in healthy else "unhealthy" for route in ("codex", "claude", "agy", "grok", "cursor")}
        monkeypatch.setattr(credit_lane, "read_routing_budget", lambda **_: routes)
        return checks.check_branch_author_families(
            _red_team_args(model=model, **overrides), tmp_path, _RED_TEAM_REPO, SHA, model,
        )

    return admit


@pytest.mark.parametrize(
    ("agent", "model", "author", "family"),
    [
        ("agy", "gemini-4-neon-high", "gemini-4-hydrogen-medium", "google"),
        ("codex", CURRENT_SOL, "gpt-6.3-astra", "openai"),
    ],
)
def test_red_team_dispatch_sees_a_healthy_claude_reviewer_from_every_agent(
    red_team_admission, agent, model, author, family,
):
    """Defect class: a same-family review is admitted past a healthy Claude reviewer, because the review's own
    agent runs on no Claude account."""
    with pytest.raises(store.RefusalError, match="eligible outside-family reviewer takes precedence"):
        red_team_admission(model, agent=agent, author=author, family=family, healthy={agent, "claude"})
    assert red_team_admission(model, agent=agent, author=author, family=family, healthy={agent}) == "code-writer"


@pytest.mark.parametrize(
    ("healthy", "limits"),
    [
        ({"claude", "codex"}, {"refused": ("openai",)}),
        ({"claude", "agy"}, {"required_capability": ["isolation"]}),
    ],
    ids=["safety-refused", "missing-capability"],
)
def test_red_team_dispatch_ignores_an_outside_reviewer_that_cannot_review(red_team_admission, healthy, limits):
    """Defect class: an outside reviewer that dispatch itself refuses (its provider refused this PR, or it lacks a
    required capability) also blocks the same-family review, so the PR gets no review at all."""
    review = dict(agent="claude", author="claude-sonnet-5-6", family="anthropic", healthy=healthy)
    with pytest.raises(store.RefusalError, match="eligible outside-family reviewer takes precedence"):
        red_team_admission("claude-opus-5-6", **review)
    assert red_team_admission("claude-opus-5-6", **review, **limits) == "code-writer"


def test_red_team_dispatch_reads_a_padded_capability_name_as_the_capability(red_team_admission):
    """Defect class: a space around a capability name hides every outside reviewer that has the capability."""
    with pytest.raises(store.RefusalError, match="eligible outside-family reviewer takes precedence"):
        red_team_admission("claude-opus-5-6", agent="claude", author="claude-sonnet-5-6", family="anthropic",
                           healthy={"claude", "codex"}, required_capability=[" isolation "])


def test_an_edited_comment_of_an_older_head_does_not_block_a_red_team_review():
    """Defect class: one edited verdict comment blocks every later head of its PR, or a comment of the reviewed
    head without readable times counts as unedited."""
    from tests.review.record_support import OTHER, SHA, recorded_verdict

    def check(comment):
        recorder.require_no_outside_rejection([comment], SHA, login="fleet")

    old = recorded_verdict(OTHER, "CHANGES_REQUESTED", edited=True)
    damaged = {**old, "body": old["body"].replace(" verdict=", " broken=")}
    assert recorder.parse_marker(damaged["body"]) is None
    check(old)
    check(damaged)

    current = recorded_verdict(SHA, "APPROVED")
    check(current)
    for unreadable in (
        recorded_verdict(SHA, "APPROVED", edited=True),
        {key: value for key, value in current.items() if key not in {"created_at", "updated_at"}},
        {**current, "body": current["body"].replace(" verdict=", " broken=")},
        {**damaged, "body": f"Also read {SHA}.\n{damaged['body']}"},
    ):
        with pytest.raises(recorder.RecordError, match="verdict marker data unavailable"):
            check(unreadable)


def test_a_github_limit_refuses_a_review_dispatch_with_a_reason(red_team_admission, monkeypatch, capsys):
    """Defect class: GitHub's rate limit crashes the dispatcher where it reads a PR's comments or review budget."""
    from lu_machinery.common.github_client import GitHubRateLimited
    from lu_machinery.dispatcher import checks
    from tests.review.record_support import SHA

    def limited(*_args, **_kwargs):
        raise GitHubRateLimited(1_900_000_000)

    monkeypatch.setattr(recorder.GitHubAdapter, "comments", limited)
    with pytest.raises(store.RefusalError, match="github_rate_limited") as refusal:
        red_team_admission("gemini-4-neon-high", author="gemini-4-hydrogen-medium", family="google", healthy={"agy"})
    assert refusal.value.refusal_reason is store.RefusalReason.REVIEW_OUTSIDE_REVIEW

    monkeypatch.setattr(recorder, "dispatch_budget_check", limited)
    with pytest.raises(store.RefusalError, match="github_rate_limited") as refusal:
        checks.check_review_budget(_red_team_args(), _RED_TEAM_REPO, SHA)
    assert refusal.value.refusal_reason is store.RefusalReason.REVIEW_BUDGET_UNAVAILABLE

    monkeypatch.setattr(recorder, "budget_check", limited)
    checks.check_write_review_budget(_red_team_args(), _RED_TEAM_REPO, SHA)
    assert "not checked (github_rate_limited" in capsys.readouterr().err
