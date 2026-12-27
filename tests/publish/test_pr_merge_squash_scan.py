"""Recorded approval and queue-only publishing invariants."""

import json
import subprocess
from pathlib import Path

import pytest

from lu_machinery.publish import github as publisher
from lu_machinery.ci.deploy_paths import DeployPathsError

from tests.opsec_fixtures import TOKEN

pub = publisher
HEAD = "a" * 40
_ABSENT = object()
_UNVERIFIABLE_RECORDER = (
    "OPSEC: merge refused: the repository's verdict_recorder setting is unverifiable."
)


def enqueue_transport(writes, *, state="CLEAN", draft=False, priority=False, head=HEAD, queued=False, outcome="queued",
                      queue=True, number=1, subject="Safe change", body="Safe change description", hold_fields=None):
    """Stub GitHub reads, recording every write including legacy merge commands.

    ``outcome`` is what a successful enqueue leaves on GitHub: ``queued``, ``armed``
    (auto-merge armed instead of a queue entry) or ``absent`` (neither).
    """
    after = {"isInMergeQueue": queued, "autoMergeRequest": None}

    def send(args, **_kwargs):
        pull = {
            "id": "PR_node", "number": number, "isDraft": draft, "headRefOid": head,
            "mergeStateStatus": state, "isCrossRepository": False, "baseRefName": "main",
            "labels": [{"name": "merge-priority"}] if priority else [], **after,
            "isMergeQueueEnabled": queue, "viewerMergeHeadlineText": subject,
            "viewerMergeBodyText": body,
            "statusCheckRollup": [{"__typename": "CheckRun", "name": "CI Gate", "workflowName": "CI", "status": "COMPLETED", "conclusion": "SUCCESS"}],
        }
        if args[:3] == ["gh", "pr", "view"]:
            value = pull
        elif args[:3] == ["gh", "pr", "checks"]:
            value = [{"name": "CI Gate", "bucket": "pass", "workflow": "CI"}]
        elif args[:5] == ["gh", "api", "--method", "POST", "graphql"]:
            payload = json.loads(Path(args[args.index("--input") + 1]).read_text())
            if payload["query"].startswith("mutation"):
                writes.append(payload)
                after["isInMergeQueue"] = outcome == "queued"
                after["autoMergeRequest"] = {"enabledAt": "2026-11-10T00:00:00Z"} if outcome == "armed" else None
                value = {"data": {"enqueuePullRequest": {"mergeQueueEntry": {"position": 1}}}}
            else:
                if "viewerMergeHeadlineText" in payload["query"]:
                    labels = pull["labels"]
                    pull.update(title="Change", labels={
                        "nodes": labels, "totalCount": len(labels), "pageInfo": {"hasNextPage": False},
                    })
                    pull.update(hold_fields or {})
                value = {"data": {"repository": {"pullRequest": pull}}}
        elif args[:4] == ["gh", "api", "--method", "GET"]:
            value = {"login": "fleet"} if args[4].startswith("user") else [[]]
        elif args[:3] == ["gh", "pr", "merge"] and "--body-file" in args:
            writes.append({"argv": args, "body": Path(args[args.index("--body-file") + 1]).read_text()})
            value = {}
        else:
            writes.append({"argv": args})
            value = {}
        return subprocess.CompletedProcess(args, 0, json.dumps(value), "")

    return send


@pytest.fixture
def queue_publisher(monkeypatch, synthetic_opsec):
    monkeypatch.setattr(publisher.gate, "catalog", lambda: {"public": {"github": "unit/public", "default": True}})
    monkeypatch.delenv("AGENT_NO_MERGE", raising=False)
    # Review qualification is tested separately. Keep the actual readiness and transport here.
    monkeypatch.setattr(publisher, "_refuse_incomplete_seats", lambda *args: None)


