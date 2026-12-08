"""Disk census (#2302): a census reports complete only when it adds up, and no host path leaves it.

Defect classes (approved by claude-cto for this file):
- categories that do not add up to the filesystem's used bytes are reported as complete;
- a host path leaks into the census output or the API reading.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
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


def _statvfs(used: int) -> object:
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
