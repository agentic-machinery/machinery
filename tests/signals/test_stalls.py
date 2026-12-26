"""Ownership-plan stall alarms (#3195, #3112): the detectors, the owner ladder and its batched delivery."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.common import git_credentials, github_client
from lu_machinery.signals import notify
from lu_machinery.signals.detectors import stalls
from lu_machinery.signals.loop import run_tick
from lu_machinery.signals.notify import BotGatewayNotifier, DeliveryReceipt, evaluate_stall
from lu_machinery.signals.registry import RegistryValidationError, load_registry, validate_registry_data
from lu_machinery.signals.types import CaseState, DetectorOutput, ReadingStatus, SignalReading, SignalSpec
from tests.signals.test_ledger_postgres import signals_pg  # noqa: F401
from tests.signals.test_loop_integration import _conn_factory, _FakeFleetNotifier, _FakeOwnerNotifier, _slice1_registry
from tests.signals.test_registry_and_coverage import _base_registry_dict

T0 = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
REGISTRY = load_registry(check_imports=False, check_runbooks=False)
LADDER = REGISTRY.stall_ladder
assert LADDER is not None
STEP = timedelta(seconds=LADDER.step_s)


def _spec(signal_id: str) -> SignalSpec:
    spec = REGISTRY.by_id(signal_id)
    assert spec is not None
    return spec


def _breached(output: DetectorOutput) -> dict[str, dict[str, Any]]:
    assert not output.source_unknown
    return {r.subject: dict(r.detail) for r in output.readings if r.status is ReadingStatus.BREACHED}


def _write_record(tasks: Path, task_id: str, **fields: Any) -> None:
    (tasks / f"{task_id}.json").write_text(json.dumps({"task_id": task_id, **fields}), encoding="utf-8")


# --- the ladder -----------------------------------------------------------------------------------------------------


def _case(**fields: Any) -> CaseState:
    base: dict[str, Any] = {
        "case_id": "c", "case_ref": "SIG-111111111111", "signal_id": "no-movement", "subject": "s", "occurrence_id": "o",
        "status": "open", "first_observed_at": T0, "last_event": "observed", "last_event_at": T0,
    }
    return CaseState(**{**base, **fields})


def test_ladder_reaches_the_operator_only_after_every_earlier_step() -> None:
    """Defect class: after an outage the loop jumps to the latest due step and pages the operator first."""
    spec = _spec("approved-not-queued")
    clock = timedelta(seconds=spec.escalate_after_s)
    assert not evaluate_stall(spec=spec, case=_case(), ladder=LADDER, now=T0 + clock - timedelta(seconds=1)).should_notify
    late = T0 + timedelta(days=3)
    assert evaluate_stall(spec=spec, case=_case(), ladder=LADDER, now=late).target == "owner_lane"
    for stage, target in enumerate(("deputy", "helper", "owner_channel"), start=1):
        case = _case(escalation_stage=stage, last_notified_at=late)
        assert not evaluate_stall(spec=spec, case=case, ladder=LADDER, now=late + STEP - timedelta(seconds=1)).should_notify
        assert evaluate_stall(spec=spec, case=case, ladder=LADDER, now=late + STEP).target == target
    done = _case(escalation_stage=4, last_notified_at=late)
    assert not evaluate_stall(spec=spec, case=done, ladder=LADDER, now=late + timedelta(days=2)).should_notify


def test_ladder_passes_over_a_dead_step_but_never_gives_up_on_the_operator() -> None:
    """Defect class: an undeliverable step ends the ladder, so a stall is never told to anyone."""
    spec = _spec("approved-not-queued")
    now = T0 + timedelta(days=1)
    dead_owner = _case(failed_escalation_events=tuple((1, now) for _ in range(3)))
    assert evaluate_stall(spec=spec, case=dead_owner, ladder=LADDER, now=now).target == "deputy"
    dead_operator = _case(
        escalation_stage=3, last_notified_at=now - STEP, failed_escalation_events=tuple((4, now) for _ in range(3)),
    )
    assert not evaluate_stall(spec=spec, case=dead_operator, ladder=LADDER, now=now).should_notify
    later = now + STEP + timedelta(seconds=1)
    assert evaluate_stall(spec=spec, case=dead_operator, ladder=LADDER, now=later).target == "owner_channel"


def test_acknowledgement_holds_the_ladder_until_its_deadline() -> None:
    """Defect class: an owner who answered is overruled by the next step, or silences the alarm for good."""
    spec = _spec("approved-not-queued")
    case = _case(
        status="acknowledged", escalation_stage=1, last_notified_at=T0,
        follow_through_deadline_at=T0 + timedelta(hours=5),
    )
    assert not evaluate_stall(spec=spec, case=case, ladder=LADDER, now=T0 + timedelta(hours=4)).should_notify
    assert evaluate_stall(spec=spec, case=case, ladder=LADDER, now=T0 + timedelta(hours=5)).target == "deputy"


# --- delivery through the loop --------------------------------------------------------------------------------------


class _FakeHelper:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send(self, *, bot: str, body: str, idempotency_key: str, timeout_s: float) -> DeliveryReceipt:
        self.sent.append({"bot": bot, "body": body})
        return DeliveryReceipt(True, "bot-gateway", bot, "bot-1")


class _Loop:
    """Ticks one stall signal against the test ledger with a chosen detector answer."""

    def __init__(self, dsn: str, state_dir: Path) -> None:
        self.registry = _slice1_registry("approved-not-queued")
        self.clock = timedelta(seconds=self.registry.signals[0].escalate_after_s)
        self.dsn, self.state_dir = dsn, state_dir
        self.fleet, self.helper, self.operator = _FakeFleetNotifier(), _FakeHelper(), _FakeOwnerNotifier()

    def tick(self, at: datetime, stalled: dict[str, dict[str, str]] | None, *, observe_only: bool = False) -> Any:
        def detector(spec: SignalSpec, **_kw: Any) -> DetectorOutput:
            if stalled is None:
                raise OSError("source is down")
            return DetectorOutput(spec.id, tuple(
                SignalReading(subject, ReadingStatus.BREACHED, "approved_not_queued", detail=people)
                for subject, people in stalled.items()
            ) or (SignalReading("_all", ReadingStatus.CLEAR, "nothing_stalled"),))

        return run_tick(
            self.registry, conn_factory=_conn_factory(self.dsn), state_dir=self.state_dir, observe_only=observe_only,
            fleet_notifier=self.fleet, helper_notifier=self.helper, owner_notifier=self.operator,
            heartbeat_fn=lambda: (True, "heartbeat_ok:200"), detector_overrides={"approved-not-queued": detector},
            now_fn=lambda: at,
        )

    def recipients(self) -> list[str]:
        return [message["recipient"] for message in self.fleet.sent]


@pytest.fixture
def stall_loop(signals_pg: dict[str, str], tmp_path: Path) -> _Loop:  # noqa: F811
    return _Loop(signals_pg["service_dsn"], tmp_path / "state")


def test_stalls_reach_each_step_once_in_one_message_per_recipient(stall_loop: _Loop) -> None:
    """Defect class: every stalled PR sends its own message, a step repeats each tick, or a step is skipped."""
    stalled = {
        "o/r#1@a": {"owner": "claude-atlas", "deputy": "claude-bio"},
        "o/r#2@b": {"owner": "claude-atlas", "deputy": "claude-bio"},
        "o/r#3@c": {"owner": "claude-cto"},
        "o/r#4@d": {},
    }
    stall_loop.tick(T0, stalled)
    assert stall_loop.recipients() == []
    at = T0 + stall_loop.clock
    stall_loop.tick(at, stalled)
    stall_loop.tick(at + timedelta(minutes=5), stalled)
    # Without a named owner the signal's own owner lane answers.
    assert sorted(stall_loop.recipients()) == ["claude-atlas", "claude-cto"]
    bodies = {message["recipient"]: message["body"] for message in stall_loop.fleet.sent}
    assert "o/r#1@a" in bodies["claude-atlas"] and "o/r#2@b" in bodies["claude-atlas"]
    assert "o/r#3@c" in bodies["claude-cto"] and "o/r#4@d" in bodies["claude-cto"]

    stall_loop.fleet.sent.clear()
    stall_loop.tick(at + STEP, stalled)
    # The CTO's own stalls go to the CTO's deputy, never back to the CTO.
    infra = notify.resolve_lane_recipient(LADDER.cto_deputy)[1]
    assert sorted(stall_loop.recipients()) == sorted(["claude-bio", infra])
    assert not stall_loop.helper.sent and not stall_loop.operator.sent

    stall_loop.tick(at + 2 * STEP, stalled)
    assert [message["bot"] for message in stall_loop.helper.sent] == [LADDER.helper]
    assert not stall_loop.operator.sent
    stall_loop.tick(at + 3 * STEP, stalled)
    stall_loop.tick(at + 9 * STEP, stalled)
    assert len(stall_loop.operator.sent) == 1
    assert "o/r" not in stall_loop.operator.sent[0]["body"] + stall_loop.operator.sent[0]["subject"]


@pytest.mark.parametrize(("people", "deputy"), [
    ({"owner": "claude-bio", "deputy": "claude-bio"}, "claude-cto"),
    ({"deputy": "claude-cto"}, "claude-infra"),
    ({"owner": "claude-cto", "deputy": "claude-atlas"}, "claude-atlas"),
])
def test_the_deputy_step_never_repeats_the_owner(stall_loop: _Loop, people: dict[str, str], deputy: str) -> None:
    """Defect class: owner and deputy resolve to one seat, so a step is lost on the way to the operator."""
    stall_loop.tick(T0, {"o/r#1@a": people})
    stall_loop.tick(T0 + stall_loop.clock, {"o/r#1@a": people})
    stall_loop.tick(T0 + stall_loop.clock + STEP, {"o/r#1@a": people})
    assert stall_loop.recipients() == [people.get("owner", "claude-cto"), deputy]


def test_movement_ends_the_case_and_restarts_the_clock(stall_loop: _Loop) -> None:
    """Defect class: a PR that moved keeps its old clock, so its owner is chased for work already done."""
    owner = {"owner": "claude-atlas"}
    stall_loop.tick(T0, {"o/r#1@old": owner})
    moved = stall_loop.tick(T0 + stall_loop.clock, {"o/r#1@new": owner})
    assert moved.cases_resolved == 1 and moved.cases_opened == 1
    assert stall_loop.recipients() == []


def test_unreadable_source_raises_its_own_alarm_and_clears_nothing(stall_loop: _Loop) -> None:
    """Defect class: a stall watcher that cannot read its source looks the same as nothing being stalled."""
    stalled = {"o/r#1@a": {"owner": "claude-atlas"}}
    stall_loop.tick(T0, stalled)
    down = stall_loop.tick(T0 + timedelta(minutes=5), None)
    assert (down.cases_opened, down.cases_resolved, down.unknown_sources) == (1, 0, 1)
    stall_loop.tick(T0 + timedelta(minutes=5) + stall_loop.clock, None)
    assert len(stall_loop.fleet.sent) == 1 and "- _source |" in stall_loop.fleet.sent[0]["body"]
    back = stall_loop.tick(T0 + timedelta(minutes=10) + stall_loop.clock, stalled)
    assert back.cases_resolved == 1  # the source only; the stall kept its first clock and is told now
    assert "o/r#1@a" in stall_loop.fleet.sent[-1]["body"]


def test_observe_only_records_stalls_and_tells_nobody(stall_loop: _Loop) -> None:
    """Defect class: the trial mode sends alarms."""
    stalled = {"o/r#1@a": {"owner": "claude-atlas"}}
    assert stall_loop.tick(T0, stalled, observe_only=True).cases_opened == 1
    stall_loop.tick(T0 + timedelta(days=2), stalled, observe_only=True)
    assert not (stall_loop.fleet.sent or stall_loop.helper.sent or stall_loop.operator.sent)


def test_bot_helper_uses_the_gateway_and_never_reports_a_failed_send_as_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Defect class: an unset or failing gateway counts as told, its private output reaches the ledger, or a long list is refused."""
    def send() -> DeliveryReceipt:
        return BotGatewayNotifier().send(bot="eggbot", body="two stalled", idempotency_key="k:1", timeout_s=20)

    monkeypatch.delenv(notify.BOT_SCRIPT_ENV, raising=False)
    monkeypatch.delenv(notify.BOT_CONFIG_ENV, raising=False)
    assert (send().ok, send().error) == (False, "bot_gateway_unconfigured")

    script, seen = tmp_path / "gateway.py", tmp_path / "seen.json"
    script.write_text(
        f"import json, sys\njson.dump([sys.argv[1:], sys.stdin.read()], open({str(seen)!r}, 'w'))\n", encoding="utf-8"
    )
    monkeypatch.setenv(notify.BOT_SCRIPT_ENV, str(script))
    monkeypatch.setenv(notify.BOT_CONFIG_ENV, "cfg")
    assert send().ok
    assert json.loads(seen.read_text()) == [
        ["--config", "cfg", "send", "--bot", "eggbot", "--idempotency-key", "k:1"], "two stalled",
    ]
    assert BotGatewayNotifier().send(bot="eggbot", body="- stall é\n" * 5000, idempotency_key="k:2", timeout_s=20).ok
    long_body = json.loads(seen.read_text())[1]
    assert len(long_body.encode()) <= notify.BOT_BODY_MAX_BYTES and long_body.endswith("- stall é" + notify._BOT_BODY_CUT)
    script.write_text("import sys\nsys.exit('private detail')\n", encoding="utf-8")
    assert (send().ok, send().error) == (False, "bot_gateway_exit:1")