@pytest.mark.parametrize("priority", [False, True], ids=["plain", "jump"])
@pytest.mark.parametrize("state,draft,reason", [
    ("BLOCKED", False, "BLOCKED"), ("DIRTY", False, "DIRTY"),
    ("BEHIND", False, "BEHIND"), ("UNSTABLE", False, "UNSTABLE"),
    ("UNKNOWN", False, "UNKNOWN"), (None, False, "unverifiable"),
    ("CLEAN", True, "DRAFT"),
])
def test_non_ready_pr_cannot_arm_auto_merge(queue_publisher, capsys, priority, state, draft, reason):
    writes = []
    assert publisher.main(
        ["pr-merge", "--repo", "unit/public", "--number", "1", "--match-head", HEAD],
        runner=enqueue_transport(writes, state=state, draft=draft, priority=priority),
    ) == 2
    assert reason in capsys.readouterr().err
    assert writes == []


@pytest.mark.parametrize("queue", [True, False])
@pytest.mark.parametrize("fields,code", [
    ({"labels": {"nodes": [{"name": "HoLd"}], "totalCount": 1, "pageInfo": {"hasNextPage": False}}}, "PR_ON_HOLD"),
    ({"title": "Work [needs operator go]"}, "PR_ON_HOLD"),
    ({"title": None}, "PR_HOLD_UNKNOWN"),
    ({"labels": None}, "PR_HOLD_UNKNOWN"),
    ({"labels": {"nodes": []}}, "PR_HOLD_UNKNOWN"),
    ({"labels": {"nodes": [], "totalCount": 1, "pageInfo": {"hasNextPage": False}}}, "PR_HOLD_UNKNOWN"),
    ({"labels": {"nodes": [], "totalCount": 0, "pageInfo": {"hasNextPage": True}}}, "PR_HOLD_UNKNOWN"),
    ({"labels": {"nodes": [None], "totalCount": 1, "pageInfo": {"hasNextPage": False}}}, "PR_HOLD_UNKNOWN"),
])
def test_held_or_unreadable_pr_cannot_land_with_explicit_squash_text(queue_publisher, capsys, queue, fields, code):
    """A hold added after green checks must block both squash and enqueue even with caller-supplied text."""
    writes = []
    result = publisher.main(
        ["pr-merge", "--repo", "unit/public", "--number", "1", "--match-head", HEAD,
         "--subject", "Clean", "--body", "Clean"],
        runner=enqueue_transport(writes, queue=queue, hold_fields=fields),
    )
    assert writes == []
    assert result == 2 and code in capsys.readouterr().err


@pytest.mark.parametrize("jump", [False, True])
@pytest.mark.parametrize("state", ["CLEAN", "HAS_HOOKS"])
def test_ready_pr_enqueues_exact_head_without_gh_merge(queue_publisher, monkeypatch, jump, state):
    from lu_machinery.orchestration import integration_sweep

    monkeypatch.setattr(integration_sweep, "priority_jump", lambda *args: jump)
    writes = []
    assert publisher.main(
        ["pr-merge", "--repo", "unit/public", "--number", "1", "--match-head", HEAD],
        runner=enqueue_transport(writes, state=state, priority=jump),
    ) == 0
    assert len(writes) == 1
    assert "enqueuePullRequest" in writes[0]["query"]
    assert "expectedHeadOid:$head" in writes[0]["query"]
    assert f"jump:{str(jump).lower()}" in writes[0]["query"]
    assert writes[0]["variables"] == {"id": "PR_node", "head": HEAD}


@pytest.mark.parametrize("outcome,disarmed", [("armed", True), ("absent", False)])
def test_enqueue_without_a_queue_entry_fails_and_never_leaves_auto_merge_armed(
    queue_publisher, capsys, outcome, disarmed,
):
    """A requirement GitHub enforces but the guard cannot see (C-5079): exit 0 must mean queued."""
    writes = []
    assert publisher.main(
        ["pr-merge", "--repo", "unit/public", "--number", "1", "--match-head", HEAD],
        runner=enqueue_transport(writes, outcome=outcome),
    ) == 2
    assert "a merge requirement is unmet" in capsys.readouterr().err
    assert "enqueuePullRequest" in writes[0]["query"]
    assert writes[1:] == ([{"argv": ["gh", "pr", "merge", "1", "--repo", "unit/public", "--disable-auto"]}]
                          if disarmed else [])


