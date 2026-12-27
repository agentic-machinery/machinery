"""Drive real five-minute Signals ticks against an isolated ledger with stand-in forge and workers."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from lu_machinery.ops.green_checks import SIGNAL, Diagnosis
from lu_machinery.signals import ledger
from lu_machinery.signals.detectors import green_checks as checks
from lu_machinery.signals.handlers import green_checks as repairs
from lu_machinery.signals.loop import run_tick
from lu_machinery.signals.types import HandlerOutcome, ReadingStatus, SignalReading
from tests.signals.test_ledger_postgres import signals_pg  # noqa: F401
from tests.signals.test_loop_integration import _conn_factory, _FakeFleetNotifier, _FakeOwnerNotifier, _slice1_registry
from tests.signals.test_stalls import _repo_selector  # noqa: F401

HEAD = "a" * 40


def test_repeated_red_ticks_start_once_main_first_and_handoff_only_after_author_exit(
        signals_pg, tmp_path, monkeypatch):  # noqa: F811
    registry = _slice1_registry(SIGNAL)
    connect = _conn_factory(signals_pg["service_dsn"])
    monkeypatch.setattr(ledger, "connect_ledger", connect)
    fleet, owner = _FakeFleetNotifier(), _FakeOwnerNotifier()
    live = {"green-first", "green-second"}
    started = []
    opened = {}
    author = "pr-writer"
    report = Diagnosis()
    now = datetime(2026, 12, 27, tzinfo=UTC)

    def launch(case, reading):
        name = repairs.task_name(case)
        live.add(name)
        started.append(case.subject)
        return HandlerOutcome("acted", "repair_started", metadata={"owner": name})

    monkeypatch.setattr(checks, "_collect", lambda key: opened.get(key, []))
    monkeypatch.setattr(repairs, "active_repairs", lambda owners: live)
    monkeypatch.setattr(repairs, "diagnosis", lambda case: report if case.subject.startswith("main:") else Diagnosis())
    monkeypatch.setattr(repairs, "launch", launch)
    monkeypatch.setattr(repairs, "author", lambda repo, pr: author)

    def tick(minutes, observe=False):
        result = run_tick(registry, state_dir=tmp_path, conn_factory=connect, observe_only=observe,
                          now_fn=lambda: now + timedelta(minutes=minutes), fleet_notifier=fleet,
                          owner_notifier=owner, heartbeat_fn=lambda: (True, "ok"))
        assert result.status == "ok" and not result.circuits_tripped
        return result

    main = SignalReading("main:machinery", ReadingStatus.BREACHED, "check_failed", HEAD)
    pr = SignalReading("pr:public:23", ReadingStatus.BREACHED, "check_failed", HEAD,
                       detail={"pr": {"isCrossRepository": False}})
    opened["machinery"] = [replace(main, status=ReadingStatus.CLEAR)]
    tick(0)
    assert not started
    opened.update(machinery=[main], public=[pr])
    assert tick(5).cases_opened == 2
    assert started == ["main:machinery"]
    live.remove("green-first")
    tick(10, observe=True)
    assert not fleet.sent
    tick(15)
    tick(20)
    assert [row["recipient"] for row in fleet.sent] == ["pr-writer"]
    author = None
    tick(25)
    tick(30)
    assert started == ["main:machinery", "pr:public:23"]
    tick(35)
    assert fleet.sent[-1]["recipient"].startswith("green-") and len(fleet.sent) == 2
    report = Diagnosis("runner", "login")
    tick(40)
    tick(45)
    assert [entry["recipient"] for entry in fleet.sent].count("claude-cto") == 1
    assert len(fleet.sent[-1]["body"].splitlines()) <= 3 and not owner.sent
    opened.update(machinery=[replace(main, status=ReadingStatus.CLEAR)], public=[])
    assert tick(50).cases_resolved == 2


def test_starter_gets_only_bound_failure_files_and_cannot_rerun_checks(tmp_path, monkeypatch):
    """Catch wrong-suite grants, directories, forged paths and attempts to bypass admission or repeat CI."""
    from pathlib import Path

    from lu_machinery import state_paths
    from lu_machinery.common import github_client
    from lu_machinery.orchestration import process_identity
    from lu_machinery.signals.types import CaseState

    slug = repairs.resolve_active_fleet_repo("machinery").active_github
    workflow = ".github/workflows/test.yml"
    check = {"id": 41, "head_sha": HEAD, "check_suite": {"id": 61}, "conclusion": "failure",
             "app": {"id": 15368, "slug": "github-actions"}, "output": {"annotations_count": 4},
             "details_url": f"https://github.com/{slug}/actions/runs/12/job/41"}
    run = {"head_sha": HEAD, "id": 12, "workflow_id": 37, "check_suite_id": 61, "head_branch": "main",
           "status": "completed", "conclusion": "failure", "path": workflow, "run_attempt": 2}
    files = ("lu_machinery/module.py", "tests/test_module.py", workflow)
    requests = {
        f"commits/{HEAD}/check-runs?filter=latest&per_page=100": {"total_count": 1, "check_runs": [check]},
        "actions/runs/12": run,
        "check-runs/41": check,
        "check-runs/41/annotations?per_page=100": [
            {"annotation_level": "failure", "path": path} for path in
            ("lu_machinery/module.py", "../secret", "tests", "absent")],
        f"git/trees/{HEAD}?recursive=1": {"tree": [{"path": p, "mode": "100644"} for p in files]
                                        + [{"path": "tests", "mode": "040000"}]},
    }

    def request(self, method, endpoint, **kwargs):
        assert method == "GET" and kwargs["fresh"]
        return github_client.Result(value=requests[endpoint.removeprefix(f"repos/{slug}/")])

    started = []

    def start(args, **kwargs):
        started.append(args)
        assert Path(args[2]).name == "start-task.py"
        assert args[args.index("--family") + 1] == "any"
        assert not any("account" in value or "rerun" in value for value in args)
        assert {args[i+1] for i, flag in enumerate(args) if flag == "--path"} == set(files)
        assert "--refuse-on-overlap" in args
        return process_identity.CommandResult(0, "", "")

    monkeypatch.setattr(github_client.GitHubClient, "request", request)
    monkeypatch.setattr(state_paths, "batch_state_dir", lambda root=None: tmp_path)
    monkeypatch.setattr(process_identity, "run_command", start)
    monkeypatch.setattr(repairs, "active_repairs", lambda owners: set())
    now = datetime.now(UTC)
    subject = "main:machinery"
    case = CaseState("ci", "SIG-123456789012", SIGNAL, subject, "occ-1", "open", now, "observed", now)
    reading = SignalReading(subject, ReadingStatus.BREACHED, "check_failed", HEAD)
    assert repairs.launch(case, reading).status == "acted" and len(started) == 1
    run["check_suite_id"] = 62
    assert repairs.launch(case, reading).status == "refused" and len(started) == 1


def test_unknown_author_is_not_a_takeover_and_ended_author_releases_pr(monkeypatch):
    from lu_machinery.orchestration import pr_ownership

    pr = {"number": 43, "headRefName": "writer/bug", "headRefOid": HEAD, "isCrossRepository": False}
    worker = {"task_id": "repairer", "repo": "machinery", "worktree_branch": "writer/bug", "status": "running"}
    monkeypatch.setattr(pr_ownership, "accepted_handoffs", dict)
    monkeypatch.setattr(pr_ownership, "_owner_records", lambda *args: [worker])
    with pytest.raises(ValueError, match="unverified"):
        repairs.author("machinery", pr)
    worker["status"] = "done"
    assert repairs.author("machinery", pr) is None


def test_duplicate_deploy_failure_and_unobservable_capacity_never_start_extra_agents(monkeypatch):
    main = SignalReading("main:public", ReadingStatus.BREACHED, "check_failed", HEAD)
    publication = replace(main, subject="publication:public:23")
    monkeypatch.setattr(repairs, "active_repairs", lambda owners: set())
    assert [r.subject for r in repairs.ready([publication, main], []) if r.actionable] == ["main:public"]

    def unknown(owners):
        raise OSError

    monkeypatch.setattr(repairs, "active_repairs", unknown)
    pending = repairs.ready([main], [])
    assert pending[0].status == ReadingStatus.BREACHED and not pending[0].actionable


def test_stale_pr_assignment_cannot_trip_all_main_repairs(signals_pg, tmp_path, monkeypatch):  # noqa: F811
    registry = _slice1_registry(SIGNAL)
    connect = _conn_factory(signals_pg["service_dsn"])
    monkeypatch.setattr(ledger, "connect_ledger", connect)
    monkeypatch.setattr(repairs, "author", lambda repo, pr: "writer")
    monkeypatch.setattr(repairs, "active_repairs", lambda owners: owners)
    fleet = _FakeFleetNotifier()
    opened = [SignalReading("pr:public:23", ReadingStatus.BREACHED, "check_failed", HEAD, detail={"pr": {}})]
    monkeypatch.setattr(checks, "_collect", lambda key: opened if key == "public" else [])
    started = []

    def launch(case, reading):
        started.append(case.subject)
        return HandlerOutcome("acted", "repair_started", metadata={"owner": repairs.task_name(case)})

    monkeypatch.setattr(repairs, "launch", launch)
    now = datetime.now(UTC)
    for hours in (0, 25, 26):
        if hours == 26:
            opened.append(SignalReading("main:public", ReadingStatus.BREACHED, "check_failed", HEAD))
        result = run_tick(registry, state_dir=tmp_path, conn_factory=connect,
                          now_fn=lambda hours=hours: now + timedelta(hours=hours), fleet_notifier=fleet,
                          owner_notifier=_FakeOwnerNotifier(), heartbeat_fn=lambda: (True, "ok"))
        assert not result.circuits_tripped
    assert started == ["main:public"] and len(fleet.sent) == 1


def test_exhausted_and_unsupported_prs_cannot_starve_other_repairs(monkeypatch):
    from tests.ops.test_green_checks import incident

    refused = [replace(incident(f"pr:machinery:{n}"), action_attempts=10, owner="cto", last_event="refused")
               for n in (1, 2, 3)]
    rows = [SignalReading(c.subject, ReadingStatus.BREACHED, "check_failed", HEAD,
                          detail={"pr": {"isCrossRepository": True}}) for c in refused]
    rows.append(replace(rows[0], subject="pr:machinery:4", detail={"pr": {"isCrossRepository": False}}))
    refused.append(replace(refused[0], subject=rows[-1].subject))
    rows.append(replace(rows[0], subject="pr:machinery:5"))
    rows.append(replace(rows[0], subject="publication:public:1", detail={}))
    monkeypatch.setattr(repairs, "active_repairs", lambda owners: set())
    monkeypatch.setattr(repairs, "author", lambda repo, pr: None)
    assert [r.subject for r in repairs.ready(rows, refused, 10) if r.actionable] == ["publication:public:1"]


def test_starter_timeout_reconciles_existing_task_and_absence_releases_the_slot(tmp_path, monkeypatch):
    from lu_machinery import state_paths
    from lu_machinery.ops import page_runner
    from lu_machinery.orchestration import process_identity
    from tests.ops.test_green_checks import incident

    case = incident("main:machinery", owner="cto")
    row = SignalReading(case.subject, ReadingStatus.BREACHED, "check_failed", HEAD)
    monkeypatch.setattr(state_paths, "batch_state_dir", lambda: tmp_path)
    monkeypatch.setattr(repairs, "active_repairs", lambda owners: set())
    monkeypatch.setattr(repairs, "repair_paths", lambda repo, reading: ["lib.py"])
    starts = []

    def timeout(args, **kwargs):
        starts.append(args[args.index("--task") + 1])
        return process_identity.CommandResult(124, "", "")

    monkeypatch.setattr(process_identity, "run_command", timeout)
    record = None
    monkeypatch.setattr(page_runner, "_found", lambda batch, name: record)
    assert repairs.launch(case, row).status == "refused"
    record = {"task_id": repairs.task_name(case), "status": "running"}
    result = repairs.launch(case, row)
    assert result.status == "acted" and result.metadata["owner"] == starts[0]
    assert len(starts) == 1


def test_only_confirmed_settlement_allows_successor_and_no_revert_to_dead_worker(monkeypatch):
    from lu_machinery.ops import page_runner
    from tests.ops.test_green_checks import NOW, incident

    case = replace(incident("main:public"), owner="green-occ-1", last_acted_at=NOW, action_attempts=1)
    row = SignalReading(case.subject, ReadingStatus.BREACHED, "check_failed", HEAD,
                        observed_at=NOW + timedelta(minutes=35))
    monkeypatch.setattr(repairs, "active_repairs", lambda owners: set())
    record = {"status": "failed", "task_id": case.owner}
    monkeypatch.setattr(page_runner, "_found", lambda batch, name: record)
    fleet = _FakeFleetNotifier()
    started = []

    def start(case, reading):
        started.append(repairs.task_name(case))
        return HandlerOutcome("acted", "repair_started", metadata={"owner": started[-1]})

    monkeypatch.setattr(repairs, "launch", start)
    assert repairs.ready([row], [case])[0].actionable
    repairs._route(case, row, fleet)
    assert len(started) == 1 and started[0] != case.owner and not fleet.sent
    record.update(status="running")
    assert not repairs.ready([replace(row, observed_at=NOW)], [case])[0].actionable


def test_moved_main_cannot_double_start_publication_or_lose_capacity_to_informed_authors(
        signals_pg, tmp_path, monkeypatch):  # noqa: F811
    registry = _slice1_registry(SIGNAL)
    connect = _conn_factory(signals_pg["service_dsn"])
    monkeypatch.setattr(ledger, "connect_ledger", connect)
    live = {"writer1", "writer2", "writer3"}
    monkeypatch.setattr(repairs, "active_repairs", lambda owners: {t for t in live if t.startswith("green-") or t in owners})
    monkeypatch.setattr(repairs, "author", lambda repo, pr: f"writer{pr['number']}")
    fleet = _FakeFleetNotifier()
    main = SignalReading("main:public", ReadingStatus.BREACHED, "check_failed", HEAD)
    deploy = replace(main, subject="publication:public:23", detail={"run": 41, "attempt": 1})
    opened = [replace(main, subject=f"pr:public:{i}", detail={"pr": {"number": i}}) for i in (1, 2, 3)]
    monkeypatch.setattr(checks, "_collect", lambda key: opened if key == "public" else [])
    started = []

    def launch(case, reading):
        name = repairs.task_name(case)
        live.add(name)
        started.append(case.subject)
        return HandlerOutcome("acted", "repair_started", evidence_ref=name, metadata={"owner": name})

    monkeypatch.setattr(repairs, "launch", launch)
    now = datetime.now(UTC)

    def tick(minutes):
        result = run_tick(registry, state_dir=tmp_path, conn_factory=connect,
                          now_fn=lambda: now + timedelta(minutes=minutes), fleet_notifier=fleet,
                          owner_notifier=_FakeOwnerNotifier(), heartbeat_fn=lambda: (True, "ok"))
        assert result.status == "ok" and not result.circuits_tripped

    tick(0)
    assert {row["recipient"] for row in fleet.sent} == live
    opened.extend([main, deploy])
    tick(5)
    assert started == ["main:public"]
    opened[-2] = replace(main, status=ReadingStatus.UNKNOWN, evidence_ref=None)
    tick(10)
    opened[-2] = replace(main, status=ReadingStatus.CLEAR, evidence_ref="c" * 40)
    tick(15)
    tick(20)
    assert started == ["main:public"]
    from lu_machinery.ops import page_runner
    live.difference_update(set(live) - {"writer1", "writer2", "writer3"})
    monkeypatch.setattr(page_runner, "_found", lambda batch, name: {"task_id": name, "status": "done"})
    tick(25)
    assert started == ["main:public"]
    opened[-1] = replace(deploy, detail={"run": 41, "attempt": 2})
    tick(30)
    assert started == ["main:public", "publication:public:23"]


def test_blind_detector_alerts_coordinator_once_without_start_or_false_recovery(
        signals_pg, tmp_path, monkeypatch):  # noqa: F811
    registry = _slice1_registry(SIGNAL)
    connect = _conn_factory(signals_pg["service_dsn"])
    monkeypatch.setattr(ledger, "connect_ledger", connect)
    fleet, owner = _FakeFleetNotifier(), _FakeOwnerNotifier()
    now = datetime.now(UTC)

    def offline(repo):
        raise TimeoutError

    monkeypatch.setattr(checks, "_collect", offline)
    for minute in (0, 5, 10, 15):
        result = run_tick(registry, state_dir=tmp_path, conn_factory=connect,
                          now_fn=lambda minute=minute: now + timedelta(minutes=minute), fleet_notifier=fleet,
                          owner_notifier=owner, heartbeat_fn=lambda: (True, "ok"))
        assert result.unknown_sources == 1 and not result.circuits_tripped
        assert len(fleet.sent) == int(minute >= 10)
    assert [row["recipient"] for row in fleet.sent] == ["claude-cto"] and not owner.sent


def test_last_refused_start_hands_off_to_coordinator_instead_of_silent_exhaustion(monkeypatch):
    from tests.ops.test_green_checks import incident

    spec = _slice1_registry(SIGNAL).signals[0]
    case = replace(incident("main:public"), owner="cto", action_attempts=spec.limits.attempts - 1)
    row = SignalReading(case.subject, ReadingStatus.BREACHED, "check_failed", HEAD)
    monkeypatch.setattr(repairs, "launch", lambda *args: HandlerOutcome("refused", "no_verified_files"))
    fleet = _FakeFleetNotifier()
    result = repairs.repair(spec=spec, case=case, reading=row, fleet_notifier=fleet,
                            operation_key=f"{SIGNAL}:{case.occurrence_id}:act:a{spec.limits.attempts}")
    assert [message["recipient"] for message in fleet.sent] == ["claude-cto"]
    assert result.evidence_ref and case.case_ref in fleet.sent[0]["body"]


def test_settled_nightly_waits_for_a_different_run_and_partial_loss_alerts_once(
        signals_pg, tmp_path, monkeypatch):  # noqa: F811
    from lu_machinery.ops import page_runner
    from tests.ops.test_green_checks import run

    registry = _slice1_registry(SIGNAL)
    connect = _conn_factory(signals_pg["service_dsn"])
    monkeypatch.setattr(ledger, "connect_ledger", connect)
    monkeypatch.setattr(repairs, "active_repairs", lambda owners: set())
    monkeypatch.setattr(page_runner, "_found", lambda batch, name: {"task_id": name, "status": "done"})
    fleet, owner = _FakeFleetNotifier(), _FakeOwnerNotifier()
    started = []

    def launch(case, reading):
        name = repairs.task_name(case)
        started.append(reading.detail["run"])
        return HandlerOutcome("acted", "repair_started", evidence_ref=name, metadata={"owner": name})

    monkeypatch.setattr(repairs, "launch", launch)
    now = datetime.now(UTC)
    rows = [checks._unknown("main:machinery"), checks._unknown("pr:machinery")]
    monkeypatch.setattr(checks, "_collect", lambda key: rows if key == "machinery" else [])
    for minute, number in ((0, 41), (30, 41), (1440, 42)):
        rows[2:] = checks.workflows("machinery", "nightly", [run(number, "failure")])
        result = run_tick(registry, state_dir=tmp_path, conn_factory=connect,
                          now_fn=lambda minute=minute: now + timedelta(minutes=minute), fleet_notifier=fleet,
                          owner_notifier=owner, heartbeat_fn=lambda: (True, "ok"))
        assert not result.circuits_tripped
    assert started == [41, 42]
    assert [row["recipient"] for row in fleet.sent] == ["claude-cto"] and not owner.sent
    assert result.unknown_sources == 1


def test_admission_holds_keep_cooldown_but_do_not_exhaust_the_only_repair(
        signals_pg, tmp_path, monkeypatch):  # noqa: F811
    registry = _slice1_registry(SIGNAL)
    connect = _conn_factory(signals_pg["service_dsn"])
    monkeypatch.setattr(ledger, "connect_ledger", connect)
    monkeypatch.setattr(repairs, "active_repairs", lambda owners: set())
    row = SignalReading("main:public", ReadingStatus.BREACHED, "check_failed", HEAD)
    monkeypatch.setattr(checks, "_collect", lambda key: [row] if key == "public" else [])
    fleet = _FakeFleetNotifier()
    started = []
    calls = []

    def launch(case, reading):
        name = repairs.task_name(case)
        calls.append(name)
        if len(calls) <= 12:
            return HandlerOutcome("refused", "admission_held")
        started.append(name)
        return HandlerOutcome("acted", "repair_started", evidence_ref=name, metadata={"owner": name})

    monkeypatch.setattr(repairs, "launch", launch)
    now = datetime.now(UTC)
    for seconds in (0, 1, *range(300, 3601, 300)):
        result = run_tick(registry, state_dir=tmp_path, conn_factory=connect,
                          now_fn=lambda seconds=seconds: now + timedelta(seconds=seconds),
                          fleet_notifier=fleet, owner_notifier=_FakeOwnerNotifier(), heartbeat_fn=lambda: (True, "ok"))
        assert not result.circuits_tripped
    assert started == [calls[0]] and len(set(calls)) == 1
    with connect() as conn:
        case, = ledger.list_open_cases(conn, signal_id=SIGNAL)
        assert case.action_attempts == 1 and case.last_acted_at == now + timedelta(hours=1)


@pytest.mark.parametrize(("status", "reason", "spent", "expected"), [
    # Same run, pending, green, next run, next attempt, same branch head, new branch head.
    ("waiting", None, False, ("launch", "wait", "resolve", "launch", "launch", "launch", "launch")),
    ("running", None, False, ("wait", "wait", "resolve", "wait", "wait", "wait", "wait")),
    ("done", None, False, ("wait", "wait", "resolve", "launch", "launch", "handoff", "launch")),
    ("no_deliverable", "no_commits_no_changes", False,
     ("wait", "wait", "resolve", "launch", "launch", "handoff", "launch")),
    ("no_deliverable", "no_commits", False,
     ("launch", "wait", "resolve", "launch", "launch", "launch", "launch")),
    ("crashed", None, False, ("launch", "wait", "resolve", "launch", "launch", "launch", "launch")),
    ("blocked", "person_needed", False, ("wait", "wait", "resolve", "launch", "launch", "wait", "launch")),
    ("failed", None, True, ("handoff", "wait", "resolve", "handoff", "handoff", "handoff", "handoff")),
])
def test_repair_table_prevents_duplicate_workers_and_silent_exhaustion(status, reason, spent, expected, monkeypatch):
    from lu_machinery.ops import page_runner
    from tests.ops.test_green_checks import NOW, incident

    limit = _slice1_registry(SIGNAL).signals[0].limits.attempts
    case = replace(incident("nightly:public:23"), owner="green-occ-1",
                   last_acted_at=None if status == "waiting" else NOW, action_attempts=limit if spent else 1)
    active = {"green-occ-1"} if status == "running" else set()
    request = reason == "person_needed"
    record = {"status": "failed" if request else status, "no_deliverable_reason": reason, "task_id": case.owner}
    monkeypatch.setattr(page_runner, "_found", lambda batch, name: record)
    monkeypatch.setattr(repairs, "diagnosis", lambda case: Diagnosis(need="login" if request else "none"))
    sent = {"person_needed"} if request else set()
    row = SignalReading(case.subject, ReadingStatus.BREACHED, "check_failed", HEAD,
                        detail={"run": 41, "attempt": 1, "assigned_run": (41, 1), "sent": sent})
    events = (row, replace(row, status=ReadingStatus.UNKNOWN), replace(row, status=ReadingStatus.CLEAR),
              replace(row, detail={**row.detail, "run": 42}), replace(row, detail={**row.detail, "attempt": 2}))
    branch = replace(row, subject="main:public", detail={"assigned_head": HEAD, "sent": sent})
    events += (branch, replace(branch, evidence_ref="c" * 40))
    assert tuple(repairs.decision(replace(case, subject=event.subject), event, active, limit)[0]
                 for event in events) == expected


def test_pending_preserves_revert_receipt_and_exhausted_worker_death_hands_off_once(
        signals_pg, tmp_path, monkeypatch):  # noqa: F811
    registry = _slice1_registry(SIGNAL)
    spec, = registry.signals
    registry = replace(registry, signals=(replace(spec, limits=replace(spec.limits, attempts=3)),))
    connect = _conn_factory(signals_pg["service_dsn"])
    monkeypatch.setattr(ledger, "connect_ledger", connect)
    live = set()
    monkeypatch.setattr(repairs, "active_repairs", lambda owners: live)
    main = SignalReading("main:public", ReadingStatus.BREACHED, "check_failed", HEAD)
    opened = [main]
    monkeypatch.setattr(checks, "_collect", lambda key: opened if key == "public" else [])
    from lu_machinery.ops import page_runner
    monkeypatch.setattr(page_runner, "_found", lambda batch, name: {"task_id": name, "status": "failed"})
    monkeypatch.setattr(repairs, "diagnosis", lambda case: Diagnosis())
    fleet = _FakeFleetNotifier()
    starts = []

    def launch(case, reading):
        name = repairs.task_name(case)
        starts.append(name)
        live.add(name)
        return HandlerOutcome("acted", "repair_started", evidence_ref=name, metadata={"owner": name})

    monkeypatch.setattr(repairs, "launch", launch)
    now = datetime.now(UTC)
    for minute in (0, 30, 35, 40, 45, 50, 55):
        opened[0] = replace(main, status=ReadingStatus.UNKNOWN) if minute == 35 else main
        if minute in (45, 50):
            live.clear()
        result = run_tick(registry, state_dir=tmp_path, conn_factory=connect,
                          now_fn=lambda minute=minute: now + timedelta(minutes=minute), fleet_notifier=fleet,
                          owner_notifier=_FakeOwnerNotifier(), heartbeat_fn=lambda: (True, "ok"))
        assert not result.circuits_tripped
    assert len(starts) == 2 and [row["recipient"] for row in fleet.sent] == [starts[0], "claude-cto"]


def test_same_red_branch_after_clean_exit_hands_off_once_then_new_head_gets_successor(
        signals_pg, tmp_path, monkeypatch):  # noqa: F811
    from lu_machinery.ops import page_runner

    registry = _slice1_registry(SIGNAL)
    connect = _conn_factory(signals_pg["service_dsn"])
    monkeypatch.setattr(ledger, "connect_ledger", connect)
    monkeypatch.setattr(repairs, "active_repairs", lambda owners: set())
    monkeypatch.setattr(repairs, "diagnosis", lambda case: Diagnosis())
    monkeypatch.setattr(page_runner, "_found", lambda batch, name: {"task_id": name, "status": "done"})
    opened = [SignalReading("main:public", ReadingStatus.BREACHED, "check_failed", HEAD)]
    monkeypatch.setattr(checks, "_collect", lambda key: opened if key == "public" else [])
    fleet = _FakeFleetNotifier()
    starts = []

    def launch(case, reading):
        name = repairs.task_name(case)
        starts.append(reading.evidence_ref)
        return HandlerOutcome("acted", "repair_started", evidence_ref=name, metadata={"owner": name})

    monkeypatch.setattr(repairs, "launch", launch)
    now = datetime.now(UTC)
    for minute in (0, 5, 10, 15):
        if minute == 15:
            opened[0] = replace(opened[0], evidence_ref="c" * 40)
        result = run_tick(registry, state_dir=tmp_path, conn_factory=connect,
                          now_fn=lambda minute=minute: now + timedelta(minutes=minute), fleet_notifier=fleet,
                          owner_notifier=_FakeOwnerNotifier(), heartbeat_fn=lambda: (True, "ok"))
        assert not result.circuits_tripped
    assert starts == [HEAD, "c" * 40] and [row["recipient"] for row in fleet.sent] == ["claude-cto"]


@pytest.mark.parametrize("first", ["in_progress", "rest_late", "main_pending", "graphql_late", "after_main", "reverse_clean"])
def test_one_worker_for_either_arrival_order_of_a_main_and_workflow_failure(
        first, signals_pg, tmp_path, monkeypatch):  # noqa: F811
    from lu_machinery.ops import page_runner
    from tests.ops.test_green_checks import run

    registry = _slice1_registry(SIGNAL)
    connect = _conn_factory(signals_pg["service_dsn"])
    monkeypatch.setattr(ledger, "connect_ledger", connect)
    live = set()
    monkeypatch.setattr(repairs, "active_repairs", lambda owners: live)
    monkeypatch.setattr(repairs, "diagnosis", lambda case: Diagnosis())
    monkeypatch.setattr(page_runner, "_found", lambda batch, name: {"task_id": name, "status": "done"})
    opened = []
    monkeypatch.setattr(checks, "_collect", lambda key: opened if key == "public" else [])
    fleet = _FakeFleetNotifier()
    starts = []

    def launch(case, reading):
        name = repairs.task_name(case)
        starts.append(case.subject)
        live.add(name)
        return HandlerOutcome("acted", "repair_started", evidence_ref=name, metadata={"owner": name})

    monkeypatch.setattr(repairs, "launch", launch)
    now = datetime.now(UTC)
    main = SignalReading("main:public", ReadingStatus.BREACHED, "check_failed", HEAD)
    job = dict(run(41, "failure"), head_sha=HEAD)
    failed, = checks.workflows("public", "nightly", [job])
    pending, = checks.workflows("public", "nightly", [dict(job, status="in_progress", conclusion=None)])
    for minute in (0, 5, 20, 25, 30):
        opened[:] = [main, failed]
        if minute == 0:
            if first == "in_progress":
                opened[1] = pending
            elif first in {"rest_late", "after_main"}:
                opened[1] = checks._unknown("nightly:public")
            elif first == "graphql_late":
                opened[0] = checks._unknown("main:public")
            else:
                opened[0] = replace(main, status=ReadingStatus.UNKNOWN)
        if minute >= 20 or (minute == 5 and first == "after_main"):
            opened[0] = replace(main, status=ReadingStatus.CLEAR, evidence_ref="c" * 40)
        if first == "after_main" and minute == 5:
            opened[1] = pending
        if minute == 25:
            live.clear()
            if first == "reverse_clean":
                opened[0] = main
        if minute == 30:
            opened[1] = replace(failed, detail={"run": 42, "attempt": 1})
        result = run_tick(registry, state_dir=tmp_path, conn_factory=connect,
                          now_fn=lambda minute=minute: now + timedelta(minutes=minute), fleet_notifier=fleet,
                          owner_notifier=_FakeOwnerNotifier(), heartbeat_fn=lambda: (True, "ok"))
        assert not result.circuits_tripped
        assert len(starts) == (2 if minute == 30 else 1)
