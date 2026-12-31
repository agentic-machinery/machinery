"""Injected kernel samples and real local journals; never generate host pressure."""

from __future__ import annotations

import fcntl
import json
from datetime import UTC, datetime, timedelta

import pytest

from lu_machinery.orchestration import admission_shadow as shadow
from lu_machinery.orchestration import dispatch_admission as adm
from lu_machinery.orchestration.pool_headroom import PoolCheck, SliceMemory
from tests.helpers.product_tree import configured_roots as configured_roots

NOW = datetime(2026, 10, 20, tzinfo=UTC)
# The fake pools below are byte-sized; the read-only headroom (GiB) is not what these PSI tests pin.
LIMITS = adm.Thresholds(2, 3.5, 1.5, write_admission_headroom_gib=0.0)


pytestmark = pytest.mark.usefixtures("configured_roots")


def pressure(a=0, b=0):
    return {
        key: {"avg10": a, "avg60": b, "avg300": 0, "unknown": None}
        for key in ("cpu.some", "memory.some", "memory.full", "io.some", "io.full")
    }


def context():
    return {"phase": "evaluate", "load_decision": "refuse", "current_admission_decision": "refuse"}


def previous(decision="refuse", stamp=0, low_since=None):
    return {"timestamp": stamp, "psi": {"decision": decision, "low_since": low_since}}


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        (40, 30, "admit"),
        (40.001, 0, "refuse"),
        (0, 30.001, "refuse"),
        (25, 0, "refuse"),
        (0, 20, "refuse"),
        (24.99, 19.99, "admit"),
    ],
)
def test_stop_and_resume_boundaries(a, b, expected):
    old = previous("admit" if a >= 40 or b > 30 else "refuse", stamp=30, low_since=0)
    assert shadow.transition(pressure(a, b), old, 60)["decision"] == expected


def test_hysteresis_requires_observed_recovery_and_retains_band():
    first = shadow.transition(pressure(41, 0), {}, 0)
    assert first["decision"] == "refuse"
    band = shadow.transition(pressure(30, 25), {"timestamp": 0, "psi": first}, 1)
    assert band == {"decision": "refuse", "low_since": None, "reason": "hysteresis_band"}
    low = shadow.transition(pressure(), {"timestamp": 1, "psi": band}, 2)
    assert low["decision"] == "refuse"
    almost = shadow.transition(pressure(), {"timestamp": 2, "psi": low}, 61)
    assert almost["decision"] == "refuse"
    resumed = shadow.transition(pressure(), {"timestamp": 61, "psi": almost}, 62)
    assert resumed["decision"] == "admit"
    assert shadow.transition(pressure(30, 25), {"timestamp": 62, "psi": resumed}, 63)["decision"] == "admit"
    assert shadow.transition(pressure(), {"timestamp": 62, "psi": resumed}, 123)["decision"] == "unknown"
    assert shadow.transition(pressure(), {"timestamp": 62, "psi": resumed}, 61)["decision"] == "unknown"


def test_unknown_breaks_recovery(tmp_path):
    missing = shadow.read_pressure(tmp_path)
    assert set(missing) == {"cpu.some", "memory.some", "memory.full", "io.some", "io.full"}
    assert all(v["unknown"] == "unavailable_or_malformed" for v in missing.values())
    assert shadow.transition(missing, previous("admit"), 1) == {
        "decision": "unknown",
        "low_since": None,
        "reason": "cpu_psi_unknown",
    }


@pytest.mark.parametrize(
    "raw",
    [
        "garbled",
        "some avg10=nan avg60=0 avg300=0 total=0",
        "some avg10=0 avg60=inf avg300=0 total=0",
        "some avg10=-1 avg60=0 avg300=0 total=0",
        "some avg10=101 avg60=0 avg300=0 total=0",
        "some avg10=0 avg60=0 total=0",
        "some avg10=0 avg60=0 avg300=0 total=-1",
        "some avg10=0 avg60=0 avg300=0 total=x",
        "some avg10=0 avg60=0 avg300=0 total=0\nsome avg10=0 avg60=0 avg300=0 total=0",
        "x" * 4097,
        "\N{SNOWMAN}",
    ],
)
def test_malformed_psi_is_unknown(tmp_path, raw):
    root = tmp_path / "pressure"
    root.mkdir()
    (root / "cpu").write_text(raw)
    assert shadow.read_pressure(tmp_path)["cpu.some"]["avg10"] is None