def test_moved_head_refuses_enqueue(queue_publisher, capsys):
    writes = []
    assert publisher.main(
        ["pr-merge", "--repo", "unit/public", "--number", "1", "--match-head", HEAD],
        runner=enqueue_transport(writes, head="b" * 40),
    ) == 2
    assert "reviewed head changed" in capsys.readouterr().err
    assert writes == []


def test_queue_turned_on_after_a_no_queue_gate_check_refuses_the_enqueue(queue_publisher, capsys):
    """Mode-mismatch class: a caller that checked the no-queue gate never enqueues."""
    writes = []
    assert publisher.main(
        ["pr-merge", "--repo", "unit/public", "--number", "1", "--match-head", HEAD, "--expect-queue", "false"],
        runner=enqueue_transport(writes, queue=True),
    ) == 2
    assert "QUEUE_MODE_CHANGED" in capsys.readouterr().err
    assert writes == []


def test_queue_turned_off_after_a_queue_gate_check_refuses_the_direct_merge(queue_publisher, capsys):
    """Mode-mismatch class: a caller that checked the merge-queue gate never squash-merges directly."""
    writes = []
    assert publisher.main(
        ["pr-merge", "--repo", "unit/public", "--number", "1", "--match-head", HEAD, "--expect-queue", "true"],
        runner=enqueue_transport(writes, queue=False),
    ) == 2
    assert "QUEUE_MODE_CHANGED" in capsys.readouterr().err
    assert writes == []


def test_already_queued_head_does_not_enqueue_twice(queue_publisher):
    writes = []
    assert publisher.main(
        ["pr-merge", "--repo", "unit/public", "--number", "1", "--match-head", HEAD],
        runner=enqueue_transport(writes, queued=True),
    ) == 0
    assert writes == []



def _cto_safe_mode(monkeypatch, tmp_path, body):
    """This process is the CTO seat; the safe-mode file holds ``body`` (``None``: absent)."""
    from lu_machinery import config

    path = tmp_path / "cto-seat" / "safe-mode.json"
    monkeypatch.setattr(config, "CTO_SAFE_MODE_FILE", str(path))
    for name in ("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "LU_WRITE_BOUNDARY_BROKER", "SESSION_EPIC"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SESSION_SEAT", "cto")
    if body is not None:
        path.parent.mkdir()
        path.write_text(body)
    return path


_SAFE_MODE = json.dumps({"set_at": "2026-11-18T18:00:00Z", "reason": "two fast deaths", "generation": 3,
                         "outage_id": "out-7"})


@pytest.mark.parametrize("body,reason", [(_SAFE_MODE, "CTO_SAFE_MODE: pr-merge refused"),
                                         ('{"reason": 1}', "CTO_SAFE_MODE_UNREADABLE: pr-merge refused")],
                         ids=["present", "malformed"])
def test_cto_safe_mode_refuses_cto_pr_merge_before_any_read(queue_publisher, monkeypatch, tmp_path, capsys,
                                                            body, reason):
    """Defect class: the CTO seat lands a PR while in safe mode, or while its safe-mode state is unreadable."""
    _cto_safe_mode(monkeypatch, tmp_path, body)
    calls = []
    assert publisher.main(["pr-merge", "--repo", "unit/public", "--number", "1", "--match-head", HEAD],
                          runner=lambda args, **_kwargs: calls.append(args)) == 2
    assert reason in capsys.readouterr().err
    assert calls == []


def test_cto_pr_merge_enqueues_without_a_safe_mode_file(queue_publisher, monkeypatch, tmp_path):
    """Defect class: the safe-mode check blocks CTO landing when the seat is healthy."""
    _cto_safe_mode(monkeypatch, tmp_path, None)
    writes = []
    assert publisher.main(["pr-merge", "--repo", "unit/public", "--number", "1", "--match-head", HEAD],
                          runner=enqueue_transport(writes)) == 0
    assert "enqueuePullRequest" in writes[0]["query"]


