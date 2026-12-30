"""telemetry-event.v2 emitter and the dispatcher store's settlement emission (TRACETEL-1128 Slice 2)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery import host_context
from lu_machinery.api import occupancy_local
from lu_machinery.dispatcher import store
from lu_machinery.dispatcher.types import StartRefusal
from lu_machinery.orchestration.fleet_repos import FleetRepo
from lu_machinery.telemetry import emit as emit_mod
from lu_machinery.telemetry import query, reader

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
REPOS = {
    "pub": FleetRepo(key="pub", github="example-org/pub", local_name="pub", role="public-labs"),
    "priv": FleetRepo(key="priv", github="example-org/priv", local_name="priv", role="private-labs"),
}
KIB = 1024
MIB = 1024 * KIB


class FakeDisk:
    """Free space that shrinks by the blocks of every directory and file of the telemetry tree, like a filesystem."""

    def __init__(self, events_root: Path, start: int, total: int = 100 * MIB, block: int = 4 * KIB) -> None:
        self.events_root, self.start, self.total, self.block = events_root, start, total, block

    def __call__(self, _path: Path) -> emit_mod.DiskSpace:
        telemetry = self.events_root.parent  # every directory takes one block, every file its rounded-up size
        entries = [telemetry, *telemetry.rglob("*")] if telemetry.is_dir() else []
        used = sum(max(1, -(-p.stat().st_size // self.block)) * self.block if p.is_file() else self.block for p in entries)
        return emit_mod.DiskSpace(available=self.start - used, total=self.total)


@pytest.fixture
def batch_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "state"
    tasks = state / "batch_state" / "tasks"
    tasks.mkdir(parents=True)
    state.chmod(0o700)
    monkeypatch.setenv("LU_STATE_ROOT", str(state))
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(emit_mod, "disk_space", lambda _p: emit_mod.DiskSpace(available=50 * 1024 * MIB,
                                                                               total=100 * 1024 * MIB))
    return tasks.parent


@pytest.fixture
def projected_binding(batch_state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    binding = tmp_path / "projected.json"
    binding.write_text(json.dumps({
        "schema": "machinery.sandbox-state.v1", "state_root": str(batch_state.parent), "host_id": "host-alpha",
    }), encoding="utf-8")
    for name, path in host_context._state_assertions(batch_state.parent).items():
        monkeypatch.setenv(name, str(path))
    monkeypatch.setenv(host_context.CONTEXT_ENV, str(binding))
    return binding


def _limits(**overrides: int | float) -> emit_mod.EventLogLimits:
    values = {"reserve_fraction": 0.0, "reserve_floor_bytes": 1 * MIB, "scope_bytes": 1 * MIB,
              "segment_bytes": 512 * KIB, "slack_bytes": 64 * KIB, **overrides}
    return emit_mod.EventLogLimits(**values)


def _record(task_id: str = "task-a", nonce: str = "a" * 32, repo: str | None = "pub", **extra) -> dict:
    return {"task_id": task_id, "run_nonce": nonce, "status": "done", "repo": repo, "agent": "claude",
            "model": "claude-opus-5-5", "effort": "high", "mode": "workspace-write", "duration_s": 12.5, **extra}


def _counters(batch_state: Path, scope: str) -> dict:
    return json.loads((emit_mod.events_root(batch_state) / scope / emit_mod.COUNTERS_FILE).read_text())


def _segment(batch_state: Path, scope: str, day: datetime = NOW) -> Path:
    return emit_mod.events_root(batch_state) / scope / f"{day:%Y-%m-%d}.jsonl"


def test_event_emitted_without_its_server(
    batch_state: Path, monkeypatch: pytest.MonkeyPatch, projected_binding: Path,
) -> None:
    monkeypatch.setenv("LU_MONITOR_HOST_ID", "host-beta")
    monkeypatch.setenv("LU_TELEMETRY_EVENTS_DIR", str(emit_mod.events_root(batch_state)))
    emit_mod.emit_event("fixture", {"host_id": "host-beta"})
    assert emit_mod.emit_settlement(_record(), batch_state) == "written"

    review = emit_mod.review_round_event(
        _record(), pr=1, reviewed_sha="b" * 40, review_round=1, verdict="APPROVED", now=NOW, repos=REPOS,
    )
    assert emit_mod.emit_v2(review, batch_state) == "written"

    legacy = next(emit_mod.events_root(batch_state).glob("*.jsonl"))
    assert json.loads(legacy.read_text())["host_id"] == "host-alpha"
    assert [event["host_id"] for event in reader.events(batch_state, "public", today=NOW, repos=REPOS)] == [
        "host-alpha", "host-alpha",
    ]
    row = json.loads(projected_binding.read_text())
    row.pop("host_id")
    projected_binding.write_text(json.dumps(row), encoding="utf-8")
    assert emit_mod.emit_v2(review, batch_state) == "written"
    projected_binding.write_text(json.dumps({**row, "host_id": "local"}), encoding="utf-8")
    assert emit_mod.emit_v2(review, batch_state) == "written"
    projected_binding.unlink()
    assert emit_mod.emit_v2(review, batch_state) == "written"
    monkeypatch.delenv(host_context.CONTEXT_ENV)
    monkeypatch.setattr(host_context, "DEFAULT_PATH", projected_binding)
    assert emit_mod.emit_v2(review, batch_state) == "written"
    assert [event["host_id"] for event in reader.events(batch_state, "public", today=NOW, repos=REPOS)] == [
        "host-alpha", "host-alpha", "host-beta", "unknown", "unknown", "host-beta",
    ]


@pytest.fixture
def service_without_host_id(projected_binding: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """The deployed shape: a host binding with no ``host_id``, no ``LU_MONITOR_HOST_ID`` and no occupancy map."""
    row = json.loads(projected_binding.read_text())
    row.pop("host_id")
    projected_binding.write_text(json.dumps(row), encoding="utf-8")
    for name in ("LU_MONITOR_HOST_ID", occupancy_local.ENV_DRIVER_HOST_ID, "MONITOR_OCCUPANCY_HOST_IDS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(occupancy_local, "empty_map_api_host_opaque", lambda: "host-gamma")
    return "host-gamma"


def _fresh_segment_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Parametrized cases write same-sized segments at a reused path within one clock tick; the process-wide segment
    cache keys on (path, device, inode, size, mtime), so a case could read the previous case's events."""
    monkeypatch.setattr(reader, "_SEGMENTS", reader._SegmentCache())


