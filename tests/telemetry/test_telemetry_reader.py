"""Bounded readers of the telemetry-event.v2 log (TRACETEL-1128 Slice 2)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery.orchestration.fleet_repos import FleetRepo
from lu_machinery.telemetry import emit as emit_mod
from lu_machinery.telemetry import reader

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
REPOS = {
    "pub": FleetRepo(key="pub", github="example-org/pub", local_name="pub", role="public-labs"),
    "priv": FleetRepo(key="priv", github="example-org/priv", local_name="priv", role="private-labs"),
}


@pytest.fixture
def batch_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(emit_mod, "load_fleet_repos", lambda: REPOS)
    monkeypatch.setattr(emit_mod, "_utcnow", lambda: NOW)
    monkeypatch.setattr(emit_mod, "disk_space", lambda _p: emit_mod.DiskSpace(available=1 << 40, total=1 << 41))
    monkeypatch.setattr(reader, "_ROWS", reader._RowsCursor())
    state = tmp_path / "batch_state"
    state.mkdir()
    return state


def _emit(batch_state: Path, task_id: str, nonce: str, *, repo: str | None = "pub", status: str = "done",
          at: datetime = NOW) -> dict:
    event = emit_mod.settlement_event({"task_id": task_id, "run_nonce": nonce, "status": status, "repo": repo},
                                      now=at, repos=REPOS)
    assert emit_mod.append_event(batch_state, event, now=at) == "written"
    return event


def _public_segment(batch_state: Path) -> Path:
    return emit_mod.events_root(batch_state) / "public" / f"{NOW:%Y-%m-%d}.jsonl"


def test_duplicate_settlement_key_is_counted_once(batch_state: Path) -> None:
    """Defect class: re-emitted settlements of one (task_id, run_nonce) are double-counted."""
    _emit(batch_state, "task-a", "n1", status="failed")
    _emit(batch_state, "task-a", "n1", status="done", at=NOW + timedelta(seconds=5))
    _emit(batch_state, "task-a", "n2", at=NOW + timedelta(seconds=10))
    _emit(batch_state, "task-b", "n1")

    found = reader.settlements(batch_state, "public", today=NOW, repos=REPOS)
    assert sorted((e["task_id"], e["run_nonce"], e["status"]) for e in found) == [
        ("task-a", "n1", "done"), ("task-a", "n2", "done"), ("task-b", "n1", "done")]
    assert [e["run_nonce"] for e in reader.trace(batch_state, "task-a", today=NOW, repos=REPOS)] == ["n1", "n2"]


def test_trace_joins_both_scopes_internally(batch_state: Path) -> None:
    """Defect class: the internal trace drops the private half of a task's settlements."""
    _emit(batch_state, "task-a", "n1", repo="pub")
    _emit(batch_state, "task-a", "n2", repo="priv", at=NOW + timedelta(seconds=1))

    assert [e["visibility"] for e in reader.trace(batch_state, "task-a", today=NOW, repos=REPOS)] == [
        "public", "private"]
    assert [e["run_nonce"] for e in reader.settlements(batch_state, "public", today=NOW, repos=REPOS)] == ["n1"]


def test_legacy_and_unclassified_records_never_reach_public_reader(batch_state: Path) -> None:
    """Defect class: legacy v1 records (with cwd) or unclassified/foreign lines count as public telemetry."""
    root = emit_mod.events_root(batch_state)
    root.mkdir(parents=True)
    later = NOW + timedelta(hours=1)
    (root / f"{NOW:%Y-%m-%d}.jsonl").write_text(json.dumps({
        "schema_version": 1, "event_type": "dispatch", "ts": later.isoformat(), "cwd": "/private/checkout",
        "task_id": "legacy", "run_nonce": "n", "status": "done", "visibility": "public"}) + "\n")
    good = _emit(batch_state, "task-good", "n1")
    base = {key: good[key] for key in good}
    lines = [
        {**base, "task_id": "unclassified", "repo": None, "ts": later.isoformat()},  # no repository
        {**base, "task_id": "reclassified", "repo": "priv", "ts": later.isoformat()},  # private repo, says public
        {**base, "task_id": "with-cwd", "cwd": "/x", "ts": later.isoformat()},  # unallowlisted key
        {**base, "task_id": "wrong-scope", "visibility": "private", "ts": later.isoformat()},
    ]
    with _public_segment(batch_state).open("a", encoding="ascii") as stream:
        for line in lines:
            stream.write(json.dumps(line) + "\n")
        stream.write('{"schema":"telemetry-event.v2","visibility":"private","visibility":"public"}\n')

    found = reader.settlements(batch_state, "public", today=NOW, repos=REPOS)
    assert [e["task_id"] for e in found] == ["task-good"]
    snapshot = reader.public_snapshot(batch_state, today=NOW, repos=REPOS)
    assert snapshot.events_last_ts == NOW.timestamp()