def test_kernel_file_format_reads_both_windows_and_ignores_cpu_full(tmp_path):
    root = tmp_path / "pressure"
    root.mkdir()
    for resource in ("cpu", "memory", "io"):
        (root / resource).write_text(
            "some avg10=12.50 avg60=7.25 avg300=1.0 total=123\nfull avg10=4.0 avg60=2.0 avg300=0.0 total=5\n"
        )
    result = shadow.read_pressure(tmp_path)
    assert result["cpu.some"] == {"avg10": 12.5, "avg60": 7.25, "avg300": 1.0, "unknown": None}
    assert "cpu.full" not in result
    assert result["memory.full"]["avg60"] == 2
    assert result["io.full"]["avg60"] == 2


def test_journal_recovers_across_calls_and_midnight(tmp_path):
    before = NOW - timedelta(seconds=30)
    assert shadow.observe(tmp_path, pressure(41), context(), now=before)["psi"]["decision"] == "refuse"
    assert shadow.observe(tmp_path, pressure(), context(), now=NOW)["psi"]["decision"] == "refuse"
    assert (
        shadow.observe(tmp_path, pressure(), context(), now=NOW + timedelta(seconds=59))["psi"]["decision"] == "refuse"
    )
    resumed = shadow.observe(tmp_path, pressure(), context(), now=NOW + timedelta(seconds=60))
    assert resumed["psi"]["decision"] == "admit"
    assert resumed["persistence"] == "recorded"
    rows = [json.loads(line) for line in (tmp_path / "2026-10-20.jsonl").read_text().splitlines()]
    assert len(rows) == 3
    assert rows[-1]["candidate"] == shadow.CANDIDATE