def test_registry_refuses_stall_signals_without_a_valid_ladder() -> None:
    """Defect class: stall alarms load with nobody to escalate to, or a malformed ladder ends in a traceback."""
    data = _base_registry_dict()
    del data["stall_ladder"]
    with pytest.raises(RegistryValidationError, match="stall_ladder: required"):
        validate_registry_data(data)
    data = _base_registry_dict()
    for bad in ("nobody", ["cto"], {"cto": 1}):
        data["stall_ladder"]["deputy"] = bad
        with pytest.raises(RegistryValidationError, match=r"stall_ladder\.deputy"):
            validate_registry_data(data)
    data["stall_ladder"]["deputy"] = data["stall_ladder"]["cto_deputy"]
    with pytest.raises(RegistryValidationError, match="must differ"):
        validate_registry_data(data)


# --- the detectors --------------------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _repo_selector(monkeypatch: pytest.MonkeyPatch) -> None:
    """Which name a moved repository has now is the host's choice, so the tests make it."""
    monkeypatch.setattr(git_credentials, "load_selector", lambda **_kw: git_credentials.SelectorState(
        {"machinery": "agentic-machinery/machinery", "infra-private": "agentic-machinery/machinery-infra"}, "0" * 64,
    ))


@pytest.fixture
def tasks(tmp_path: Path) -> Path:
    path = tmp_path / "tasks"
    path.mkdir()
    return path