def test_newest_public_event_skips_torn_and_overlong_tail(batch_state: Path) -> None:
    """Defect class: a torn or over-long tail line hides, or is read as, the newest public event."""
    _emit(batch_state, "task-a", "n1")
    newest = _emit(batch_state, "task-b", "n1", at=NOW + timedelta(seconds=30))
    with _public_segment(batch_state).open("ab") as stream:
        stream.write(b"z" * (emit_mod.DEFAULT_LIMITS.record_bytes + 10) + b"\n")
        stream.write(b'{"schema":"telemetry-event.v2","ts":"2026-11-28T23:59:59+00:00"')

    snapshot = reader.public_snapshot(batch_state, today=NOW, repos=REPOS)
    assert snapshot.events_last_ts == datetime.fromisoformat(newest["ts"]).timestamp()
    assert [e["task_id"] for e in reader.settlements(batch_state, "public", today=NOW, repos=REPOS)] == [
        "task-a", "task-b"]


@pytest.mark.parametrize("event_type", [emit_mod.CI_EVENT, emit_mod.LANDING_EVENT, "ci.r\u00e9sult"])
def test_write_once_check_skips_other_types_and_finds_every_spelling(
    batch_state: Path, monkeypatch: pytest.MonkeyPatch, event_type: str,
) -> None:
    """Defect classes: the write-once check decodes the whole retained log to find one event type's few lines, or
    a line it skips hides a recorded key (an escaped, spaced or non-ASCII spelling) and the result is written twice."""
    monkeypatch.setattr(emit_mod, "EVENT_TYPES", emit_mod.EVENT_TYPES | {event_type})
    monkeypatch.setitem(emit_mod._SCHEMAS, "ci.r\u00e9sult", emit_mod._SCHEMAS[emit_mod.CI_EVENT])
    if event_type == emit_mod.LANDING_EVENT:
        names = emit_mod.LANDING_KEY
        base = emit_mod.pr_landed_event(repo="pub", visibility="public", pr=1, head_sha="a" * 40,
                                        merged_at=NOW.isoformat(), timeline=None, attempts=None, now=NOW)
    else:
        names = emit_mod.CI_RESULT_KEY
        base = emit_mod.ci_result_event(repo="pub", visibility="public", pr=1, pr_head_sha="a" * 40, runs=[{}],
                                        tested_sha=None, jobs=None, jobs_attempt=None, owners=(), now=NOW)
    recorded = [{**base, "event_type": event_type, "pr": pr} for pr in range(1, 6)]
    compact = [json.dumps(event, sort_keys=True, separators=(",", ":")) for event in recorded]
    name = json.dumps(event_type)
    escaped = "".join(f"\\u{ord(char):04X}" for char in event_type)
    for n in range(20):
        _emit(batch_state, f"task-{n}", "n1")
    with _public_segment(batch_state).open("a", encoding="ascii") as stream:
        for line in (
            compact[0],
            json.dumps(recorded[1], separators=(" , ", " : ")),
            compact[2].replace(name, f'"{escaped}"'),
            compact[3].replace('"event_type"', '"event\\u005ftype"'),
            compact[4].replace(name, f'"x.{name[1:]}'),  # the name is only part of another one: never recorded
        ):
            stream.write(line + "\n")

    decoded: list[bytes] = []
    decode = reader._decode
    monkeypatch.setattr(reader, "_decode", lambda line, limits: decoded.append(line) or decode(line, limits))
    assert reader.event_keys(batch_state, "public", event_type, names, today=NOW) == {
        emit_mod.event_key(event, names) for event in recorded[:4]}
    assert [line for line in decoded if b"task.settled" in line] == []
    assert [emit_mod.append_event(batch_state, event, now=NOW, unique_key=names) for event in recorded] == [
        *["duplicate"] * 4, "written"]