def test_cto_safe_mode_leaves_worker_landing_alone(queue_publisher, monkeypatch, tmp_path):
    """Defect class: safe mode stops a dispatched worker from landing its own PR."""
    from lu_machinery.fleet_comms.authority import AuthorityService

    _cto_safe_mode(monkeypatch, tmp_path, _SAFE_MODE)
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(tmp_path / "inbox"))
    with AuthorityService(root=tmp_path / "inbox"):
        pass
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "worker-task")
    writes = []
    assert publisher.main(["pr-merge", "--repo", "unit/public", "--number", "1", "--match-head", HEAD],
                          runner=enqueue_transport(writes)) == 0
    assert "enqueuePullRequest" in writes[0]["query"]


@pytest.mark.parametrize("recorder", [True, False])
def test_head_without_a_recorded_verdict_is_refused_only_where_the_recorder_is_used(
    monkeypatch, low_review, recorder,
):
    _tasks, _comments, _statuses, files, admit = low_review
    files[:] = [{"filename": "lu_machinery/common/example.py", "status": "modified"}]
    monkeypatch.setattr(publisher.gate, "catalog", lambda: {
        "public": {"github": "unit/public", "default": True, "verdict_recorder": recorder},
    })
    if recorder:
        with pytest.raises(publisher.gate.PublishBlocked, match="no cross-family APPROVE"):
            admit()
    else:
        assert admit() is None


@pytest.mark.parametrize("error_type", [DeployPathsError, ValueError])
def test_verdict_lookup_failure_names_class_without_leaking_text(monkeypatch, low_review, error_type):
    """A lookup failure still blocks landing without hiding its class or exposing its text."""
    from lu_machinery.orchestration import integration_sweep

    _tasks, _comments, _statuses, _files, admit = low_review
    private_text = "private path /private/deploy-policy.json with secret=synthetic-sensitive-value"

    def fail_lookup(*_args, **_kwargs):
        raise error_type(private_text)

    monkeypatch.setattr(integration_sweep, "lookup_verdict", fail_lookup)
    with pytest.raises(publisher.gate.PublishBlocked) as caught:
        admit()
    assert str(caught.value) == (
        f"OPSEC: merge refused: review seats unverifiable ({error_type.__name__})."
    )
    assert private_text not in str(caught.value)
    assert caught.value.__suppress_context__ is True
    assert caught.value.__cause__ is None


@pytest.mark.parametrize(
    "setting",
    [
        pytest.param(_ABSENT, id="absent"),
        pytest.param("true", id="string-true"),
        pytest.param("false", id="string-false"),
        pytest.param(None, id="null"),
    ],
)
def test_absent_string_or_null_verdict_recorder_is_refused_before_publication(
    monkeypatch, tmp_path, setting,
):
    """An absent, string (including \"true\") or null recorder is unverifiable, never coerced."""
    row = {"github": "unit/public", "default": True}
    if setting is not _ABSENT:
        row["verdict_recorder"] = setting
    monkeypatch.setattr(publisher.gate, "catalog", lambda: {"public": row})
    calls = []

    def send(args, **_kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "{}", "")

    with pytest.raises(publisher.gate.PublishBlocked) as caught:
        publisher._refuse_incomplete_seats(
            "github.com/unit/public", 1, HEAD, send, tmp_path, {},
        )
    assert str(caught.value) == _UNVERIFIABLE_RECORDER
    assert calls == []


