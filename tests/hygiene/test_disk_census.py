"""Disk census (#2302, #3198): a census reports complete only when it adds up, and no host path leaves it.

Defect classes (approved by claude-cto for this file):
- categories that do not add up to the filesystem's used bytes are reported as complete;
- a host path leaks into the census output or the API reading;
- unreadable service-owned directories stay unmeasured despite a valid root state-root textfile, or are double-counted;
- stale, failed, symlinked, writable, malformed or incomplete state-root inputs mask unreadable space as complete;
- invalid, duplicate or nested state-root settings allow double-counting or unsafe reads.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest
from prometheus_client.parser import text_string_to_metric_families

from lu_machinery.api import ops_router
from lu_machinery.hygiene import disk_census

MiB = 1024 * 1024


def _write(path: Path, size: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))
    return path


def _tree(root: Path) -> Path:
    """A filesystem stand-in: two categories (one nested in the other), a hard link across them, and a rest."""
    fs = root / "fs"
    _write(fs / "records" / "old" / "a.bin", 2 * MiB)
    _write(fs / "records" / "new" / "b.bin", MiB)
    _write(fs / "records" / "cache" / "c.bin", 3 * MiB)  # the nested, more specific category
    os.link(fs / "records" / "cache" / "c.bin", fs / "records" / "new" / "c-link.bin")
    _write(fs / "rest" / "d.bin", MiB)
    old = 30 * 86400
    for path in (fs / "records" / "old" / "a.bin", fs / "records" / "old"):
        stamp = path.stat().st_mtime - old
        os.utime(path, (stamp, stamp))
    return fs


def _allocated(fs: Path) -> int:
    """Independent oracle: allocated bytes of every inode below ``fs`` (itself included), each counted once."""
    seen: set[int] = set()
    total = 0
    for directory, dirs, files in os.walk(fs):
        for name in [".", *dirs, *files]:
            info = os.lstat(os.path.join(directory, name))
            if info.st_ino not in seen:
                seen.add(info.st_ino)
                total += info.st_blocks * 512
    return total


def _settings(fs: Path, prom_out: Path, *, budget: float = 60.0) -> disk_census.Settings:
    return disk_census.parse_settings({
        "schema": disk_census.SETTINGS_SCHEMA,
        "server": "host-teacher",
        "prom_out": str(prom_out),
        "time_budget_s": budget,
        "filesystems": [{"name": "root", "path": str(fs), "categories": [
            {"name": "work_records", "paths": [str(fs / "records")], "retention_days": 7},
            {"name": "download_caches", "paths": [str(fs / "records" / "cache"), str(fs / "absent")]},
        ]}],
    })


def _statvfs(used: int) -> Callable[[int], SimpleNamespace]:
    return lambda _path: SimpleNamespace(f_blocks=10 * used, f_bfree=9 * used, f_frsize=1)


def _by_name(result: disk_census.FilesystemResult) -> dict[str, disk_census.CategoryResult]:
    return {category.name: category for category in result.categories}


@pytest.fixture
def fs(tmp_path: Path) -> Path:
    return _tree(tmp_path)


def test_census_adds_up_and_reports_complete_only_within_tolerance(fs: Path, tmp_path: Path) -> None:
    """Defect class: categories that do not add up to used bytes are reported as complete."""
    exact = _allocated(fs)
    settings = _settings(fs, tmp_path / "out.prom")
    [result] = disk_census.run_census(settings, statvfs=_statvfs(exact))
    categories = _by_name(result)
    assert result.complete and result.reason == disk_census.REASON_NONE
    # Every byte is attributed exactly once: the hard link splits its file's blocks, nothing is counted twice.
    assert abs(result.measured_bytes() - exact) < 1
    # The nested category wins its path; the link from the outer category carries half the shared file.
    shared = os.lstat(fs / "records" / "cache" / "c.bin").st_blocks * 512
    assert categories["download_caches"].bytes > shared / 2
    assert categories["download_caches"].missing_paths == 1
    assert categories["unclassified"].bytes >= os.lstat(fs / "rest" / "d.bin").st_blocks * 512
    # Retention: only the 30-day-old item is over the 7-day limit.
    assert categories["work_records"].items == 2
    assert categories["work_records"].over_limit_bytes == pytest.approx(
        os.lstat(fs / "records" / "old" / "a.bin").st_blocks * 512 + os.lstat(fs / "records" / "old").st_blocks * 512)
    assert categories["download_caches"].over_limit_bytes is None

    # More used than measured (unreadable data, metadata): incomplete, never silently complete.
    [short] = disk_census.run_census(settings, statvfs=_statvfs(int(exact * 1.05)))
    assert not short.complete and short.reason == disk_census.REASON_UNMEASURED
    # More measured than used means double counting: incomplete as well.
    [over] = disk_census.run_census(settings, statvfs=_statvfs(int(exact * 0.95)))
    assert not over.complete and over.reason == disk_census.REASON_OVERCOUNT


def test_budget_overrun_is_incomplete_and_withholds_partial_bytes(fs: Path, tmp_path: Path, monkeypatch) -> None:
    """Defect class: a walk cut short by the time budget is reported as a complete, smaller category."""
    monkeypatch.setattr(disk_census, "_DEADLINE_STRIDE", 1)
    ticks = iter(range(10_000))
    settings = _settings(fs, tmp_path / "out.prom", budget=10)
    [result] = disk_census.run_census(settings, clock=lambda: float(next(ticks)), statvfs=_statvfs(_allocated(fs)))
    assert not result.complete and result.reason == disk_census.REASON_BUDGET
    # The budget stops a walk midway, so a category holds bytes it must not publish.
    assert any(category.bytes and not category.complete for category in result.categories)
    document = disk_census.summary(settings, [result], now=0.0, duration_s=1.0)
    families = {f.name: f for f in text_string_to_metric_families(disk_census.render_prometheus(document))}
    complete = {s.labels["category"]: s.value for s in families["lu_disk_census_category_complete"].samples}
    reported = {s.labels["category"] for s in families["lu_disk_census_category_bytes"].samples}
    assert reported == {name for name, value in complete.items() if value == 1}
    [fs_complete] = families["lu_disk_census_filesystem_complete"].samples
    assert fs_complete.value == 0 and fs_complete.labels["reason"] == disk_census.REASON_BUDGET
    # The remainder is used minus the published bytes, so a partial walk is not counted as attributed.
    [unmeasured] = families["lu_disk_census_filesystem_unmeasured_bytes"].samples
    published = sum(s.value for s in families["lu_disk_census_category_bytes"].samples)
    assert unmeasured.value == pytest.approx(result.used_bytes - published, abs=1)


def _vector(prom_text: str, **scrape_labels: str) -> list[dict]:
    """The textfile as Prometheus would answer an instant query, scrape labels added."""
    rows = []
    for family in text_string_to_metric_families(prom_text):
        for sample in family.samples:
            rows.append({"metric": {"__name__": sample.name, **sample.labels, **scrape_labels},
                         "value": [1.0, repr(float(sample.value))]})
    return rows


@pytest.fixture
def census_run(fs: Path, tmp_path: Path, capsys) -> Iterator[tuple[str, str]]:
    prom_out = tmp_path / "textfile" / "lu_disk_census.prom"
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({
        "schema": disk_census.SETTINGS_SCHEMA, "server": "host-teacher", "prom_out": str(prom_out),
        "filesystems": [{"name": "root", "path": str(fs), "categories": [
            {"name": "work_records", "paths": [str(fs / "records")], "retention_days": 7, "item_depth": 2}]}],
    }), encoding="utf-8")
    settings_file.chmod(0o600)
    code = disk_census.main(["--settings", str(settings_file), "--json"])
    assert code in (0, 1)  # the tmp filesystem holds more than the stand-in, so the census may be incomplete
    yield capsys.readouterr().out, prom_out.read_text(encoding="utf-8")


def test_no_host_path_in_census_output_or_api_reading(census_run, tmp_path: Path, monkeypatch) -> None:
    """Defect class: a host path leaks into the census output or the API reading."""
    summary_json, prom_text = census_run
    secret = str(tmp_path)
    assert secret not in summary_json and secret not in prom_text
    assert json.loads(summary_json)["filesystems"][0]["categories"][0]["category"] == "work_records"

    current = _vector(prom_text, instance=f"{secret}:9100", job="node")
    week_ago = [row for row in current if row["metric"]["__name__"] == "lu_disk_census_category_bytes"]
    answers = {ops_router._DISK_CURRENT_QUERY: current, ops_router._DISK_WEEK_AGO_QUERY: week_ago,
               ops_router._DISK_UNREPORTED_QUERY: []}
    monkeypatch.setattr(ops_router, "_prometheus_vector", lambda query: answers[query])
    reading = ops_router._disk_reading()
    assert secret not in json.dumps(reading)
    [server] = reading["servers"]
    assert reading["status"] == "ok" and server["server"] == "host-teacher" and server["status"] == "ok"
    rows = {row["category"]: row for row in server["filesystems"][0]["categories"]}
    assert rows["work_records"]["change_7d_bytes"] == 0 and rows["work_records"]["retention_days"] == 7
    assert reading["unreported_servers"] == 0

    # A series whose label carries a path is refused as a whole, never echoed, even when well-formed otherwise.
    leaked = [*current, *({"metric": {"__name__": name, "server": "host-teacher", "filesystem": "root",
                                      "category": secret}, "value": [1.0, "1"]}
                          for name in ("lu_disk_census_category_bytes", "lu_disk_census_category_complete"))]
    answers[ops_router._DISK_CURRENT_QUERY] = leaked
    refused = ops_router._disk_reading()
    assert refused["status"] == "unknown" and refused["reason_code"] == "invalid_series"
    assert secret not in json.dumps(refused)


def test_settings_refuse_unsafe_names_and_overlaps(tmp_path: Path) -> None:
    """Defect class: a host path leaks through a settings name, or overlapping paths count bytes twice."""
    base = {"schema": disk_census.SETTINGS_SCHEMA, "server": "host-teacher", "prom_out": str(tmp_path / "x.prom")}

    def fs_with(*categories: dict) -> dict:
        return {**base, "filesystems": [{"name": "root", "path": str(tmp_path), "categories": list(categories)}]}

    bad = [
        fs_with({"name": "a/b", "paths": [str(tmp_path / "a")]}),
        fs_with({"name": "a", "paths": [str(tmp_path / "a")]}, {"name": "b", "paths": [str(tmp_path / "a")]}),
        fs_with({"name": "a", "paths": [str(tmp_path / "a"), str(tmp_path / "a" / "b")]}),
        fs_with({"name": "unclassified", "paths": [str(tmp_path / "a")]}),
        fs_with({"name": "a", "paths": ["/elsewhere"]}),
        {**fs_with(), "server": "10.0.0.1"},
    ]
    for document in bad:
        with pytest.raises(disk_census.SettingsError):
            disk_census.parse_settings(document)


def _state_root_prom(
    path: Path,
    roots: dict[str, int],
    *,
    ok: int | None = 1,
    scraped_at: float | None = 1_700_000_000.0,
    mode: int = 0o644,
    extra_lines: tuple[str, ...] = (),
) -> Path:
    """Write a Prometheus textfile matching the host state-root collector format."""
    lines = [
        "# HELP lu_state_root_used_bytes Allocated bytes under the configured state root on its filesystem.",
        "# TYPE lu_state_root_used_bytes gauge",
    ]
    for name, used in roots.items():
        lines.append(f'lu_state_root_used_bytes{{root="{name}"}} {used}')
    if ok is not None:
        lines.extend([
            "# HELP lu_state_root_collect_ok Whether all configured state roots were measured successfully.",
            "# TYPE lu_state_root_collect_ok gauge",
            f"lu_state_root_collect_ok {ok}",
        ])
    if scraped_at is not None:
        lines.extend([
            "# HELP lu_state_root_textfile_scraped_unixtime Unix time of the last state-root collection.",
            "# TYPE lu_state_root_textfile_scraped_unixtime gauge",
            f"lu_state_root_textfile_scraped_unixtime {int(scraped_at)}",
        ])
    lines.extend(extra_lines)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(mode)
    return path


def _restricted_tree(root: Path) -> tuple[Path, dict[str, int], list[Path]]:
    """Held-out filesystem with unreadable category roots and subdirs; returns (fs, oracle_bytes, locked_dirs)."""
    fs = root / "heldout"
    _write(fs / "work" / "a.bin", MiB)
    _write(fs / "runners" / "r2" / "work.bin", 4 * MiB)
    _write(fs / "backups" / "header.bin", 64 * 1024)
    _write(fs / "backups" / "replicas" / "snap.bin", 3 * MiB)
    _write(fs / "logs" / "private" / "audit.log", 2 * MiB)
    _write(fs / "rest" / "other.bin", MiB)
    oracle = {
        "total": _allocated(fs),
        "runner_2": _allocated(fs / "runners" / "r2"),
        "backups": _allocated(fs / "backups"),
        "logs": _allocated(fs / "logs"),
    }
    locked = [fs / "runners" / "r2", fs / "backups" / "replicas", fs / "logs" / "private"]
    for directory in locked:
        directory.chmod(0o000)
    return fs, oracle, locked


def test_state_root_supplement_recovers_unreadable_trees_without_double_count(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """Defect class: unreadable service-owned directories stay unmeasured despite a valid state-root textfile, or are double-counted."""
    fs, oracle, locked = _restricted_tree(tmp_path)
    now = 1_700_000_100.0
    prom_out = tmp_path / "out" / "lu_disk_census.prom"
    state_prom = _state_root_prom(
        tmp_path / "collector" / "lu_state_root_usage.prom",
        {
            "actions_runner_2": oracle["runner_2"],
            "litestream": oracle["backups"],
            "var_log": oracle["logs"],
            "vanished_runner": 5 * MiB,
        },
        scraped_at=now - 120.0,
    )
    settings_doc = {
        "schema": disk_census.SETTINGS_SCHEMA,
        "server": "host-peer",
        "prom_out": str(prom_out),
        "filesystems": [{
            "name": "root",
            "path": str(fs),
            "categories": [
                {"name": "work_records", "paths": [str(fs / "work")]},
                {"name": "ci_runners", "paths": [str(fs / "runners" / "r2"), str(fs / "runners" / "missing")]},
                {"name": "local_backups", "paths": [str(fs / "backups")]},
                {"name": "logs_telemetry", "paths": [str(fs / "logs")], "retention_days": 30},
            ],
        }],
    }
    try:
        # Reproduce the baseline defect without state-root coverage: unreadable roots leave >2% unmeasured.
        baseline_settings = disk_census.parse_settings(settings_doc)
        [baseline] = disk_census.run_census(baseline_settings, now=now, statvfs=_statvfs(oracle["total"]))
        base_cats = _by_name(baseline)
        assert not baseline.complete and baseline.reason == disk_census.REASON_UNMEASURED
        assert base_cats["ci_runners"].bytes == 0 and base_cats["ci_runners"].unreadable_paths == 1
        assert base_cats["local_backups"].unreadable_dirs == 1

        # With state-root supplement through the normal CLI entry point, the true inventory matches the oracle.
        supplemented = {
            **settings_doc,
            "state_root_prom": str(state_prom),
            "state_root_max_age_s": 3600,
            "filesystems": [{
                "name": "root",
                "path": str(fs),
                "categories": [
                    {"name": "work_records", "paths": [str(fs / "work")]},
                    {
                        "name": "ci_runners",
                        "paths": [str(fs / "runners" / "r2"), str(fs / "runners" / "missing")],
                        "state_roots": {
                            str(fs / "runners" / "r2"): "actions_runner_2",
                            str(fs / "runners" / "missing"): "vanished_runner",
                        },
                    },
                    {
                        "name": "local_backups",
                        "paths": [str(fs / "backups")],
                        "state_roots": {str(fs / "backups"): "litestream"},
                    },
                    {
                        "name": "logs_telemetry",
                        "paths": [str(fs / "logs")],
                        "retention_days": 30,
                        "state_roots": {str(fs / "logs"): "var_log"},
                    },
                ],
            }],
        }
        settings_file = tmp_path / "disk-census.json"
        settings_file.write_text(json.dumps(supplemented), encoding="utf-8")
        settings_file.chmod(0o600)
        monkeypatch.setattr(disk_census.os, "statvfs", _statvfs(oracle["total"]))
        monkeypatch.setattr(disk_census.time, "time", lambda: now)

        code = disk_census.main(["--settings", str(settings_file), "--json"])
        stdout = capsys.readouterr().out
        prom_text = prom_out.read_text(encoding="utf-8")
        assert code == 0
        assert str(tmp_path) not in stdout and str(tmp_path) not in prom_text

        report = json.loads(stdout)
        [fs_report] = report["filesystems"]
        assert fs_report["complete"] is True and fs_report["incomplete_reason"] is None
        assert fs_report["unreadable_dirs"] == 0
        assert abs(fs_report["unmeasured_bytes"]) <= 1
        by_name = {c["category"]: c for c in fs_report["categories"]}
        # Exact totals: readable parent of local_backups is not double-counted; missing path gets no bytes.
        assert by_name["ci_runners"]["bytes"] == oracle["runner_2"]
        assert by_name["ci_runners"]["missing_paths"] == 1
        assert by_name["ci_runners"]["state_root_paths"] == 1
        assert by_name["local_backups"]["bytes"] == oracle["backups"]
        assert by_name["logs_telemetry"]["bytes"] == oracle["logs"]
        # Aggregate state roots do not inspect mtimes, so oldest age and over-limit bytes stay unknown, never 0.
        assert by_name["logs_telemetry"]["oldest_item_age_s"] is None
        assert by_name["logs_telemetry"]["over_limit_bytes"] is None

        # Prometheus output validates cleanly through the Monitor API reader.
        current = _vector(prom_text, instance="peer:9100", job="node")
        answers = {
            ops_router._DISK_CURRENT_QUERY: current,
            ops_router._DISK_WEEK_AGO_QUERY: [],
            ops_router._DISK_UNREPORTED_QUERY: [],
        }
        monkeypatch.setattr(ops_router, "_prometheus_vector", lambda query: answers[query])
        monkeypatch.setattr(ops_router.time, "time", lambda: now)
        reading = ops_router._disk_reading()
        assert reading["status"] == "ok"
        server = {row["server"]: row for row in reading["servers"]}["host-peer"]
        assert server["status"] == "ok" and server["filesystems"][0]["complete"] is True
        api_cats = {row["category"]: row for row in server["filesystems"][0]["categories"]}
        assert api_cats["ci_runners"]["bytes"] == oracle["runner_2"]
        assert api_cats["logs_telemetry"]["over_limit_bytes"] is None
    finally:
        for directory in locked:
            directory.chmod(0o700)


def test_state_root_untrusted_or_stale_preserves_incomplete_reporting(tmp_path: Path) -> None:
    """Defect class: stale, failed, symlinked, writable, malformed or incomplete state-root inputs mask unreadable space as complete."""
    fs, oracle, locked = _restricted_tree(tmp_path)
    now = 1_700_000_500.0
    prom_out = tmp_path / "out.prom"

    def run_with(state_prom_path: Path) -> disk_census.FilesystemResult:
        settings = disk_census.parse_settings({
            "schema": disk_census.SETTINGS_SCHEMA,
            "server": "host-peer",
            "prom_out": str(prom_out),
            "state_root_prom": str(state_prom_path),
            "state_root_max_age_s": 300,
            "filesystems": [{
                "name": "root",
                "path": str(fs),
                "categories": [
                    {
                        "name": "ci_runners",
                        "paths": [str(fs / "runners" / "r2")],
                        "state_roots": {str(fs / "runners" / "r2"): "actions_runner_2"},
                    },
                    {
                        "name": "local_backups",
                        "paths": [str(fs / "backups")],
                        "state_roots": {str(fs / "backups"): "litestream"},
                    },
                    {
                        "name": "logs_telemetry",
                        "paths": [str(fs / "logs")],
                        "state_roots": {str(fs / "logs"): "var_log"},
                    },
                ],
            }],
        })
        [result] = disk_census.run_census(settings, now=now, statvfs=_statvfs(oracle["total"]))
        return result

    try:
        valid = _state_root_prom(
            tmp_path / "valid.prom",
            {"actions_runner_2": oracle["runner_2"], "litestream": oracle["backups"], "var_log": oracle["logs"]},
            scraped_at=now - 10.0,
        )
        symlink_prom = tmp_path / "link.prom"
        symlink_prom.symlink_to(valid)

        cases = [
            tmp_path / "absent.prom",
            _state_root_prom(
                tmp_path / "stale.prom",
                {"actions_runner_2": oracle["runner_2"], "litestream": oracle["backups"], "var_log": oracle["logs"]},
                scraped_at=now - 600.0,
            ),
            _state_root_prom(
                tmp_path / "future.prom",
                {"actions_runner_2": oracle["runner_2"], "litestream": oracle["backups"], "var_log": oracle["logs"]},
                scraped_at=now + 600.0,
            ),
            _state_root_prom(
                tmp_path / "failed_ok.prom",
                {"actions_runner_2": oracle["runner_2"], "litestream": oracle["backups"], "var_log": oracle["logs"]},
                ok=0,
                scraped_at=now - 10.0,
            ),
            _state_root_prom(
                tmp_path / "missing_ok.prom",
                {"actions_runner_2": oracle["runner_2"], "litestream": oracle["backups"], "var_log": oracle["logs"]},
                ok=None,
                scraped_at=now - 10.0,
            ),
            _state_root_prom(
                tmp_path / "writable.prom",
                {"actions_runner_2": oracle["runner_2"], "litestream": oracle["backups"], "var_log": oracle["logs"]},
                scraped_at=now - 10.0,
                mode=0o664,
            ),
            symlink_prom,
            _state_root_prom(
                tmp_path / "missing_root.prom",
                {"litestream": oracle["backups"], "var_log": oracle["logs"]},
                scraped_at=now - 10.0,
            ),
            _state_root_prom(
                tmp_path / "negative.prom",
                {"actions_runner_2": -1, "litestream": oracle["backups"], "var_log": oracle["logs"]},
                scraped_at=now - 10.0,
            ),
        ]
        for candidate in cases:
            result = run_with(candidate)
            cats = _by_name(result)
            assert not result.complete and result.reason == disk_census.REASON_UNMEASURED, candidate.name
            assert cats["ci_runners"].bytes == 0 and cats["ci_runners"].unreadable_paths == 1, candidate.name
    finally:
        for directory in locked:
            directory.chmod(0o700)


def test_state_root_does_not_bypass_symlink_or_mount_guards(tmp_path: Path, monkeypatch) -> None:
    """Defect class: a symlink or mount point at a state-root path is credited from the textfile instead of rejected."""
    fs = tmp_path / "fs"
    outside = tmp_path / "outside"
    _write(outside / "secret.bin", 2 * MiB)
    _write(fs / "mounted" / "a.bin", 2 * MiB)
    (fs / "link_dir").symlink_to(outside)
    now = 1_700_000_100.0
    state_prom = _state_root_prom(
        tmp_path / "state.prom",
        {"linked": 2 * MiB, "mounted_root": 2 * MiB},
        scraped_at=now - 5.0,
    )
    settings = disk_census.parse_settings({
        "schema": disk_census.SETTINGS_SCHEMA,
        "server": "host-peer",
        "prom_out": str(tmp_path / "out.prom"),
        "state_root_prom": str(state_prom),
        "state_root_max_age_s": 300,
        "filesystems": [{
            "name": "root",
            "path": str(fs),
            "categories": [
                {
                    "name": "linked_cat",
                    "paths": [str(fs / "link_dir")],
                    "state_roots": {str(fs / "link_dir"): "linked"},
                },
                {
                    "name": "mounted_cat",
                    "paths": [str(fs / "mounted")],
                    "state_roots": {str(fs / "mounted"): "mounted_root"},
                },
            ],
        }],
    })
    real_mounts = disk_census.mount_points()
    assert real_mounts is not None
    monkeypatch.setattr(disk_census, "mount_points", lambda: real_mounts | {str(fs / "mounted")})
    [result] = disk_census.run_census(settings, now=now, statvfs=_statvfs(4 * MiB))
    cats = _by_name(result)
    assert cats["linked_cat"].bytes == 0 and cats["linked_cat"].unreadable_paths == 1
    assert cats["linked_cat"].state_root_paths == 0
    assert cats["mounted_cat"].bytes == 0 and cats["mounted_cat"].unreadable_paths == 1
    assert cats["mounted_cat"].state_root_paths == 0


def test_settings_refuse_invalid_state_root_mappings_and_allow_inner_state_root(tmp_path: Path) -> None:
    """Defect class: invalid, duplicate or nested state-root settings allow double-counting or unsafe reads."""
    state_prom = tmp_path / "state.prom"
    out_prom = tmp_path / "out.prom"
    base = {
        "schema": disk_census.SETTINGS_SCHEMA,
        "server": "host-peer",
        "prom_out": str(out_prom),
        "state_root_prom": str(state_prom),
        "state_root_max_age_s": 300,
    }

    def fs_with(*categories: dict, extra: dict | None = None) -> dict:
        doc = {**base, "filesystems": [{"name": "root", "path": str(tmp_path), "categories": list(categories)}]}
        if extra:
            doc.update(extra)
        return doc

    bad = [
        # state_roots without top-level state_root_prom
        {
            "schema": disk_census.SETTINGS_SCHEMA,
            "server": "host-peer",
            "prom_out": str(out_prom),
            "filesystems": [{
                "name": "root",
                "path": str(tmp_path),
                "categories": [{"name": "a", "paths": [str(tmp_path / "a")], "state_roots": {str(tmp_path / "a"): "ra"}}],
            }],
        },
        # state_root_max_age_s without state_root_prom
        {
            "schema": disk_census.SETTINGS_SCHEMA,
            "server": "host-peer",
            "prom_out": str(out_prom),
            "state_root_max_age_s": 60,
            "filesystems": [{"name": "root", "path": str(tmp_path), "categories": []}],
        },
        # state_root_prom without state_root_max_age_s
        {
            "schema": disk_census.SETTINGS_SCHEMA,
            "server": "host-peer",
            "prom_out": str(out_prom),
            "state_root_prom": str(state_prom),
            "filesystems": [{"name": "root", "path": str(tmp_path), "categories": []}],
        },
        # state_root_prom equals prom_out or is not .prom
        fs_with(extra={"state_root_prom": str(out_prom)}),
        fs_with(extra={"state_root_prom": str(tmp_path / "state.txt")}),
        fs_with(extra={"state_root_max_age_s": 0}),
        # state_root path not in category paths
        fs_with({"name": "a", "paths": [str(tmp_path / "a")], "state_roots": {str(tmp_path / "b"): "rb"}}),
        # duplicate state_root name across two categories
        fs_with(
            {"name": "a", "paths": [str(tmp_path / "a")], "state_roots": {str(tmp_path / "a"): "shared"}},
            {"name": "b", "paths": [str(tmp_path / "b")], "state_roots": {str(tmp_path / "b"): "shared"}},
        ),
        # another category nested inside a state_root path (would double-count)
        fs_with(
            {"name": "outer", "paths": [str(tmp_path / "a")], "state_roots": {str(tmp_path / "a"): "ra"}},
            {"name": "inner", "paths": [str(tmp_path / "a" / "sub")]},
        ),
        # invalid state_root name
        fs_with({"name": "a", "paths": [str(tmp_path / "a")], "state_roots": {str(tmp_path / "a"): "bad/name"}}),
    ]
    for document in bad:
        with pytest.raises(disk_census.SettingsError):
            disk_census.parse_settings(document)

    # Reverse nesting is safe: an inner state_root inside an outer walked category is pruned from the outer walk.
    fs = tmp_path / "nested_fs"
    _write(fs / "outer" / "keep.bin", MiB)
    _write(fs / "outer" / "inner" / "secret.bin", 3 * MiB)
    oracle_total = _allocated(fs)
    oracle_inner = _allocated(fs / "outer" / "inner")
    (fs / "outer" / "inner").chmod(0o000)
    now = 1_700_000_100.0
    try:
        _state_root_prom(state_prom, {"inner_root": oracle_inner}, scraped_at=now - 5.0)
        settings = disk_census.parse_settings({
            **base,
            "filesystems": [{
                "name": "root",
                "path": str(fs),
                "categories": [
                    {"name": "outer_cat", "paths": [str(fs / "outer")]},
                    {
                        "name": "inner_cat",
                        "paths": [str(fs / "outer" / "inner")],
                        "state_roots": {str(fs / "outer" / "inner"): "inner_root"},
                    },
                ],
            }],
        })
        [result] = disk_census.run_census(settings, now=now, statvfs=_statvfs(oracle_total))
        cats = _by_name(result)
        assert result.complete and result.reason == disk_census.REASON_NONE
        assert abs(result.measured_bytes() - oracle_total) < 1
        assert cats["inner_cat"].bytes == oracle_inner
        assert cats["outer_cat"].unreadable_dirs == 0
    finally:
        (fs / "outer" / "inner").chmod(0o700)


def test_worker_scratch_does_not_charge_transcripts(tmp_path, monkeypatch):
    from lu_machinery.hygiene import tmp_sweep
    brain = tmp_path / "brain"
    work = brain / "session" / "scratch"
    _write(work / "copy", 8192)
    _write(work.parent / "transcript", 4096)
    monkeypatch.setattr(tmp_sweep, "agy_brains", lambda: [brain])
    settings = disk_census.parse_settings({"schema": disk_census.SETTINGS_SCHEMA, "server": "host-teacher",
        "prom_out": str(tmp_path / "out.prom"), "filesystems": [{"name": "root", "path": str(tmp_path),
        "categories": [{"name": "worker_scratch", "paths": [], "retention_days": 1}]}]})
    [result] = disk_census.run_census(settings, statvfs=_statvfs(_allocated(tmp_path)))
    row = disk_census._category_summary(_by_name(result)["worker_scratch"], None, 0)
    assert row["bytes"] == _allocated(work) and row["program"] == "lu_machinery.hygiene.tmp_sweep"