def _row(task_id: str, repo: str | None, finished: datetime, **extra) -> str:
    """A model-stats row as the writer stores it, ``visibility`` classified from the same fields."""
    row = {"schema": "model-stats-row.v1", "task_id": task_id, "repo": repo, "status": "done",
           "finished_at": finished.isoformat(), **extra}
    row.setdefault("visibility", emit_mod.record_visibility(row, REPOS))
    return json.dumps(row) + "\n"


def test_independent_settlement_reference_reads_public_rows_only(batch_state: Path) -> None:
    """Defect class: a private or unclassified model-stats row moves the public freshness reference."""
    rows = batch_state / "model-stats" / "rows.jsonl"
    rows.parent.mkdir()
    rows.write_text(_row("pub-1", "pub", NOW) + _row("priv-1", "priv", NOW + timedelta(minutes=5)))
    assert reader.public_snapshot(batch_state, today=NOW, repos=REPOS).independent_settlement_last_ts == \
        NOW.timestamp()

    with rows.open("a") as stream:
        stream.write(_row("none-1", None, NOW + timedelta(minutes=6)))
        stream.write(_row("dc-1", "pub", NOW + timedelta(minutes=7), data_class="restricted"))
        legacy = json.loads(_row("legacy-1", "pub", NOW + timedelta(minutes=7)))
        del legacy["visibility"]  # written before rows carried visibility: never public
        stream.write(json.dumps(legacy) + "\n")
        stream.write(_row("writer-private", "pub", NOW + timedelta(minutes=7), visibility="private"))
        stream.write(_row("now-private", "priv", NOW + timedelta(minutes=7), visibility="public"))
    assert reader.public_snapshot(batch_state, today=NOW, repos=REPOS).independent_settlement_last_ts == \
        NOW.timestamp()

    with rows.open("a") as stream:
        stream.write(_row("pub-2", "pub", NOW + timedelta(minutes=8)))
    assert reader.public_snapshot(batch_state, today=NOW, repos=REPOS).independent_settlement_last_ts == \
        (NOW + timedelta(minutes=8)).timestamp()


def test_private_events_and_drops_never_move_public_snapshot(batch_state: Path) -> None:
    """Defect class: private writes or private drops change the public footprint, error or drop numbers."""
    _emit(batch_state, "task-a", "n1")
    before = reader.public_snapshot(batch_state, today=NOW, repos=REPOS)
    _emit(batch_state, "task-p", "n1", repo="priv")
    oversized = emit_mod.settlement_event({"task_id": "task-q", "run_nonce": "n1", "status": "done", "repo": "priv"},
                                          repos=REPOS)
    assert emit_mod.append_event(batch_state, oversized, limits=emit_mod.EventLogLimits(record_bytes=32)) == \
        "oversize"
    oversized["cwd"] = "/x"
    assert emit_mod.append_event(batch_state, oversized) == "invalid"

    assert reader.public_snapshot(batch_state, today=NOW, repos=REPOS) == before