def test_questions_count_until_the_asked_seat_answers(tasks: Path, tmp_path: Path) -> None:
    """Defect class: a read, expired or relayed question looks answered, or ended workers and reports raise alarms."""
    _write_record(tasks, "asker", status="running", initiator="claude-atlas")
    _write_record(tasks, "cto-asker", status="running", initiator="claude-epics")
    _write_record(tasks, "ended", status="done", initiator="claude-atlas")
    database = tmp_path / "comms.sqlite3"
    rows = [
        # message, sender, kind, body, in_reply_to, recipient, delivery state, minute
        ("unread", "asker", "message", "x", None, "claude-cto", "queued", 0),
        ("expired", "asker", "message", "x", None, "claude-cto", "expired", 0),
        ("read", "asker", "question", "x", None, "claude-infra", "acknowledged", 0),
        ("relayed", "asker", "message", " question: x", None, "claude-infra", "acknowledged", 0),
        ("read-note", "asker", "message", "x", None, "claude-infra", "acknowledged", 0),
        ("answered", "asker", "message", "question: x", None, "claude-bio", "acknowledged", 0),
        ("reply", "claude-bio", "message", "y", "answered", "asker", "acknowledged", 1),
        ("answered-by-session", "asker", "question", "x", None, "claude-devops", "acknowledged", 0),
        ("session-reply", "claude-devops-6a56d883", "message", "y", None, "asker", "acknowledged", 1),
        ("two-seats", "asker", "question", "x", None, "claude-core", "queued", 2),
        ("two-seats", "asker", "question", "x", None, "claude-folk", "queued", 2),
        ("report", "asker", "status", "x", None, "claude-cto", "queued", 2),
        ("too-late", "ended", "question", "x", None, "claude-cto", "queued", 2),
        ("to-ended-seat", "asker", "question", "x", None, "ended", "queued", 2),
        ("to-cto-slot", "cto-asker", "question", "x", None, "claude-epics", "queued", 2),
    ]
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("CREATE TABLE comms_messages (message_id PRIMARY KEY, sender, kind, body_inline, in_reply_to)")
        conn.execute("CREATE TABLE authority_deliveries (message_id, recipient, state, created_at)")
        for message, sender, kind, body, reply_to, recipient, state, minute in rows:
            conn.execute("INSERT OR IGNORE INTO comms_messages VALUES (?, ?, ?, ?, ?)", (message, sender, kind, body, reply_to))
            conn.execute(
                "INSERT INTO authority_deliveries VALUES (?, ?, ?, ?)", (message, recipient, state, f"2026-12-22T11:0{minute}:00Z"),
            )
    found = _breached(stalls.detect_unanswered_questions(
        _spec("worker-question-unanswered"), now=T0, tasks_dir=tasks, database=database,
    ))
    atlas = {"owner": "claude-atlas"}
    assert {" ".join(subject.split()[1:4:2]): people for subject, people in found.items()} == {
        "unread claude-cto": {"owner": "claude-cto", "deputy": "claude-atlas"},
        "expired claude-cto": {"owner": "claude-cto", "deputy": "claude-atlas"},
        "read claude-infra": {"owner": "claude-infra", "deputy": "claude-atlas"},
        "relayed claude-infra": {"owner": "claude-infra", "deputy": "claude-atlas"},
        "two-seats claude-core": {"owner": "claude-core", "deputy": "claude-atlas"},
        "two-seats claude-folk": {"owner": "claude-folk", "deputy": "claude-atlas"},
        "to-ended-seat ended": atlas,
        # Every slot of the CTO's lane is the one CTO inbox.
        "to-cto-slot claude-epics": {"owner": "claude-cto"},
    }
    missing = stalls.detect_unanswered_questions(
        _spec("worker-question-unanswered"), now=T0, tasks_dir=tasks, database=tmp_path / "absent.sqlite3",
    )
    assert missing.source_unknown