def _moved_registry(monkeypatch, *, recorder):
    """A registry whose infra row moved from unit/infra to its active alternate slug neworg/infra."""
    from lu_machinery.common import git_credentials

    monkeypatch.setattr(publisher.gate, "catalog", lambda: {
        "public": {"github": "unit/public", "default": True, "verdict_recorder": False},
        "infra": {"github": "unit/infra", "alternate_github": "neworg/infra", "repository_id": 4242,
                  "visibility": "private", "role": "private-infra", "verdict_recorder": recorder},
    })
    monkeypatch.setattr(
        git_credentials, "load_selector",
        lambda **_kwargs: git_credentials.SelectorState({"infra": "neworg/infra"}, "d" * 64),
    )


@pytest.mark.parametrize("recorder", [True, False])
def test_pr_merge_on_a_moved_rows_active_slug_reads_the_rows_verdict_recorder(monkeypatch, low_review, recorder):
    """Defect class: the merge guard matches only a row's baked github slug, so on a moved row's active alternate
    slug it finds no row and refuses every merge as verdict_recorder unverifiable (#1415)."""
    from tests.opsec_fixtures import recorded_approval

    _tasks, comments, _statuses, files, admit = low_review
    files[:] = [{"filename": "lu_machinery/common/example.py", "status": "modified"}]
    _moved_registry(monkeypatch, recorder=recorder)
    if recorder:
        with pytest.raises(publisher.gate.PublishBlocked, match="no cross-family APPROVE"):
            admit("github.com/neworg/infra")
        comments.append(recorded_approval(HEAD, login="fleet"))
    assert admit("github.com/neworg/infra") is None


@pytest.mark.parametrize(
    ("dest", "refusal"),
    [
        pytest.param("github.com/evil/infra", _UNVERIFIABLE_RECORDER, id="unregistered"),
        pytest.param(
            "github.com/unit/infra",
            "REPO_REFUSED: unit/infra is not the active slug for infra (active: neworg/infra); nothing was created.",
            id="inactive-spelling",
        ),
    ],
)
def test_pr_merge_refuses_an_unregistered_repository_or_a_moved_rows_inactive_spelling(
    monkeypatch, tmp_path, dest, refusal,
):
    """Defect class: an active-slug lookup that admits a repository outside the registry, or the inactive
    spelling of a moved row, to the merge guard before any GitHub read; for the inactive spelling, the
    publisher's merge-readiness reads running before the refusal."""
    _moved_registry(monkeypatch, recorder=True)
    monkeypatch.delenv("AGENT_NO_MERGE", raising=False)
    calls = []

    def send(args, **_kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "{}", "")

    with pytest.raises(publisher.gate.PublishBlocked) as caught:
        publisher._refuse_incomplete_seats(dest, 1, HEAD, send, tmp_path, {})
    assert str(caught.value) == refusal
    assert calls == []
    if refusal.startswith("REPO_REFUSED"):
        with pytest.raises(publisher.gate.PublishBlocked) as caught:
            publisher.publish(
                "pr-merge", repo=dest.removeprefix("github.com/"), number=1, match_head=HEAD, expect_queue="true",
                runner=send, cwd=tmp_path, env={},
            )
        assert str(caught.value) == refusal
        assert calls == []


transport = enqueue_transport


@pytest.mark.usefixtures("queue_publisher")
def test_direct_merge_sends_explicit_text_instead_of_defaults(synthetic_opsec):
    calls = []
    pub.publish(
        "pr-merge",
        repo="unit/public",
        number=1,
        subject="clean",
        body="clean",
        runner=transport(calls, body="* " + TOKEN, queue=False),
    )
    assert len(calls) == 1 and "--subject=clean" in calls[0]["argv"] and calls[0]["body"] == "clean"


def test_trivial_head_merges_without_recorded_approval(low_review):
    """Defect class: the merge gate demands a review of record the Trivial tier does not require."""
    _tasks, comments, _statuses, files, admit = low_review
    files[:] = [{"filename": "CHANGELOG.md", "status": "modified"}]
    assert comments == []
    assert admit() is None