def test_symlinked_public_directory_is_never_read(batch_state: Path, tmp_path: Path) -> None:
    """Defect class: the public reader follows a planted directory symlink and reports foreign data as public."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _emit(elsewhere, "foreign", "n1")
    emit_mod.events_root(batch_state).mkdir(parents=True)
    (emit_mod.events_root(batch_state) / "public").symlink_to(emit_mod.events_root(elsewhere) / "public")

    with pytest.raises(OSError):
        reader.public_snapshot(batch_state, today=NOW, repos=REPOS)
    with pytest.raises(OSError):
        reader.settlements(batch_state, "public", today=NOW, repos=REPOS)


def test_symlinked_rows_directory_is_never_read(batch_state: Path, tmp_path: Path) -> None:
    """Defect class: the independent freshness reference follows a planted model-stats directory symlink."""
    elsewhere = tmp_path / "elsewhere-rows"
    elsewhere.mkdir()
    (elsewhere / "rows.jsonl").write_text(_row("pub-1", "pub", NOW))
    (batch_state / "model-stats").symlink_to(elsewhere, target_is_directory=True)

    assert reader.public_snapshot(batch_state, today=NOW, repos=REPOS).independent_settlement_last_ts is None


def test_visibility_change_removes_warm_events_and_settlement_times_only_from_public_reads(batch_state: Path) -> None:
    """AC-01. Decoded events and the model-stats cursor retained a now-private repository."""
    _emit(batch_state, "task-a", "n1")
    rows = reader.model_stats_rows_path(batch_state)
    rows.parent.mkdir(parents=True, exist_ok=True)
    rows.write_text(_row("task-a", "pub", NOW))
    with reader.public_visibility(frozenset({("pub", "example-org/pub")})):
        before = reader.public_snapshot(batch_state, today=NOW)
        assert before.events_last_ts == before.independent_settlement_last_ts == NOW.timestamp()
        assert len(list(reader.events(batch_state, "public", today=NOW))) == 1
    with reader.public_visibility(frozenset()):
        after = reader.public_snapshot(batch_state, today=NOW)
        assert after.events_last_ts is after.independent_settlement_last_ts is None
        assert not list(reader.events(batch_state, "public", today=NOW))
        assert len(list(reader.events(batch_state, "public", today=NOW, trusted=True))) == 1
    assert len(list(reader.events(batch_state, "public", today=NOW))) == 1


def test_metrics_only_rollover_releases_vanished_segments_without_evicting_private_rows(
    batch_state: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long-lived metrics reader kept yesterday's decoded log after event queries moved to children."""
    segments = reader._SegmentCache()
    monkeypatch.setattr(reader, "_SEGMENTS", segments)
    _emit(batch_state, "old", "n1")
    _emit(batch_state, "private", "n2", repo="priv")
    assert len(list(reader.events(batch_state, "public", today=NOW))) == 1
    assert len(list(reader.events(batch_state, "private", today=NOW, trusted=True))) == 1
    assert len(segments._entries) == 2
    _public_segment(batch_state).rename(_public_segment(batch_state).with_suffix(".rotated"))
    assert reader.public_snapshot(batch_state, today=NOW + timedelta(days=1)).events_last_ts is None
    assert [key[1] for key in segments._entries] == ["private"]


def test_filtered_ci_keys_ignore_damage_and_torn_tail_without_changing_full_read(batch_state: Path) -> None:
    base = emit_mod.ci_result_event(repo="pub", visibility="public", pr=1, pr_head_sha="a" * 40, runs=[{}],
                                    tested_sha=None, jobs=None, jobs_attempt=None, owners=(), now=NOW)
    assert emit_mod.append_event(batch_state, base, now=NOW) == "written"
    other = {**base, "pr": 11}
    spaced = {**base, "pr": 21}
    with _public_segment(batch_state).open("a", encoding="ascii") as stream:
        stream.write(json.dumps({**base, "pr": 31})[:-1] + "\n")  # broken
        stream.write(json.dumps(other) + "\n")
        stream.write(json.dumps(spaced, separators=(",", " : ")).replace('"pr"', '"p\\u0072"') + "\n")
        stream.write(json.dumps({**base, "pr": 41}))  # no newline
    names = emit_mod.CI_RESULT_KEY
    args = (batch_state, "public", emit_mod.CI_EVENT, names)
    wanted = {emit_mod.event_key(event, names) for event in (base, spaced)}
    all_keys = wanted | {emit_mod.event_key(other, names)}
    assert reader.event_keys(*args, today=NOW) == all_keys
    assert reader.event_keys(*args, today=NOW, prs=frozenset({1, 21})) == wanted
    assert reader.event_keys(*args, today=NOW) == all_keys