def _emit_group(group: str, batch_state: Path) -> None:
    head = "a" * 40
    if group == "dispatch-settlement":
        path = store.record_path("read-only")
        store._write(path, {"schema_version": 2, **_record("read-only"), "status": "running", "pid": None},
                     exclusive=True)
        store._write(path, {**json.loads(path.read_text()), "status": "done"})
    elif group == "admission-refusal":
        store.record_admission_refusal(None, "claude", {"repo": "pub"}, StartRefusal.CAPACITY, detail="no slot")
    elif group == "review-round":
        emit_mod.emit_v2(emit_mod.review_round_event(_record(), pr=1, reviewed_sha=head, review_round=1,
                                                     verdict="APPROVED", now=NOW, repos=REPOS), batch_state)
    elif group == "ci-result":
        run = {"id": 7, "run_attempt": 1, "head_sha": head, "status": "completed", "conclusion": "failure"}
        emit_mod.emit_v2(emit_mod.ci_result_event(
            repo="pub", visibility="public", pr=5, pr_head_sha=head, runs=[run], tested_sha=None, jobs=None,
            jobs_attempt=None, owners=[], now=NOW, repos=REPOS, run_names_pr=True), batch_state)
    else:
        emit_mod.emit_v2(emit_mod.pr_landed_event(repo="pub", visibility="public", pr=5, head_sha=head,
                                                  merged_at=NOW.isoformat(), timeline=None, attempts=None, now=NOW),
                         batch_state)


@pytest.mark.parametrize("group", ["dispatch-settlement", "admission-refusal", "review-round", "ci-result",
                                   "pr-landed"])