def test_busy_full_and_unavailable_journals_do_not_authorize(tmp_path, monkeypatch):
    with (tmp_path / "observer.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        busy = shadow.observe(tmp_path, pressure(41), context(), now=NOW)
    assert busy["persistence"] == "unknown: journal_unavailable_or_busy"
    monkeypatch.setattr(shadow, "MAX_DAY_BYTES", 1)
    assert shadow.observe(tmp_path, pressure(), context(), now=NOW)["persistence"] == "unknown: journal_limit"
    blocked = tmp_path / "file"
    blocked.write_text("not a directory")
    assert (
        shadow.observe(blocked, pressure(), context(), now=NOW)["persistence"] == "unknown: journal_unavailable_or_busy"
    )


@pytest.mark.parametrize("tail", ['{"schema":"admission-shadow.v1","psi":"bad"}\n', "broken\n", "[]\n"])
def test_corrupt_history_resets_to_unknown(tmp_path, tail):
    (tmp_path / "2026-10-20.jsonl").write_text(tail)
    assert shadow.observe(tmp_path, pressure(), context(), now=NOW)["psi"]["decision"] == "unknown"


def test_invalid_typed_history_cannot_break_admission(tmp_path):
    row = {"schema": shadow.SCHEMA, "candidate": shadow.CANDIDATE, "psi": {"decision": []}}
    (tmp_path / "2026-10-20.jsonl").write_text(json.dumps(row) + "\n")
    assert shadow.observe(tmp_path, pressure(), context(), now=NOW)["psi"]["decision"] == "unknown"


def test_one_day_comparison_keeps_unknowns_and_denominator(tmp_path):
    for minute in range(1440):
        sample = pressure(41) if minute % 2 == 0 else pressure()
        if minute == 1439:
            sample["cpu.some"] = {"avg10": None, "avg60": None, "avg300": None, "unknown": "missing"}
        shadow.observe(tmp_path, sample, context(), now=NOW + timedelta(minutes=minute))
    # A distinct next-day record must not affect the requested day.
    shadow.observe(tmp_path, pressure(99), context(), now=NOW + timedelta(days=1))
    report = shadow.compare_day(tmp_path, "2026-10-20")
    assert report["samples"] == 1440
    assert report["comparisons"] == {"load_refuse__psi_refuse": 1439, "load_refuse__psi_unknown": 1}
    assert report["unknown_signals"] == {"cpu.some": 1}
    assert report["observed_span_seconds"] == 86340
    assert report["current_admission_decisions"] == {"refuse": 1440}
    assert report["enforcement_changed"] is False
    assert report["denominator"] == "sampled evaluations, not unique dispatches"
    assert report["peak_avg60_percent"]["cpu.some"] == 0


def test_report_cli_errors_and_json(tmp_path, capsys):
    assert shadow.main(["--directory", str(tmp_path), "--day", "2026-10-20"]) == 1
    assert json.loads(capsys.readouterr().out) == {"error": "comparison_unavailable"}
    shadow.observe(tmp_path, pressure(41), context(), now=NOW)
    assert shadow.main(["--directory", str(tmp_path), "--day", "2026-10-20"]) == 0
    assert json.loads(capsys.readouterr().out)["samples"] == 1
    assert shadow.main(["--directory", str(tmp_path), "--day", "../bad"]) == 1


def test_invalid_report_rows_cannot_inflate_measurement(tmp_path, monkeypatch):
    row = shadow.observe(tmp_path, pressure(41), context(), now=NOW)
    path = tmp_path / "2026-10-20.jsonl"
    malformed = [
        "{broken}",
        "[]",
        json.dumps({**row, "pressure": []}),
        json.dumps({**row, "current_admission_decision": "wrong"}),
        json.dumps({**row, "phase": "wrong"}),
        json.dumps({**row, "timestamp": NOW.timestamp() - 1}),
    ]
    with path.open("a") as handle:
        handle.write("\n".join(malformed) + "\n")
    report = shadow.compare_day(tmp_path, "2026-10-20")
    assert report["samples"] == 1
    assert report["invalid_rows"] == 6
    assert report["comparisons"] == {"load_refuse__psi_refuse": 1}
    monkeypatch.setattr(shadow, "MAX_DAY_BYTES", 1)
    with pytest.raises(ValueError, match="daily bound"):
        shadow.compare_day(tmp_path, "2026-10-20")


@pytest.fixture
def host(tmp_path, monkeypatch):
    journal = tmp_path / "shadow"
    monkeypatch.setenv(shadow.DIRECTORY_ENV, str(journal))
    monkeypatch.setattr(shadow, "read_pressure", lambda _: pressure(99, 99))
    probe = adm.HostProbe(12 * 1024**3, 0, 8, True)
    monkeypatch.setattr(adm, "probe_host", lambda: probe)
    monkeypatch.setattr(adm, "probe_disk", lambda: adm.DiskProbe(used_bytes=10, free_bytes=90))
    monkeypatch.setattr(adm, "probe_pool", lambda _: PoolCheck(0, SliceMemory(100, 0, 1000, 2000)))
    monkeypatch.setattr(adm, "probe_test_slots", lambda: adm.SlotQueueProbe(0, 4))
    return journal, probe


def test_cheap_path_samples_without_scans_or_admission_changes(host, monkeypatch):
    journal, probe = host

    def forbidden(*args, **kwargs):
        pytest.fail("shadow added an expensive attribution scan")

    for name in ("scan_task_records", "probe_pool", "probe_test_slots"):
        monkeypatch.setattr(adm, name, forbidden)
    monkeypatch.setattr(adm.subprocess, "run", forbidden)
    monkeypatch.setattr(adm.subprocess, "Popen", forbidden)
    assert adm.precheck("danger", thresholds=LIMITS) is None  # PSI must not refuse.
    monkeypatch.setattr(adm, "probe_host", lambda: adm.replace(probe, load1=100))
    refused = adm.precheck("danger", thresholds=LIMITS)
    assert refused.admitted is False
    assert refused.psi_shadow["attribution"]["live_task_ids"] is None
    assert refused.psi_shadow["psi"]["decision"] == "refuse"
    rows = list(journal.glob("*.jsonl"))
    assert len(rows) == 1
    assert len(rows[0].read_text().splitlines()) == 2
    assert adm.precheck("read-only", thresholds=LIMITS) is None
    assert len(rows[0].read_text().splitlines()) == 2


def test_evaluation_reuses_bounded_attribution_and_exposes_diagnostics(host, tmp_path, monkeypatch):
    journal, _ = host
    live = ("/private/location", "task-0", "bad\nlabel", "x" * 97, *(f"task-{n}" for n in range(1, 18)))
    monkeypatch.setattr(adm, "scan_task_records", lambda *_a, **_kw: adm.WorkerScan(live, ()))
    monkeypatch.setattr(
        adm,
        "probe_test_slots",
        lambda: adm.SlotQueueProbe(
            12,
            4,
            holders=({"task_id": "writer", "slots": 2, "private": "do not copy"},),
            queued=({"task_id": "../private"},) * 20,
        ),
    )
    decision = adm.evaluate("danger", tmp_path / "tasks", thresholds=LIMITS)
    assert decision.admitted is False
    assert len(decision.failures) == 2
    observation = decision.to_record()["psi_shadow"]
    attributed = observation["attribution"]
    assert attributed["live_task_count"] == 21
    assert attributed["live_task_ids"] == ["unknown", "task-0", "unknown", "unknown", *(f"task-{n}" for n in range(1, 7))]
    assert attributed["test_slot_holders"] == [{"task_id": "writer", "slots": 2}]
    assert attributed["test_slot_waiters"] == [{"task_id": "unknown"}] * 10
    assert attributed["pool_nonreclaimable_bytes"] == 100
    assert attributed["pool_limit_bytes"] == 1000
    assert attributed["unattributed_load"].startswith("unknown:")
    assert "PSI shadow refuse (calibration only; recorded" in decision.summary()
    assert observation["current_admission_decision"] == "refuse"
    raw = next(journal.glob("*.jsonl")).read_text()
    assert "private" not in raw


def test_slot_attribution_reuses_the_single_existing_status_probe(tmp_path, monkeypatch):
    monkeypatch.setenv(adm.test_slots.DIR_ENV, str(tmp_path / "slots"))
    holders = [{"task_id": f"holder-{n}", "slots": 1} for n in range(20)]
    queue = [{"task_id": f"waiter-{n}"} for n in range(20)]
    calls = []

    def status():
        calls.append(True)
        return {"enabled": True, "error": None, "pool_size": 4, "queue_depth": 20, "holders": holders, "queue": queue}

    monkeypatch.setattr(adm.test_slots, "status", status)
    sample = adm.probe_test_slots()
    assert calls == [True]
    assert sample.holders == tuple(holders[:10])
    assert sample.queued == tuple(queue[:10])
    assert sample.depth == 20


@pytest.mark.parametrize("gate", ["none", "workers", "load", "memory", "pool", "slots", "disk"])
def test_psi_never_changes_existing_protections(host, tmp_path, monkeypatch, gate):
    journal, probe = host
    if gate == "workers":
        monkeypatch.setattr(adm, "scan_task_records", lambda *_a, **_kw: adm.WorkerScan(("one", "two"), ()))
    elif gate == "load":
        monkeypatch.setattr(adm, "probe_host", lambda: adm.replace(probe, load1=100))
    elif gate == "memory":
        monkeypatch.setattr(adm, "probe_host", lambda: adm.replace(probe, mem_available_bytes=1))
    elif gate == "pool":
        monkeypatch.setattr(adm, "probe_pool", lambda _: PoolCheck(500, SliceMemory(900, 0, 1000, 2000)))
    elif gate == "slots":
        monkeypatch.setattr(adm, "probe_test_slots", lambda: adm.SlotQueueProbe(20, 4))
    elif gate == "disk":
        monkeypatch.setattr(
            adm,
            "check_disk",
            lambda *_a, **_k: (
                adm.DiskCheck(probe=adm.DiskProbe(used_bytes=99, free_bytes=1), refused=True),
                "disk refuses",
            ),
        )
        monkeypatch.setattr(adm, "maybe_alert_disk", lambda *_a, **_k: None)
    missing = {key: {"avg10": None, "avg60": None, "avg300": None, "unknown": "missing"} for key in pressure()}
    baseline = adm.evaluate("danger", tmp_path / "tasks", thresholds=LIMITS, record_shadow=False)
    assert not journal.exists()
    for psi in (pressure(99, 99), pressure(), missing):
        monkeypatch.setattr(shadow, "read_pressure", lambda _, p=psi: p)
        decision = adm.evaluate("danger", tmp_path / "tasks", thresholds=LIMITS)
        assert decision.admitted is (gate == "none")
        assert decision.disk_refused is (gate == "disk")
        assert adm.replace(decision, psi_shadow=None) == adm.replace(baseline, psi_shadow=None)
    day = next(journal.glob("*.jsonl")).stem
    assert shadow.compare_day(journal, day)["samples"] == 3


@pytest.mark.parametrize("value", ["/private/location", "a\nb", "x" * 97, 4])
def test_task_labels_cannot_emit_paths_or_unbounded_text(value):
    assert shadow.label(value) == "unknown"


@pytest.mark.parametrize("stage", ["read_pressure", "observe", "label", "transition"])
@pytest.mark.parametrize("error", [RuntimeError, TypeError, KeyError, AttributeError, OverflowError, OSError, ValueError])
@pytest.mark.parametrize("refused", [False, True])
def test_observer_exceptions_are_unknown_and_preserve_admission(host, tmp_path, monkeypatch, stage, error, refused):
    journal, probe = host
    if refused:
        monkeypatch.setattr(adm, "probe_host", lambda: adm.replace(probe, load1=100))
    monkeypatch.setattr(adm, "scan_task_records", lambda *_a, **_kw: adm.WorkerScan(("writer",), ()))
    baseline = adm.evaluate("danger", tmp_path / "tasks", thresholds=LIMITS)

    def broken(*_args, **_kwargs):
        raise error("/private/observer-detail")

    monkeypatch.setattr(shadow, stage, broken)
    if stage == "transition":
        # Exercise the no-journal test seam as well as the real journal path.
        monkeypatch.delenv(shadow.DIRECTORY_ENV)
    decision = adm.evaluate("danger", tmp_path / "tasks", thresholds=LIMITS)
    assert adm.replace(decision, psi_shadow=None) == adm.replace(baseline, psi_shadow=None)
    diagnostic = decision.psi_shadow
    assert diagnostic["psi"] == {"decision": "unknown", "low_since": None, "reason": "observer_error"}
    assert diagnostic["observer_error"] == error.__name__
    assert diagnostic["persistence"] == "unknown: observer_error"
    assert "private" not in json.dumps(diagnostic)
    assert "PSI shadow unknown" in decision.summary()
    # An observer failure must not add a successful journal observation.
    assert sum(len(p.read_text().splitlines()) for p in journal.glob("*.jsonl")) == 1
    if refused:
        early = adm.precheck("danger", thresholds=LIMITS)
        assert early.admitted is False
        if stage != "label":  # the cheap path has no task labels to filter
            assert early.psi_shadow["psi"]["decision"] == "unknown"
    else:
        assert adm.precheck("danger", thresholds=LIMITS) is None


def test_journal_records_refusal_reason_mode_and_psi_total_delta_for_readers_writers_and_placed(
    tmp_path, monkeypatch
):
    """Defect class: admission journal drops mode, refusal reason, or PSI total delta for readers or placed runs (#2960)."""
    import time

    journal = tmp_path / "shadow"
    monkeypatch.setenv(shadow.DIRECTORY_ENV, str(journal))
    probe = adm.HostProbe(12 * 1024**3, 0, 8, True)
    monkeypatch.setattr(adm, "probe_host", lambda: probe)
    monkeypatch.setattr(adm, "probe_disk", lambda: adm.DiskProbe(used_bytes=10, free_bytes=90))
    monkeypatch.setattr(adm, "probe_pool", lambda _: PoolCheck(0, SliceMemory(100, 0, 1000, 2000)))
    monkeypatch.setattr(adm, "probe_test_slots", lambda: adm.SlotQueueProbe(0, 4))
    monkeypatch.setattr(shadow, "read_pressure", lambda _: pressure(0, 0))

    samples = iter([
        adm.MemoryPressureSample(avg10=1.0, avg60=1.0, avg300=0.0, total=1000, sampled_at=time.monotonic()),
        adm.MemoryPressureSample(avg10=25.0, avg60=10.0, avg300=0.0, total=3500, sampled_at=time.monotonic()),
        adm.MemoryPressureSample(avg10=2.0, avg60=1.0, avg300=0.0, total=4100, sampled_at=time.monotonic()),
        adm.MemoryPressureSample(avg10=0.0, avg60=0.0, avg300=0.0, total=200, sampled_at=time.monotonic()),
    ])
    monkeypatch.setattr(adm, "probe_memory_pressure", lambda: next(samples))
    tasks = tmp_path / "tasks"

    ro_admit = adm.evaluate("read-only", tasks, thresholds=LIMITS)
    assert ro_admit.admitted is True
    ro_refuse = adm.evaluate("read-only", tasks, thresholds=LIMITS)
    assert ro_refuse.admitted is False and ro_refuse.memory_pressure_reason == adm.MEMORY_PRESSURE_HIGH
    placed_admit = adm.evaluate("workspace-write", tasks, thresholds=LIMITS, placed=True)
    assert placed_admit.admitted is True
    orch_admit = adm.evaluate("workspace-write", tasks, thresholds=LIMITS, orchestrator=True)
    assert orch_admit.admitted is True

    day_file = next(journal.glob("*.jsonl"))
    rows = [json.loads(line) for line in day_file.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 4
    assert [(r["mode"], r["placed"], r["refusal_reason"], r["memory_psi_total"], r["memory_psi_total_delta"]) for r in rows] == [
        ("read-only", False, None, 1000, None),
        ("read-only", False, "memory_pressure_high", 3500, 2500),
        ("workspace-write", True, None, 4100, 600),
        ("orchestrator", False, None, 200, None),
    ]
    report = shadow.compare_day(journal, day_file.stem)
    assert report["samples"] == 4 and report["invalid_rows"] == 0


def test_full_trial_replay_preserves_serialized_admission(host, tmp_path, monkeypatch):
    """Replay the pre-trial writer, reader and locked decisions with both directions of disagreement."""
    import hashlib

    from lu_machinery.dispatcher import placement

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    journal, probe = host
    monkeypatch.setattr(adm, "datetime", Frozen)
    monkeypatch.setattr(shadow, "datetime", Frozen)
    monkeypatch.setattr(adm, "probe_memory_pressure", lambda: adm.MemoryPressureSample(0, 0, 0, 0, adm.time.monotonic()))
    limits = adm.replace(LIMITS, max_load_per_cpu=1)
    records = []
    tasks = tmp_path / "tasks"
    for load, cpu in [(9, 0), (1, 41)]:
        monkeypatch.setattr(adm, "probe_host", lambda load=load: adm.replace(probe, load1=load))
        monkeypatch.setattr(shadow, "read_pressure", lambda _, cpu=cpu: {**pressure(), "cpu.some": pressure(cpu)["cpu.some"]})
        early = adm.precheck("danger", thresholds=limits)
        records.append(early.to_record() if early else None)
        with adm.admission_lock(tasks):
            for mode in ("danger", "read-only"):
                records.append(adm.evaluate(mode, tasks, thresholds=limits).to_record())
        snap = placement.Snapshot("peer", 1, True, 8, classes=frozenset({"review"}), load_per_cpu=load / 8,
                                  memory_psi_some_avg10=0, memory_psi_some_avg60=0, memory_psi_age_s=0)
        records.append(placement.place(
            placement.PlacementSettings(enabled=True), task_class=placement.ClassReserve("review", 1),
            snapshots=lambda snap=snap: {"peer": snap}, now=1, quarantined=lambda _: False, max_load_per_cpu=1,
            server_full_limits=limits.server_full,
        ).to_record())
    # The workers' own slice was added later (#2960). Without its fields every other byte must stay as it was.
    for record in records:
        if record is not None and "psi_shadow" in record:
            added = [record.pop(key) for key in ("dispatch_nonreclaimable_gib", "dispatch_limit_gib")]
            added += [record["psi_shadow"]["attribution"].pop(key)
                      for key in ("dispatch_nonreclaimable_bytes", "dispatch_limit_bytes")]
            assert added == [None] * 4
            assert record.pop("pool_binding_group") in (None, "lu.slice")  # A precheck measures no pool.
    # Canonical task and placement record bytes captured at 37d0280832eb with the clock held fixed.
    assert hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest() == "9c30a3ed515fbd0a823e938bd194ff0c01fbd954f301555a0a4afb63b39cf414"
    rows = (journal / "server-full" / "decisions.jsonl").read_text().splitlines()
    assert [json.loads(row)["server"] for row in rows] == ["main", "main", "main", "peer"] * 2


@pytest.mark.parametrize(("field", "limit"), [
    ("load_per_cpu", 1.5), ("cpu_avg10", 40), ("cpu_avg60", 30), ("io_full_avg60", 7),
    ("memory_avg10", 20), ("memory_avg60", 15), ("age_s", 5),
])
def test_full_trial_closes_only_above_each_limit_or_on_invalid_readings(field, limit):
    from lu_machinery.orchestration import server_full as full

    limits = adm.load_thresholds({}).server_full
    sample = full.Readings(0, 0, 0, 0, 0, 0, 0)
    for value in (limit - 0.001, limit):
        assert full.closed_by(sample._replace(**{field: value}), limits) is None
    assert full.closed_by(sample._replace(**{field: limit + 0.001}), limits) == field
    for value in (None, True, -0.01, float("nan"), float("inf"), "1", 10**999):
        assert full.closed_by(sample._replace(**{field: value}), limits) == f"unknown:{field}"


def test_full_trial_switch_keeps_other_refusals_and_observer_failure_is_harmless(host, tmp_path, monkeypatch):
    journal, probe = host
    limits = adm.replace(LIMITS, max_load_per_cpu=1)
    monkeypatch.setattr(adm, "probe_host", lambda: adm.replace(probe, load1=9))
    monkeypatch.setattr(shadow, "read_pressure", lambda _: pressure())
    old = adm.evaluate("danger", tmp_path, thresholds=limits)
    assert old.limits_hit == ("load",)
    path = journal / "server-full" / "decisions.jsonl"
    row = json.loads(path.read_text())
    assert (row["current"], row["trial"], row["server"], row["kind"]) == ("load", None, "main", "danger")
    active = adm.replace(limits, server_full=adm.replace(limits.server_full, enforce=True))
    assert adm.precheck("danger", thresholds=active) is None
    for mode in ("danger", "read-only"):
        assert adm.evaluate(mode, tmp_path, thresholds=active).admitted
        monkeypatch.setattr(adm, "probe_host", lambda: adm.replace(probe, load1=9, mem_available_bytes=1))
        assert adm.evaluate(mode, tmp_path, thresholds=active).limits_hit == ("host_memory",)
        monkeypatch.setattr(adm, "probe_host", lambda: adm.replace(probe, load1=9))
    monkeypatch.setattr(shadow, "read_pressure", lambda _: pressure(80))
    assert not adm.evaluate("read-only", tmp_path, thresholds=active).admitted
    path.unlink()
    path.mkdir()
    assert adm.evaluate("danger", tmp_path, thresholds=limits).failures == old.failures


def test_full_trial_report_accounts_for_lost_rows_and_correlates_only_prior_hour(host, tmp_path, monkeypatch, capsys):
    from lu_machinery.orchestration import server_full as full

    journal, _ = host
    root = journal / "server-full"
    start = NOW.timestamp()
    monkeypatch.setattr(full, "_now", lambda: start)
    adm.precheck("danger", thresholds=LIMITS)
    monkeypatch.setattr(full, "_now", lambda: start + 3601)
    adm.precheck("danger", thresholds=LIMITS)
    tasks = tmp_path / "tasks"
    monkeypatch.setattr(full, "_now", lambda: start + 3610)
    with adm.admission_lock(tasks), pytest.raises(adm.AdmissionLockTimeout), adm.admission_lock(tasks, timeout_s=0):
        pytest.fail("contended")
    monkeypatch.setattr(full, "_now", lambda: start + 3620)
    adm.precheck("danger", thresholds=LIMITS)
    journal_file = root / "decisions.jsonl"
    journal_file.write_bytes(journal_file.read_bytes().rsplit(b"\n", 2)[0] + b"\n{bad\n")
    kernel = tmp_path / "kernel"
    kernel.write_text(json.dumps({"__REALTIME_TIMESTAMP": str(int((start + 3605) * 1e6)),
                                  "MESSAGE": "Out of memory: Killed process 1 (private)"}) + "\n")
    empty = tmp_path / "empty"
    empty.touch()
    before = journal_file.read_bytes()
    assert full.main(["--directory", str(root), "--since", NOW.isoformat(), "--hours", "2",
                      "--main-kernel", str(kernel), "--peer-kernel", str(empty)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["decisions"] == report["current_open_trial_closed"] == 2
    assert report["current_closed_trial_open"] == 0 and report["missing"] == 1
    assert [event["event"] for event in report["events"]] == ["oom", "lock_timeout"]
    for event in report["events"]:
        assert [r["timestamp"] for r in event["prior_hour"]] == [start + 3601]
    assert "private" not in json.dumps(report)
    monkeypatch.setattr(full, "_now", lambda: start + 48 * 3600)
    adm.precheck("danger", thresholds=LIMITS)
    assert journal_file.read_bytes() == before


def test_same_effective_limit_keeps_both_sampled_limits_and_old_rows(host, tmp_path, monkeypatch):
    """70/100 cannot tell a soft limit from a fallback to memory.max."""
    journal, _ = host
    shadow.observe(journal, pressure(), context() | {"memory_psi_total": 1})
    samples = iter([
        SliceMemory(72, 2, 100, None), SliceMemory(72, 2, None, 100),
        SliceMemory(72, 2, None, None), None,
    ])
    monkeypatch.setattr(adm, "probe_pool", lambda _: PoolCheck(0, SliceMemory(80, 0, 150, 200), dispatch=next(samples)))
    for _ in range(4):
        decision = adm.evaluate("read-only", tmp_path / "tasks", thresholds=LIMITS)
        assert decision.admitted
        assert "memory_admission" not in decision.to_record()["psi_shadow"]
    path, = journal.glob("*.jsonl")
    old, *rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert "memory_admission" not in old
    assert shadow.compare_day(journal, path.stem)["samples"] == 5
    assert [(r["attribution"]["dispatch_nonreclaimable_bytes"], r["attribution"]["dispatch_limit_bytes"])
            for r in rows] == [(70, 100), (70, 100), (70, None), (None, None)]
    assert [r["memory_admission"] for r in rows] == [
        dict(stage="evaluate", rule_version="pool-headroom.v1", run_hash=None,
             pool_high=150, pool_max=200, dispatch_high=high, dispatch_max=maximum)
        for high, maximum in [(100, "max"), ("max", 100), ("max", "max"), (None, None)]
    ]


@pytest.mark.parametrize("valid", [True, False])
def test_live_probe_journal_cannot_change_capacity_or_publish_free_text(host, tmp_path, monkeypatch, valid):
    """Retry logging failures must never erase the pressure readings used by server admission."""
    from lu_machinery.dispatcher.placement_base import run_hash

    journal, _ = host
    key = run_hash("private-worker", "ab" * 16) if valid else "private/path"
    monkeypatch.setattr(shadow, "read_pressure", lambda _: pressure())
    monkeypatch.setattr(adm, "scan_task_records", lambda *a, **kw: adm.WorkerScan(("private-worker",), ()))
    monkeypatch.setattr(adm, "probe_pool", lambda _: PoolCheck(0, SliceMemory(72, 0, None, 150), dispatch=SliceMemory(70, 0, 100, 110)))
    limits = adm.replace(LIMITS, server_full=adm.replace(LIMITS.server_full, enforce=True))
    tasks = tmp_path / "tasks"
    baseline = adm.evaluate("read-only", tasks, thresholds=limits, record_shadow=False)
    assert baseline.admitted
    assert not journal.exists()
    for stage in ("placement", "queue", "retry"):
        decision = adm.evaluate("read-only", tasks, thresholds=limits, record_shadow=False,
                                trial_phase=stage, run_hash=key)
        assert adm.replace(decision, psi_shadow=None) == adm.replace(baseline, psi_shadow=None)
    path, = journal.glob("*.jsonl")
    raw = path.read_text()
    assert "private" not in raw
    evidence = [json.loads(line)["memory_admission"] for line in raw.splitlines()]
    assert evidence == [
        dict(stage=stage, rule_version="pool-headroom.v1", run_hash=key if valid else None,
             pool_high="max", pool_max=150, dispatch_high=100, dispatch_max=110)
        for stage in ("placement", "queue", "retry")
    ]

    def broken(*a, **kw):
        raise RuntimeError("observer failed")

    monkeypatch.setattr(shadow, "observe", broken)
    assert adm.evaluate("read-only", tasks, thresholds=limits, record_shadow=False, trial_phase="retry").admitted