def test_reply_search_skips_inactive_inboxes_without_hiding_record_errors(
    tasks: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: searching every ended worker's inbox exhausts the alarm's time budget."""
    _write_record(tasks, "ended", status="done")
    _write_record(tasks, "live", status="running")
    (tasks / "damaged.json").write_text("{", encoding="utf-8")
    database = tmp_path / "comms.sqlite3"
    with closing(sqlite3.connect(database)) as conn, conn:
        # Observe actual reads of reply links, a column used only by the inbox search.
        conn.executescript("""
            CREATE TABLE messages (message_id PRIMARY KEY, sender, kind, reply);
            CREATE VIEW comms_messages AS
                SELECT message_id, sender, kind, '' AS body_inline, probe(reply) AS in_reply_to FROM messages;
            CREATE TABLE authority_deliveries (message_id, recipient, state, created_at);
            CREATE INDEX inbox ON authority_deliveries(recipient);
        """)
        for sender in ("live", "ended", "missing", "damaged"):
            conn.execute("INSERT INTO messages VALUES (?, ?, 'question', NULL)", (sender, sender))
            conn.execute("INSERT INTO messages VALUES (?, 'other', 'status', ?)", (f"reply-{sender}", sender))
            conn.executemany(
                "INSERT INTO authority_deliveries VALUES (?, ?, 'queued', '2026-12-22T11:00:00Z')",
                [(sender, "claude-cto"), (f"reply-{sender}", sender)],
            )

    probes: list[str] = []
    open_database = stalls.open_readonly

    def observe(path: Path) -> sqlite3.Connection:
        conn = open_database(path)
        conn.create_function("probe", 1, lambda reply: probes.append(reply) or reply)
        return conn

    monkeypatch.setattr(stalls, "open_readonly", observe)
    spec = _spec("worker-question-unanswered")
    answered = stalls.detect_unanswered_questions(spec, now=T0, tasks_dir=tasks, database=database)
    assert answered.readings[0].status is ReadingStatus.CLEAR
    assert sorted(probes) == ["damaged", "live"]

    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("DELETE FROM authority_deliveries WHERE recipient = 'damaged'")
    unanswered = stalls.detect_unanswered_questions(spec, now=T0, tasks_dir=tasks, database=database)
    assert unanswered.source_unknown
    assert unanswered.readings[0].evidence_ref == "error:JSONDecodeError"


def _pr(number: int, **fields: Any) -> dict[str, Any]:
    ci, review = fields.pop("ci", "SUCCESS"), fields.pop("review", "SUCCESS")
    node = {
        "number": number, "title": "feat: x", "isDraft": False, "headRefName": f"claude/task-{number}",
        "headRefOid": f"{number}" * 40, "labels": {"totalCount": 0, "nodes": []}, "mergeQueueEntry": None,
        "commits": {"nodes": [{"commit": {
            "statusCheckRollup": {"state": ci} if ci else None,
            "status": {"context": {"state": review}} if review else None,
        }}]},
    }
    return {**node, **fields}


def _github(prs: list[dict[str, Any]], tickets: dict[int, str | None] | None = None, *, total: int | None = None) -> stalls.GraphQL:
    """Answers the open-PR query with ``prs`` in the first repository, and the ticket query by issue number."""
    states = tickets or {}

    def answer(query: str) -> dict[str, Any]:
        aliases = [part.split(":", 1)[0] for part in query.split() if part.endswith(":") and part[1:-1].isdigit()]
        if "issueOrPullRequest" in query:
            numbers = [int(part.split(")")[0]) for part in query.split("issueOrPullRequest(number: ")[1:]]
            return {
                alias: states[number] and {"issueOrPullRequest": {
                    "state": states[number], "repository": {"nameWithOwner": "o/r"},
                }}
                for alias, number in zip(aliases, numbers, strict=True)
            }
        empty = {"pullRequests": {"totalCount": 0, "nodes": []}}
        return {
            alias: {"pullRequests": {"totalCount": len(prs) if total is None else total, "nodes": prs}} if alias == "r0" else empty
            for alias in aliases
        }
    return answer


def test_approved_not_queued_names_the_owner_and_respects_every_waiting_note(tasks: Path, tmp_path: Path) -> None:
    """Defect class: a held, draft, queued, red or unreviewed PR raises an alarm, or a ready one does not."""
    _write_record(
        tasks, "task-1", status="done", worktree_branch="claude/task-1", owner="claude-bio", deputy="claude-atlas",
        initiator="claude-cto",
    )
    _write_record(tasks, "task-2", status="done", worktree_branch="claude/task-2", initiator="claude-atlas")
    _write_record(tasks, "task-3", status="done", worktree_branch="claude/task-3", waiting_for="release 0.1.145")
    prs = [
        _pr(1), _pr(2), _pr(3), _pr(4, isDraft=True), _pr(5, mergeQueueEntry={"state": "QUEUED"}), _pr(6, ci="FAILURE"),
        _pr(7, review=None), _pr(8, title="[hold] feat: x"), _pr(9),
    ]
    args: dict[str, Any] = {"now": T0, "tasks_dir": tasks, "custody_path": tmp_path / "custody.json"}
    found = _breached(stalls.detect_approved_not_queued(_spec("approved-not-queued"), graphql=_github(prs), **args))
    assert {subject.split("#")[1]: people for subject, people in found.items()} == {
        "1@111111111111": {"owner": "claude-bio", "deputy": "claude-atlas"},
        "2@222222222222": {"owner": "claude-atlas"},
        "9@999999999999": {},
    }
    truncated = stalls.detect_approved_not_queued(_spec("approved-not-queued"), graphql=_github(prs, total=101), **args)
    assert truncated.source_unknown


def test_no_movement_restarts_on_change_and_reports_merged_tickets_still_open(tasks: Path, tmp_path: Path) -> None:
    """Defect class: a moving PR counts as still, or merged work nobody has shown working goes unnoticed."""
    recent = T0 - timedelta(days=2)
    for number, merged in ((21, recent), (22, recent), (23, T0 - timedelta(days=60)), (24, recent)):
        _write_record(
            tasks, f"done-{number}", status="done", initiator="claude-atlas", ticket=f"o/r#{number}",
            delivery_merged_at=merged.isoformat(),
        )

    def subjects(pr: dict[str, Any]) -> set[str]:
        return set(_breached(stalls.detect_no_movement(
            _spec("no-movement"), now=T0, tasks_dir=tasks, custody_path=tmp_path / "custody.json",
            graphql=_github([pr], {21: "OPEN", 22: "CLOSED", 23: "OPEN", 24: None}),
        )))

    before = subjects(_pr(1, ci="PENDING"))
    assert "o/r#21 merged" in before and len(before) == 2
    assert before == subjects(_pr(1, ci="PENDING"))
    assert before != subjects(_pr(1, ci="SUCCESS"))


@pytest.mark.parametrize(("kinds", "readable"), [(["NOT_FOUND"], True), (["NOT_FOUND", "FORBIDDEN"], False)])
def test_a_ticket_that_names_nothing_does_not_blind_the_watcher(
    monkeypatch: pytest.MonkeyPatch, kinds: list[str], readable: bool,
) -> None:
    """Defect class: one mistyped ticket hides every other stall, or a refused read passes for a missing item."""
    answer = github_client.Result(
        {"data": {"a": None, "b": {"x": 1}}, "errors": [{"type": kind} for kind in kinds]},
        error="github_graphql_error", reason="graphql_errors",
    )
    monkeypatch.setattr(github_client.GitHubClient, "request", lambda *_a, **_kw: answer)
    if readable:
        assert stalls._graphql("query") == {"a": None, "b": {"x": 1}}
    else:
        with pytest.raises(RuntimeError):
            stalls._graphql("query")


def _release(tag: str, digest: str, headlines: list[str]) -> stalls.GraphQL:
    version = tag.removeprefix("v")
    return lambda _query: {"m": {"latestRelease": {
        "tagName": tag,
        "releaseAssets": {"nodes": [{"name": f"lu_machinery-{version}-py3-none-any.whl", "digest": f"sha256:{digest}"}]},
        "tag": {"compare": {"commits": {"nodes": [{"messageHeadline": line} for line in headlines]}}},
    }}}


def test_release_alarms_ignore_the_bump_and_name_each_server_left_behind() -> None:
    """Defect class: a release's own version bump counts as unreleased work, or a stale peer server is missed."""
    bump = stalls.BUMP_TITLE.format(released="0.1.144", next="0.1.145") + " (#3206)"
    unreleased = _spec("merged-not-released")
    assert not _breached(stalls.detect_merged_not_released(unreleased, now=T0, graphql=_release("v0.1.144", "aa", [bump])))
    assert set(_breached(stalls.detect_merged_not_released(
        unreleased, now=T0, graphql=_release("v0.1.144", "aa", [bump, "fix: y (#3207)"]),
    ))) == {"machinery merges after v0.1.144"}

    def behind(installed: str, peer: str) -> set[str]:
        return set(_breached(stalls.detect_released_not_installed(
            _spec("released-not-installed"), now=T0, graphql=_release("v0.1.144", "aa", []),
            installed=lambda: installed, peer_wheels=lambda: {"peer": peer},
        )))

    assert behind("0.1.144", "aa") == set()
    assert behind("0.1.143", "bb") == {"machinery v0.1.144 on main", "machinery v0.1.144 on peer"}