def test_emitter_group_names_its_server_without_a_bound_host_id(
    batch_state: Path, service_without_host_id: str, group: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: an emitter group (dispatcher and worker settlements, admission refusals, verdict recording,
    the merge-queue keeper, merged closeout) writes ``host_id: unknown`` because its process has no host ID in its
    binding or environment, while the driver that started it resolves the server through the launcher identity."""
    _fresh_segment_cache(monkeypatch)
    _emit_group(group, batch_state)
    events = [event for scope in emit_mod.SCOPES for event in reader.events(batch_state, scope, today=NOW, repos=REPOS)]
    assert [event["host_id"] for event in events] == [service_without_host_id]


@pytest.mark.parametrize(("placement", "expected"), [
    ({"placement": {"server": "host-delta"}}, "host-delta"),
    ({"server": "host-delta"}, "host-delta"),
    ({"placement": {"server": "main"}, "server": "main"}, "host-alpha"),
    ({}, "host-alpha"),
    ({"placement": {"server": "peer.example"}}, "unknown"),
])
def test_task_events_name_the_server_the_task_ran_on(
    batch_state: Path, projected_binding: Path, placement: dict, expected: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: a placed task's settlement and review events, written by main, name main (or a server name
    that is no opaque ID) instead of the placement server it ran on; a main run must keep the emitter's ID."""
    _fresh_segment_cache(monkeypatch)
    record = _record(**placement)
    assert emit_mod.emit_settlement(record, batch_state) == "written"
    review = emit_mod.review_round_event(record, pr=1, reviewed_sha="b" * 40, review_round=1, verdict="APPROVED",
                                         now=NOW, repos=REPOS)
    assert emit_mod.emit_v2(review, batch_state) == "written"
    assert [event["host_id"] for event in reader.events(batch_state, "public", today=NOW, repos=REPOS)] == [
        expected, expected]


def test_failed_dispatch_refusal_writes_settlement_event(batch_state: Path, projected_binding: Path) -> None:
    """Defect class: a dispatch refused before start (no supervisor) settles without any settlement event."""
    store.record_admission_refusal(None, "claude", {"repo": "pub", "model": "claude-opus-5-5", "effort": "high"},
                                   StartRefusal.CAPACITY, detail="no slot")
    store.record_admission_refusal(None, "claude", {"repo": "priv"}, StartRefusal.HEADROOM)

    public = reader.settlements(batch_state, "public", today=NOW, repos=REPOS)
    private = reader.settlements(batch_state, "private", today=NOW, repos=REPOS)
    assert [(e["status"], e["never_started_reason"], e["repo"]) for e in public] == [
        ("failed", "admission_capacity", "pub")]
    assert [(e["status"], e["never_started_reason"], e["repo"]) for e in private] == [
        ("failed", "headroom", "priv")]
    assert public[0]["host_id"] == private[0]["host_id"] == "host-alpha"
    record = json.loads((batch_state / "tasks" / f"{public[0]['task_id']}.json").read_text())
    assert record["run_nonce"] == public[0]["run_nonce"]


def test_terminal_write_emits_settlement_and_active_write_does_not(
    batch_state: Path, projected_binding: Path,
) -> None:
    """Defect class: a settled task (done) writes no settlement event, or a still-running write emits one."""
    for mode in ("read-only", "workspace-write"):
        path = store.record_path(mode)
        record = {"schema_version": 2, **_record(mode, mode=mode), "status": "running", "pid": None}
        store._write(path, dict(record), exclusive=True)
    assert reader.settlements(batch_state, "public", today=NOW, repos=REPOS) == []

    for mode in ("read-only", "workspace-write"):
        path = store.record_path(mode)
        record = json.loads(path.read_text())
        if mode == "read-only":
            record.update(agent="codex", codex_exec_rejection_reasons=[
                "exec_launch_failed_os_error_7", "exec_policy_rejected",
            ])
        store._write(path, {**record, "status": "done"})
    events = reader.settlements(batch_state, "public", today=NOW, repos=REPOS)
    assert [(e["task_id"], e["status"], e["model"], e["host_id"]) for e in events] == [
        (mode, "done", "claude-opus-5-5", "host-alpha") for mode in ("read-only", "workspace-write")
    ]
    read = query.open_read(batch_state, query.PUBLIC_CALLER, repos=REPOS)
    timeline = query.trace(read, "read-only")["result"]["timeline"]
    assert [(entry["outcome"], entry["codex_exec_rejection_reasons"]) for entry in timeline] == [
        ("ok", ["exec_launch_failed_os_error_7", "exec_policy_rejected"]),
    ]
    assert "codex_exec_rejection_reasons" not in query.trace(read, "workspace-write")["result"]["timeline"][0]


def test_unallowlisted_key_is_rejected_and_counted(batch_state: Path) -> None:
    """Defect class: an event carrying a key outside the allowlist (a path, an excerpt) reaches the shared log."""
    event = emit_mod.settlement_event(_record(), repos=REPOS)
    event["cwd"] = "/somewhere/private"

    assert emit_mod.append_event(batch_state, event) == "invalid"

    assert not _segment(batch_state, "public").exists()
    assert not _segment(batch_state, "private").exists()
    assert _counters(batch_state, "private")["dropped"]["invalid"] == 1
    assert emit_mod.validate_event(event) == "unallowlisted_key"
    assert emit_mod.validate_event(emit_mod.settlement_event(_record(), repos=REPOS)) is None
    invalid_reason = emit_mod.settlement_event(_record(
        agent="codex", codex_exec_rejection_reasons=["fixture-private-command"],
    ), repos=REPOS)
    assert invalid_reason["codex_exec_rejection_reasons"] is None
    assert invalid_reason["invalid_fields"] == ["codex_exec_rejection_reasons"]
    assert "fixture-private-command" not in json.dumps(invalid_reason)


@pytest.mark.parametrize(("field", "value"), [
    ("ts", "2026-13-01T00:00:00+00:00"),
    ("ts", "2026-11-28T12:00:00+01:00"),
    ("ts", "\u0662\u0660\u0662\u0666-11-28T12:00:00+00:00"),
    ("status", "running"),
    ("visibility", "shared"),
    ("task_id", "../escape"),
    ("pr", True),
    ("duration_s", float("nan")),
])
def test_out_of_contract_values_are_rejected(field: str, value: object) -> None:
    """Defect class: an event value outside its bounded contract (bad time, status, scope, id) passes validation."""
    event = {**emit_mod.settlement_event(_record(), repos=REPOS), field: value}
    assert emit_mod.validate_event(event) == f"bad_{field}"


def test_invalid_source_fields_are_nulled_and_named(batch_state: Path) -> None:
    """Defect class: a free-text record field (a model string with a path) is copied into the event."""
    event = emit_mod.settlement_event(_record(model="/home/x/model", pr="12", pinned_head="nothex"), repos=REPOS)
    assert (event["model"], event["pr"], event["pinned_head"]) == (None, 12, None)
    assert event["invalid_fields"] == ["model", "pinned_head"]
    assert emit_mod.validate_event(event) is None


@pytest.mark.parametrize(("record", "expected"), [
    ({"repo": "pub"}, "public"),
    ({"repo": "pub", "repository": "Example-Org/pub"}, "public"),
    ({"repo": None}, "private"),
    ({"repo": "unknown-key"}, "private"),
    ({"repo": "priv"}, "private"),
    ({"repo": "pub", "data_class": "anything"}, "private"),
    ({"repo": "pub", "repository": "example-org/priv"}, "private"),
    ({"repo": "pub", "options": {"repo": "priv"}}, "private"),
    ({"repo": ["pub"]}, "private"),
    ({"repository": "example-org/nope"}, "private"),
])
def test_visibility_fails_closed(record: dict, expected: str) -> None:
    """Defect class: an unclassified, private or contradictory record is classified public."""
    assert emit_mod.record_visibility(record, REPOS) == expected


def test_unreadable_registry_classifies_private(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: an unreadable repository registry lets a record default to public."""
    def broken():
        raise OSError("registry unreadable")

    monkeypatch.setattr(emit_mod, "load_fleet_repos", broken)
    assert emit_mod.record_visibility({"repo": "pub"}) == "private"


def test_oversize_record_dropped_and_counted_in_its_scope(batch_state: Path) -> None:
    """Defect class: a record above the per-event bound is written, or its drop is invisible."""
    event = emit_mod.settlement_event(_record(), repos=REPOS)
    assert emit_mod.append_event(batch_state, event, limits=_limits(record_bytes=64)) == "oversize"
    assert not _segment(batch_state, "public").exists()
    assert _counters(batch_state, "public")["dropped"]["oversize"] == 1


def test_scope_cap_evicts_oldest_segment_of_that_scope_only(batch_state: Path) -> None:
    """Defect class: cap saturation grows the log without bound, or private writes evict public segments."""
    limits = _limits(scope_bytes=6 * KIB + 200, segment_bytes=8 * KIB)
    root = emit_mod.events_root(batch_state)
    for scope in ("public", "private"):
        (root / scope).mkdir(parents=True, exist_ok=True)
        for days in (3, 2):
            _segment(batch_state, scope, NOW - timedelta(days=days)).write_bytes(b"x" * 3 * KIB + b"\n")
    public_before = sorted(p.name for p in (root / "public").iterdir())

    event = emit_mod.settlement_event(_record(repo="priv"), repos=REPOS)
    assert emit_mod.append_event(batch_state, event, limits=limits) == "written"

    assert sorted(p.name for p in (root / "public").iterdir()) == public_before
    assert not _segment(batch_state, "private", NOW - timedelta(days=3)).exists()  # oldest private evicted
    assert _segment(batch_state, "private", NOW - timedelta(days=2)).exists()
    assert sum(p.stat().st_size for p in (root / "private").glob("*.jsonl")) <= limits.scope_bytes


def test_full_daily_segment_drops_and_counts(batch_state: Path) -> None:
    """Defect class: a daily segment grows past its bound."""
    limits = _limits(segment_bytes=2 * KIB)
    segment = _segment(batch_state, "public")
    segment.parent.mkdir(parents=True)
    segment.write_bytes(b"y" * (2 * KIB - 10) + b"\n")
    event = emit_mod.settlement_event(_record(), repos=REPOS)

    assert emit_mod.append_event(batch_state, event, limits=limits) == "segment_full"
    assert segment.stat().st_size == 2 * KIB - 9
    assert _counters(batch_state, "public")["dropped"]["segment_full"] == 1


def test_retention_evicts_expired_days_but_keeps_the_oldest_utc_day_readable(batch_state: Path) -> None:
    """A rolling cutoff can lose midnight on the oldest day or leave an extra day's segment on disk."""
    for age in (31, 30, 29, 0):
        at = (NOW - timedelta(days=age)).replace(hour=0) if age else NOW
        event = emit_mod.settlement_event(_record(f"task-{age}"), now=at, repos=REPOS)
        assert emit_mod.append_event(batch_state, event, now=at) == "written"

    for age in (31, 30):
        assert not _segment(batch_state, "public", NOW - timedelta(days=age)).exists()
    read = query.open_read(batch_state, query.PUBLIC_CALLER, repos=REPOS)
    assert query.trace(read, "task-29")["result"]["timeline"][0]["task_id"] == "task-29"


def test_scope_cap_does_not_evict_a_busy_month_early(batch_state: Path) -> None:
    """A small byte cap can shorten retention even when each day fits its segment."""
    # Sparse files model 30 days above the measured 4.7 MB peak without writing all those bytes.
    _segment(batch_state, "public").parent.mkdir(parents=True)
    for age in range(30):
        with _segment(batch_state, "public", NOW - timedelta(days=age)).open("wb") as stream:
            stream.truncate(6 * MIB)
    assert emit_mod.append_event(batch_state, emit_mod.settlement_event(_record(), repos=REPOS)) == "written"
    assert reader.complete_from(batch_state, ["public"]) == (NOW - timedelta(days=29)).date().isoformat()


def test_reserve_saturation_drops_and_counts(batch_state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: an append at the host free-space reserve consumes reserve space."""
    event = emit_mod.settlement_event(_record(), repos=REPOS)
    assert emit_mod.append_event(batch_state, event, limits=_limits()) == "written"
    size = _segment(batch_state, "public").stat().st_size
    monkeypatch.setattr(emit_mod, "disk_space", lambda _p: emit_mod.DiskSpace(available=1 * MIB, total=100 * MIB))

    assert emit_mod.append_event(batch_state, event, limits=_limits()) == "reserve"
    assert _segment(batch_state, "public").stat().st_size == size
    assert _counters(batch_state, "public")["dropped"]["reserve"] == 1


def test_uncountable_first_reserve_drop_never_reads_as_a_complete_log(
    batch_state: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: the first append to a scope is refused for the reserve, the reserve also refuses creating its
    counters, and the query then reads the scope as zero loss and its window as complete."""
    from lu_machinery.telemetry import query

    monkeypatch.setattr(emit_mod, "disk_space", lambda _p: emit_mod.DiskSpace(available=1 * MIB, total=100 * MIB))
    event = emit_mod.settlement_event(_record(), repos=REPOS)
    assert emit_mod.append_event(batch_state, event, limits=_limits()) == "reserve"
    assert not (emit_mod.events_root(batch_state) / "public" / emit_mod.COUNTERS_FILE).exists()

    def denominators() -> dict:
        return query.errors(query.open_read(batch_state, query.PUBLIC_CALLER, repos=REPOS), hours=1)["denominators"]

    assert (denominators()["log_loss"], denominators()["log_complete"]) == ({"public": None}, False)
    # Space recovers and a later event creates the counters: the window holding the uncounted drop stays incomplete.
    monkeypatch.setattr(emit_mod, "disk_space", lambda _p: emit_mod.DiskSpace(available=50 * 1024 * MIB,
                                                                               total=100 * 1024 * MIB))
    later = emit_mod.settlement_event(_record("task-b", "b" * 32), repos=REPOS)
    assert emit_mod.append_event(batch_state, later, limits=_limits()) == "written"
    began = (query._now() - timedelta(minutes=30)).timestamp()  # counting began inside the one-hour window
    os.utime(emit_mod.events_root(batch_state) / "public" / emit_mod.COUNTERS_FILE, (began, began))
    assert (denominators()["log_loss"]["public"]["dropped"], denominators()["log_complete"]) == ({}, False)


def test_private_append_near_reserve_never_turns_public_append_into_drop(
        batch_state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a private append spends shared free space so the same public append registers a drop."""
    limits = _limits()
    public_event = emit_mod.settlement_event(_record("task-pub"), repos=REPOS)
    private_event = emit_mod.settlement_event(_record("task-priv", repo="priv"), repos=REPOS)
    line = len(json.dumps(public_event, sort_keys=True, separators=(",", ":"))) + 2
    # Just enough for the public append (its blocks; new segment, counters, three directories) plus a little.
    start = limits.reserve_floor_bytes + -(-line // 4096) * 4096 + 5 * 4096 + 2048

    results = {}
    for case in ("without_private", "with_private"):
        state = tmp_path / case / "batch_state"
        state.mkdir(parents=True)
        monkeypatch.setattr(emit_mod, "disk_space", FakeDisk(emit_mod.events_root(state), start))
        if case == "with_private":
            results["private"] = emit_mod.append_event(state, private_event, limits=limits)
        results[case] = emit_mod.append_event(state, public_event, limits=limits)
        public_dir = emit_mod.events_root(state) / "public"
        results[f"{case}_files"] = {p.name: p.read_bytes() for p in public_dir.iterdir()} if public_dir.is_dir() else {}

    assert results["without_private"] == results["with_private"] == "written"
    assert results["without_private_files"] == results["with_private_files"]
    assert results["private"] == "reserve"  # the private append kept the public headroom back
    # The refused private append spent nothing: no directory, segment or counters file.
    assert not (tmp_path / "with_private" / "batch_state" / "telemetry" / "events" / "private").exists()


def test_torn_fragment_is_isolated_on_its_own_line(batch_state: Path) -> None:
    """Defect class: an append after a torn earlier write joins the fragment, corrupting the new record."""
    segment = _segment(batch_state, "public")
    segment.parent.mkdir(parents=True)
    segment.write_bytes(b'{"schema":"telemetry-event.v2","tor')

    assert emit_mod.append_event(batch_state, emit_mod.settlement_event(_record(), repos=REPOS)) == "written"
    (event,) = reader.settlements(batch_state, "public", today=NOW, repos=REPOS)
    assert event["task_id"] == "task-a"
    assert segment.read_bytes().split(b"\n")[0] == b'{"schema":"telemetry-event.v2","tor'


def test_short_write_is_truncated_back_and_counted(batch_state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: a short append (disk full) leaves this append's own fragment in the segment."""
    event = emit_mod.settlement_event(_record(), repos=REPOS)
    assert emit_mod.append_event(batch_state, event) == "written"
    size = _segment(batch_state, "public").stat().st_size

    def short_write(fd: int, data: bytes) -> int:
        return os.write(fd, data[: len(data) // 2])

    monkeypatch.setattr(emit_mod, "_os_write", short_write)
    assert emit_mod.append_event(batch_state, emit_mod.settlement_event(_record("task-b"), repos=REPOS)) == \
        "write_error"
    assert _segment(batch_state, "public").stat().st_size == size
    assert _counters(batch_state, "public")["dropped"]["write_error"] == 1


@pytest.mark.parametrize("planted", [False, True])
@pytest.mark.parametrize("level", ["telemetry", "telemetry/events", "telemetry/events/public",
                                   "telemetry/events/private"])
def test_symlinked_directory_level_is_refused(batch_state: Path, tmp_path: Path, level: str, planted: bool) -> None:
    """Defect class: an append or a drop count resolves through a planted directory symlink at any level below the
    batch state, creating directories or overwriting counters outside the event log."""
    outside = tmp_path / "outside-dir"
    outside.mkdir()
    if planted:  # valid counters wherever the link could lead an append or a drop count
        for prefix in ("", "events/"):
            for scope in ("public", "private"):
                target = outside / prefix / scope / emit_mod.COUNTERS_FILE
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(emit_mod._zero_counters()))
        (outside / emit_mod.COUNTERS_FILE).write_text(json.dumps(emit_mod._zero_counters()))
    before = sorted((p.relative_to(outside).as_posix(), p.read_bytes() if p.is_file() else None)
                    for p in outside.rglob("*"))
    link = batch_state / level
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside, target_is_directory=True)
    scope = "private" if level.endswith("private") else "public"
    good = emit_mod.settlement_event(_record(repo="priv" if scope == "private" else "pub"), repos=REPOS)

    assert emit_mod.append_event(batch_state, good) == "error"
    # An invalid event counts privately; a public link still refuses it (the public headroom is unmeasurable).
    assert emit_mod.append_event(batch_state, {**good, "cwd": "/x"}) == "error"
    assert sorted((p.relative_to(outside).as_posix(), p.read_bytes() if p.is_file() else None)
                  for p in outside.rglob("*")) == before


def test_symlinked_segment_is_refused(batch_state: Path, tmp_path: Path) -> None:
    """Defect class: the append follows a planted symlink and writes outside the event log."""
    target = tmp_path / "outside.txt"
    target.write_bytes(b"keep\n")
    segment = _segment(batch_state, "public")
    segment.parent.mkdir(parents=True)
    segment.symlink_to(target)

    assert emit_mod.append_event(batch_state, emit_mod.settlement_event(_record(), repos=REPOS)) == "error"
    assert target.read_bytes() == b"keep\n"
    assert _counters(batch_state, "public")["emit_errors"] == 1


# --- pr.landed: queue stays and PR CI attempts of a merged PR (#1752) ---------------------------------------------


def test_duplicate_queue_edges_add_no_stay() -> None:
    """Defect class: duplicate timeline edges. A repeated entry while queued and a repeated exit add nothing; the
    stay runs from the first entry to the first exit."""
    timeline = [{"event": "added_to_merge_queue", "created_at": "2026-11-30T09:00:00Z"},
                {"event": "added_to_merge_queue", "created_at": "2026-11-30T09:01:00Z"},
                {"event": "removed_from_merge_queue", "created_at": "2026-11-30T09:05:00Z"},
                {"event": "removed_from_merge_queue", "created_at": "2026-11-30T09:05:00Z"},
                {"event": "commented", "created_at": "not a time"}]
    assert emit_mod.queue_stays(timeline) == ("recorded", [
        {"entered_at": "2026-11-30T09:00:00+00:00", "left_at": "2026-11-30T09:05:00+00:00"}])
    # A removal and a re-entry in the same second (GitHub's timeline has one-second times) keep timeline order.
    requeued = [{"event": "added_to_merge_queue", "created_at": "2026-11-30T09:00:00Z"},
                {"event": "removed_from_merge_queue", "created_at": "2026-11-30T09:05:00Z"},
                {"event": "added_to_merge_queue", "created_at": "2026-11-30T09:05:00Z"},
                {"event": "merged", "created_at": "2026-11-30T09:10:00Z"}]
    assert emit_mod.queue_stays(requeued) == ("recorded", [
        {"entered_at": "2026-11-30T09:00:00+00:00", "left_at": "2026-11-30T09:05:00+00:00"},
        {"entered_at": "2026-11-30T09:05:00+00:00", "left_at": "2026-11-30T09:10:00+00:00"}])


def test_queue_stay_ending_in_a_merge_between_sweeps_is_recorded() -> None:
    """Defect class: missed queue sweeps. A PR that entered the queue and merged with no removal edge (no keeper
    pass in between) still has one closed stay, read from the PR's own timeline; an unreadable timeline is
    missing, never an empty (zero-time) one."""
    timeline = [{"event": "added_to_merge_queue", "created_at": "2026-11-30T09:00:00Z"},
                {"event": "merged", "created_at": "2026-11-30T09:12:00Z"}]
    assert emit_mod.queue_stays(timeline) == ("recorded", [
        {"entered_at": "2026-11-30T09:00:00+00:00", "left_at": "2026-11-30T09:12:00+00:00"}])
    assert emit_mod.queue_stays(None) == ("missing", None)


def test_rerun_attempt_keeps_its_own_start() -> None:
    """Defect class: rerun misbinding. Attempt 2 of a run starts at its own run_started_at, never attempt 1's, and
    a repeated read of one attempt is one attempt."""
    first = {"id": 5, "run_attempt": 1, "head_sha": "a" * 40, "run_started_at": "2026-11-30T09:00:00Z",
             "updated_at": "2026-11-30T09:04:00Z", "status": "completed"}
    second = {**first, "run_attempt": 2, "run_started_at": "2026-11-30T09:10:00Z", "updated_at": "2026-11-30T09:13:00Z"}
    state, attempts = emit_mod.ci_attempts([second, first, first])
    assert state == "recorded"
    assert [(item["run_attempt"], item["started_at"], item["completed_at"]) for item in attempts] == [
        (1, "2026-11-30T09:00:00+00:00", "2026-11-30T09:04:00+00:00"),
        (2, "2026-11-30T09:10:00+00:00", "2026-11-30T09:13:00+00:00")]


def test_side_by_side_workflows_of_many_heads_keep_their_exact_ci_time() -> None:
    """Defect class: a PR with several required workflows per head passes the event's attempt limit, so its CI time
    is lost. Runs that other runs of the same head cover end to end are left out; time that only one run covers,
    another head's run and an unfinished run stay."""
    def run(run_id: int, head: str, start: str, end: str | None) -> dict:
        return {"id": run_id, "run_attempt": 1, "head_sha": head * 40, "run_started_at": f"2026-11-30T{start}Z",
                "updated_at": f"2026-11-30T{end or start}Z", "status": "completed" if end else "in_progress"}

    runs = []
    for index, head in enumerate("abcd"):  # 16 runs: the long one starts last, a chain of two covers a third
        runs += [run(index * 10 + 1, head, f"0{index}:00:05", f"0{index}:15:00"),
                 run(index * 10 + 2, head, f"0{index}:00:00", f"0{index}:00:40"),
                 run(index * 10 + 3, head, f"0{index}:00:02", f"0{index}:14:00"),
                 run(index * 10 + 4, head, f"0{index}:00:03", f"0{index}:00:30")]
    state, attempts = emit_mod.ci_attempts(runs)
    assert state == "recorded"
    assert [item["run_id"] for item in attempts] == [2, 1, 12, 11, 22, 21, 32, 31]
    # A run that never ended covers nothing and is never dropped, and one head's runs never stand in for another's.
    state, attempts = emit_mod.ci_attempts([*runs, run(90, "a", "00:01:00", None), run(91, "e", "00:01:00", "00:02:00")])
    assert state == "recorded" and {90, 91} <= {item["run_id"] for item in attempts}
    # Runs one after another all carry time: still too many to record.
    assert emit_mod.ci_attempts([run(n, "a", f"0{n % 10}:{n // 10}0:00", f"0{n % 10}:{n // 10}5:00")
                                 for n in range(1, 14)]) == ("oversize", None)



def test_orchestrator_settle_records_delegated_children(batch_state: Path) -> None:
    """Defect class: a turn that handed live children on settles with no record of them or of its typed cause, so a
    delegation reads as a turn that delivered nothing; a worker's abandoned children read as a delegation; or a
    private child's id leaks into the public scope through the list."""
    for child, repo in (("turn-1-a", "pub"), ("turn-1-b", "pub"), ("turn-2-a", "priv")):
        store._write(store.record_path(child), {"schema_version": 2, **_record(child, repo=repo), "status": "running",
                                                "pid": None}, exclusive=True)
    for turn, children in (("turn-1", ["turn-1-a", "turn-1-b"]), ("turn-2", ["turn-1-a", "turn-2-a"])):
        store._write(store.record_path(turn), {"schema_version": 2, **_record(turn), "status": "no_deliverable",
                                               "orchestrator": {"stream": "s"}, "orphaned_child_tasks": children,
                                               "pid": None}, exclusive=True)

    events = {e["task_id"]: e for e in reader.settlements(batch_state, "public", today=NOW, repos=REPOS)}
    assert events["turn-1"]["delegated_children"] == ["turn-1-a", "turn-1-b"]
    assert events["turn-2"]["delegated_children"] is None  # one child is private: never named in public
    assert "invalid_fields" not in events["turn-2"]
    assert [events[turn]["settle_cause"] for turn in ("turn-1", "turn-2")] == ["orchestrator_orphaned_children"] * 2
    private = emit_mod.settlement_event({**_record("turn-3", repo="priv"), "orchestrator": {"stream": "s"},
                                         "orphaned_child_tasks": ["turn-2-a"]}, repos=REPOS)
    assert private["delegated_children"] == ["turn-2-a"]
    # A worker that left its own children running delegated nothing: its typed cause is its no-deliverable code.
    worker = emit_mod.settlement_event({**_record("worker-1", repo="priv"), "status": "no_deliverable",
                                        "orphaned_child_tasks": ["turn-2-a"],
                                        "no_deliverable_reason": "no_commits_or_unknown"}, repos=REPOS)
    assert (worker["delegated_children"], worker["settle_cause"]) == (None, "no_commits_or_unknown")


@pytest.mark.parametrize(("error", "cause"), [
    ("changes_report_missing_or_invalid", "changes_report_missing_or_invalid"),
    ("worker_memory_cap_oom: cgroup oom_kill=1", "worker_memory_cap_oom"),
    ("placement_landing_refused:outside_owned_paths", "outside_owned_paths"),
    ("placement_import_refused:receipt: write_boundary_refused: review_test_environment_stale: uv.lock differs",
     "review_test_environment_stale"),
    ("placement_import_refused:seal_invalid: no receipt; hands_serve: exec_failed: ValueError", "exec_failed"),
    ("codex: exited with status 2: hands_serve: placed_site_deps_invalid", "placed_site_deps_invalid"),
    ("codex: exited with status 2: hands_serve: my_private_word", None),
    ("claude: exited with status 1: my_private_word: text", None),
    ("my_private_word: text", None),
    ("placement_import_refused:seal_invalid: no receipt; my_private_word: text", None),
    ("plain words", None),
    (None, None),
])
def test_failed_run_records_the_dispatchers_own_code(error: str | None, cause: str | None) -> None:
    """Defect class: a failed run settles without a cause although its record names one, so failures cannot be
    grouped; or text a provider wrote is published as a cause."""
    record = {**_record(), "status": "failed", "error": error, "placement": {"server": "peer"}}
    event = emit_mod.settlement_event(record, repos=REPOS)
    assert event["settle_cause"] == cause
    assert "invalid_fields" not in event


def test_a_run_on_main_takes_no_code_from_its_providers_output() -> None:
    """Defect class: a provider on main prints the second server's start refusal and names the run's cause."""
    error = "codex: exited with status 2: hands_serve: placed_site_deps_invalid"
    event = emit_mod.settlement_event({**_record(), "status": "failed", "error": error}, repos=REPOS)
    assert event["settle_cause"] is None


@pytest.mark.parametrize("extra", [{"status": "done"}, {"status": "cancelled"},
                                   {"status": "failed", "never_started_reason": "setup_refusal"}])
def test_only_a_started_undelivered_run_takes_its_error_code(extra: dict) -> None:
    """Defect class: a finished, cancelled or never started run is counted under a run failure's cause."""
    event = emit_mod.settlement_event({**_record(), "error": "placement_commits_missing", **extra}, repos=REPOS)
    assert event["settle_cause"] is None


def test_author_settle_records_its_pr(batch_state: Path) -> None:
    """Defect class: an author task whose verified delivery merged as a PR settles with pr null, an open
    scoped delivery without delivery_merge_sha is mislabelled merged_delivery (#3505 F3), or a delivery in
    another repository is credited as this task's PR."""
    path = store.record_path("author-1")
    store._write(path, {"schema_version": 2, **_record("author-1"), "pid": None,
                        "delivery_pr": "Example-Org/pub#1780", "delivery_prs": ["Example-Org/pub#1780"],
                        "delivery_merge_sha": "a" * 40},
                 exclusive=True)
    (event,) = reader.settlements(batch_state, "public", today=NOW, repos=REPOS)
    assert (event["repo"], event["pr"], event["delivery_prs"], event["pr_source"]) == ("pub", 1780, [1780],
                                                                                         "merged_delivery")

    open_scoped = emit_mod.settlement_event(
        _record(delivery_pr="example-org/pub#1781", delivery_prs=["example-org/pub#1781"]), repos=REPOS,
    )
    assert (open_scoped["pr"], open_scoped["delivery_prs"], open_scoped["pr_source"]) == (1781, [1781], "opened")

    dispatched = emit_mod.settlement_event(_record(pr=12, delivery_pr="example-org/pub#13"), repos=REPOS)
    assert (dispatched["pr"], dispatched["pr_source"]) == (12, "dispatched")  # the dispatched-for PR wins
    foreign = emit_mod.settlement_event(_record(delivery_pr="example-org/priv#14"), repos=REPOS)
    assert (foreign["pr"], foreign["pr_source"], foreign["invalid_fields"]) == (None, None, ["pr"])


def test_author_settle_records_its_open_pr(batch_state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: author run unjoined to its open PR. An author task whose PR is still open (or closed, or merged
    later by a successor) has no merged delivery, so it settled with pr null and no reader could join the run to the
    PR it opened; a PR opened on the branch before the task started is an earlier task's, never this one's."""
    from lu_machinery.dispatcher import git as git_mod
    from lu_machinery.dispatcher import worker

    started = "2026-11-30T10:00:00+00:00"
    side = {"ref": "claude/author-2", "repo": {"full_name": "Example-Org/pub"}}
    rows = [{"number": 41, "state": "open", "created_at": "2026-11-30T10:30:00Z", "head": side,
             "base": {"repo": {"full_name": "Example-Org/pub"}}},
            {"number": 7, "state": "closed", "created_at": "2026-11-29T10:30:00Z", "head": side,
             "base": {"repo": {"full_name": "Example-Org/pub"}}}]
    monkeypatch.setattr(git_mod, "_branch_pulls", lambda repo, branch: rows if branch == "claude/author-2" else [])
    record = {"schema_version": 2, **_record("author-2"), "pid": None, "started_at": started,
              "worktree_remote_url": "https://github.com/Example-Org/pub.git", "worktree_base_ref": "origin/main",
              "worktree_branch": "claude/author-2"}
    worker._record_opened_prs(record)
    assert record["opened_prs"] == ["Example-Org/pub#41"]
    store._write(store.record_path("author-2"), record, exclusive=True)
    (event,) = reader.settlements(batch_state, "public", today=NOW, repos=REPOS)
    assert (event["pr"], event["pr_source"], event["opened_prs"], event["delivery_prs"]) == (41, "opened", [41], None)

    def refused(repo: str, branch: str) -> list[dict]:
        raise git_mod.GitHubRefused("GitHub admission refused the read")

    monkeypatch.setattr(git_mod, "_branch_pulls", refused)
    unknown = {key: value for key, value in record.items() if key != "opened_prs"}
    worker._record_opened_prs(unknown)
    assert ("opened_prs" not in unknown, unknown["opened_prs_lookup"]) == (True, "error:GitHubRefused")
    assert emit_mod.settlement_event(unknown, repos=REPOS)["pr"] is None


def test_admission_refusal_records_requested_task_id(batch_state: Path) -> None:
    """Defect class: a refused dispatch is visible only under its random refusal id, so the caller's task id finds
    nothing."""
    store.record_admission_refusal("cto-x-asked-for", "claude", {"repo": "pub"}, StartRefusal.CAPACITY)
    store.record_admission_refusal(None, "claude", {"repo": "pub"}, StartRefusal.CAPACITY)

    events = reader.settlements(batch_state, "public", today=NOW, repos=REPOS)
    assert sorted((e["requested_task_id"] or "") for e in events) == ["", "cto-x-asked-for"]
    assert all(e["task_id"] != e["requested_task_id"] for e in events)


def test_ci_event_binds_by_head_sha_or_records_unbound_reason() -> None:
    """Defect class: a CI or merge-group event is not bound to its PR head, or an event that cannot be bound gives
    no reason (it then reads as an unexplained unknown); a missing run SHA is read as evidence of another head."""
    head, other = "a" * 40, "b" * 40
    run = {"id": 7, "run_attempt": 1, "head_sha": head, "status": "completed", "conclusion": "success"}
    owner = {"task_id": "author-1", "repo": "pub", "pr": 5, "head_sha": head, "ticket": "example-org/pub#1780",
             "trace_id": "c" * 32, "span_id": "d" * 16}

    def ci(runs: list, names: bool | None) -> dict:
        event = emit_mod.ci_result_event(repo="pub", visibility="public", pr=5, pr_head_sha=head, runs=runs,
                                         tested_sha=None, jobs=None, jobs_attempt=None, owners=[owner], now=NOW,
                                         repos=REPOS, run_names_pr=names)
        assert emit_mod.validate_event(event) is None
        return event

    def binding(event: dict) -> tuple:
        return event["head_sha"], event["binding"], event["binding_reason"]

    assert binding(ci([run], True)) == (head, "exact", None)
    assert binding(ci([run], None)) == (head, "by_head_sha", None)
    assert ci([run], None)["ticket"] == "example-org/pub#1780"
    assert binding(ci([], None)) == (head, "unbound", "no_run")
    assert binding(ci([run, {**run, "id": 8}], None)) == (head, "unbound", "several_runs")
    assert binding(ci([{}], None)) == (head, "unbound", "run_id_invalid")
    assert binding(ci([{**run, "head_sha": other}], True)) == (head, "unbound", "run_head_differs")
    assert binding(ci([{**run, "head_sha": "x"}], True)) == (head, "unbound", "run_head_invalid")
    no_sha = ci([{**run, "head_sha": None}], True)  # a run with no SHA is no evidence of another head
    assert (binding(no_sha), no_sha["ci_binding"]) == ((head, "unbound", "run_head_invalid"), "ambiguous")
    assert emit_mod.ci_attempts([{**run, "head_sha": None, "run_started_at": "2026-11-28T11:00:00Z"}]) == (
        "missing", None)

    group = {**run, "head_sha": other, "conclusion": "failure"}
    bound = emit_mod.merge_group_event(repo="pub", visibility="public", run=group, jobs=None, jobs_attempt=None,
                                       receipt=None, owners=[owner], now=NOW, repos=REPOS, pr=5, head_sha=head)
    assert (bound["pr"], bound["head_sha"], bound["binding"], bound["ticket"]) == ([5], head, "exact",
                                                                                  "example-org/pub#1780")
    unbound = emit_mod.merge_group_event(repo="pub", visibility="public", run=group, jobs=None, jobs_attempt=None,
                                         receipt=None, now=NOW, repos=REPOS)
    assert (unbound["pr"], unbound["binding"], unbound["binding_reason"]) == (None, "unbound", "candidate_pr_unknown")
    assert [emit_mod.validate_event(event) for event in (bound, unbound)] == [None, None]
    assert emit_mod.validate_event({**bound, "pr": 5}) == "bad_pr"
    assert emit_mod.validate_event({**bound, "binding_reason": "no_run"}) == "bad_binding_reason"
    assert emit_mod.validate_event({**unbound, "binding_reason": None}) == "bad_binding_reason"


def test_ci_and_merge_events_name_the_page_of_the_tasks_that_wrote_the_head() -> None:
    """Defect class: a worker's own new PR has no page while the worker still runs, or a head is filed under the page
    of a private task, of another PR's task, or of one of two pages that share it."""
    head = "a" * 40
    run = {"id": 7, "run_attempt": 1, "head_sha": head, "status": "completed", "conclusion": "success"}
    # A dispatched writer that runs: no PR and no head on its record, and a trace it inherited.
    writer = {"task_id": "author-1", "repo": "pub", "trace_id": "c" * 32, "span_id": "d" * 16,
              "parent_task_id": "coordinator", "page": "bio/oleksa-dovbush"}

    def pages(*owners: dict) -> set[str | None]:
        common = {"repo": "pub", "visibility": "public", "owners": owners, "now": NOW, "repos": REPOS, "jobs": None,
                  "jobs_attempt": None}
        events = [emit_mod.ci_result_event(pr=5, pr_head_sha=head, runs=[run], tested_sha=None, **common),
                  emit_mod.merge_group_event(run=run, receipt=None, pr=5, head_sha=head, **common)]
        assert [emit_mod.validate_event(event) for event in events] == [None, None]
        assert "coordinator" not in str(events) and "c" * 32 not in str(events)
        return {event["page"] for event in events}

    settled = {**writer, "opened_prs": ["example-org/pub#4", "example-org/pub#5"], "head_sha": "b" * 40}
    for owners in ([writer], [settled], [{**writer, "pr": 5}], [writer, {**writer, "page": None}]):
        assert pages(*owners) == {"bio/oleksa-dovbush"}
    for owners in ([{**writer, "pr": 6}], [{**writer, "opened_prs": ["example-org/pub#6"]}],
                   [{**writer, "opened_prs": ["example-org/priv#5"]}], [{**writer, "data_class": "private"}],
                   [writer, {**writer, "page": "hist/kyiv"}]):
        assert pages(*owners) == {None}


def test_settlement_event_emits_admission_class_deferred_and_validates_contract() -> None:
    """Defect class (#3325 AC-05): telemetry.emit drops admission_class='deferred' or accepts it on a launched task."""
    deferred = {
        **_record("def-1"),
        "status": "failed",
        "pid": None,
        "never_started_reason": "admission_capacity",
        "admission_class": "deferred",
        "refusal_reason": "subscription_capacity",
    }
    ev = emit_mod.settlement_event(deferred, now=NOW, repos=REPOS)
    assert ev.get("admission_class") == "deferred"
    assert emit_mod.validate_event(ev) is None

    # A real refusal without admission_class omits the key so older schemas stay unchanged.
    real_refusal = {**_record("ref-1"), "status": "failed", "pid": None, "never_started_reason": "admission_capacity"}
    ev_ref = emit_mod.settlement_event(real_refusal, now=NOW, repos=REPOS)
    assert "admission_class" not in ev_ref
    assert emit_mod.validate_event(ev_ref) is None

    # A launched task carrying admission_class='deferred' is not emitted as deferred, and raw events with bad combos fail validation.
    launched = {**deferred, "pid": 4242}
    assert "admission_class" not in emit_mod.settlement_event(launched, now=NOW, repos=REPOS)
    done_ev = emit_mod.settlement_event(_record("done-1"), now=NOW, repos=REPOS)
    assert emit_mod.validate_event({**done_ev, "admission_class": "deferred"}) == "bad_admission_class"
    assert emit_mod.validate_event({**ev, "admission_class": "other"}) == "bad_admission_class"