def test_trivial_head_with_recorded_rejection_is_refused(low_review):
    """Defect class: a Trivial head lands over a rejection recorded at that head."""
    from lu_machinery.review.record_cf_verdict import build_comment

    _tasks, comments, _statuses, files, admit = low_review
    files[:] = [{"filename": "CHANGELOG.md", "status": "modified"}]
    comments.append({
        "id": 1,
        "body": build_comment(
            sha=HEAD, task_id="review-two", started="2026-09-23T12:00:00.000001+00:00",
            verdict="CHANGES_REQUESTED", model="claude-opus-5-5", family="anthropic",
            author_models=["gpt-6.1-sol"],
            reply="VERDICT: CHANGES_REQUESTED\n\nThe example command in the doc deletes the checkout.\n",
        ),
        "user": {"login": "fleet"},
        "author_association": "MEMBER",
        "created_at": "2026-09-23T13:00:00Z",
        "updated_at": "2026-09-23T13:00:00Z",
    })
    with pytest.raises(publisher.gate.PublishBlocked, match="CHANGES_REQUESTED"):
        admit()
    # The same head with no record lands.
    comments.clear()
    assert admit() is None


@pytest.mark.parametrize("state", ["unread", "claimed", "missing", "held"])
def test_worker_cannot_land_with_pending_stop_or_unavailable_inbox(queue_publisher, monkeypatch, tmp_path, capsys, state):
    """Incident #3535: a stop behind older mail and a hold added before landing must both prevent a write."""
    from lu_machinery.fleet_comms import authority

    task = "worker-task"
    root = tmp_path / "plane"
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", task)
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(root))
    monkeypatch.setattr(authority, "_load_roster", lambda: (frozenset({task}), True))
    if state != "missing":
        with authority.AuthorityService(root=root) as service:
            service.publish_message(sender="owner", recipients=(task,), body="Earlier letter")
            stop = service.publish_message(sender="owner", recipients=(task,), kind="stop", body="Stop work")
            if state == "claimed":
                service.claim_next_delivery(task, task)
    fields = {"labels": {"nodes": [{"name": "hold"}], "totalCount": 1, "pageInfo": {"hasNextPage": False}}}
    writes = []
    args = ["pr-merge", "--repo", "unit/public", "--number", "1", "--match-head", HEAD]
    result = publisher.main(args, runner=enqueue_transport(writes, hold_fields=fields if state == "held" else None))
    assert writes == [] and result == 2
    assert ("STOP_STATUS_UNKNOWN" if state == "missing" else "deliveries receive") in capsys.readouterr().err
    if state == "unread":
        with authority.AuthorityService(root=root) as service:
            lease = service.claim_next_delivery(task, task)
            delivery_id = stop.delivery_ids[0]
            service.read_delivery_body(delivery_id, worker_id=task, fence_token=lease.fence_token)
            service.acknowledge_delivery(delivery_id, worker_id=task, fence_token=lease.fence_token)
        assert publisher.main(args, runner=enqueue_transport(writes)) == 0 and len(writes) == 1


def test_stop_arriving_during_readiness_prevents_the_final_enqueue(queue_publisher, monkeypatch, tmp_path, capsys):
    """Slow preflight can outlive the worker's permission to land."""
    from lu_machinery.fleet_comms import authority

    task = "worker-task"
    root = tmp_path / "inbox"
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", task)
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(root))
    monkeypatch.setattr(authority, "_load_roster", lambda: (frozenset({task}), True))
    writes = []
    transport = enqueue_transport(writes)
    with authority.AuthorityService(root=root) as service:
        def deliver_while_reading(args, **kwargs):
            result = transport(args, **kwargs)
            if "graphql" in args and "viewerMergeHeadlineText" in result.stdout and not writes:
                service.publish_message(sender="owner", recipients=(task,), kind="stop", body="Stop landing",
                                        idempotency_key="late")
            return result

        status = publisher.main(["pr-merge", "--repo", "unit/public", "--number", "1", "--match-head", HEAD],
                                runner=deliver_while_reading)
    assert not writes and status == 2
    assert "deliveries receive --recipient worker-task" in capsys.readouterr().err
