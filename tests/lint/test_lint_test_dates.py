"""Defect-class tests for lu_machinery.lint.lint_test_dates (AC-02, #3135)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from lu_machinery.lint.lint_test_dates import collect, evaluate, main, write_baseline


def _tree(tmp_path: Path, source: str, *, filename: str = "test_sample.py") -> tuple[Path, Path]:
    root = tmp_path / "tree"
    tests = root / "tests"
    tests.mkdir(parents=True, exist_ok=True)
    (tests / filename).write_text(source, encoding="utf-8")
    return root, root / "lu_machinery" / "lint" / "test_dates_baseline.json"


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        timeout=30,
    )


def test_exact_3134_planted_violation_fails_with_actionable_hint(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: hardcoded absolute date-time literal in relative-window test parameter (#3134)."""
    source = (
        "def test_process_report(client):\n"
        '    assert client.get("/api/telemetry/v1/process-report?until=2026-12-14T00:00:00Z").status_code == 200\n'  # allow-fixed-date: planted violation fixture
    )
    root, baseline = _tree(tmp_path, source)
    write_baseline(baseline, [])
    rc = main(["--root", str(root), "--baseline", str(baseline)])
    captured = capsys.readouterr()
    assert rc == 1
    assert "tests/test_sample.py: new query-param in test_process_report occurrence 0 " in captured.err
    assert "datetime.now(UTC) - timedelta" in captured.err
    assert "pin the clock" in captured.err


def test_all_three_forms_and_variable_aliasing_fail(tmp_path: Path) -> None:
    """Defect class: hardcoded absolute date-time literal in relative-window test parameter across query, kwarg, dict, and alias forms."""
    source = (
        "from datetime import UTC, date, datetime\n"
        "\n"
        "def test_forms(client, api):\n"
        '    client.get("/api/journal?since=2026-12-01")\n'  # allow-fixed-date: planted violation fixture
        '    client.get("/api/deploy?deployed_at=2026-12-14T00:00:00%2B02:00")\n'  # allow-fixed-date: planted violation fixture
        '    api(until="2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
        "    api(since=date(2026, 9, 28))\n"
        "    api(cutoff=datetime(2026, 12, 14, 0, 0, tzinfo=UTC))\n"
        '    client.get("/api/x", params={"window": "2026-12-14"})\n'  # allow-fixed-date: planted violation fixture
        '    client.get("/api/y", query={"age": "2026-12-14T00:00:00Z"})\n'  # allow-fixed-date: planted violation fixture
        '    api({"until": "2026-12-14"})\n'  # allow-fixed-date: planted violation fixture
        '    ts = "2026-12-14T00:00:00Z"\n'
        '    client.get(f"/x?until={ts}")\n'
        '    client.get("/x?until=" + ts)\n'
        '    client.get("/x", params={"until": ts})\n'
        "    api(until=ts)\n"
        '    client.get(f"/x?a={api(since=\'2026-12-01\')}" + "&b=1")\n'  # allow-fixed-date: planted violation fixture
    )
    root, baseline = _tree(tmp_path, source)
    write_baseline(baseline, [])
    violations = evaluate(root, baseline)
    kinds = [v.split(": new ", 1)[1].split(" in ", 1)[0] for v in violations]
    assert len(violations) == 13
    assert kinds.count("query-param") == 4
    assert kinds.count("kwarg") == 5
    assert kinds.count("dict-param") == 4


def test_false_positive_exclusions_pass(tmp_path: Path) -> None:
    """Defect class: hardcoded absolute date-time literal in relative-window test parameter false-positive exclusions."""
    source = (
        '"""GET /x?until=2026-12-14T00:00:00Z fails."""\n'  # allow-fixed-date: planted docstring fixture
        "from datetime import UTC, datetime, timedelta\n"
        "from unittest.mock import patch\n"
        "import pytest\n"
        "\n"
        "FIXED_NOW = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)\n"
        "\n"
        "@pytest.fixture\n"
        "def frozen_clock(monkeypatch):\n"
        '    monkeypatch.setattr(datetime, "now", lambda tz=None: FIXED_NOW)\n'
        "\n"
        "@pytest.fixture\n"
        "def outer_clock(frozen_clock):\n"
        "    return frozen_clock\n"
        "\n"
        "def test_relative_timestamp(client):\n"
        '    """Docstring with ?since=2026-12-01 in body."""\n'  # allow-fixed-date: planted docstring fixture
        '    until = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")\n'
        '    client.get(f"/api/telemetry/v1/process-report?until={until}")\n'
        "\n"
        "def test_monkeypatched_utcnow(client, monkeypatch, mod):\n"
        '    monkeypatch.setattr(mod, "_utcnow", lambda: FIXED_NOW)\n'
        '    client.get("/api/telemetry/v1/process-report?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
        "\n"
        "@freeze_time('2026-12-14T00:00:00Z')\n"
        "def test_freeze_time_decorator(client):\n"
        '    client.get("/api/telemetry/v1/process-report?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
        "\n"
        "def test_transitive_fixture_patched_clock(client, outer_clock):\n"
        '    client.get("/api/telemetry/v1/process-report?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
        "\n"
        "def test_context_patch_time(client):\n"
        '    with patch("pkg.mod.time.time", return_value=1700000000):\n'
        '        client.get("/api/telemetry/v1/process-report?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
        "\n"
        "def test_embedded_js_harness():\n"
        "    script = (\n"
        '        "const assert = require(\'node:assert/strict\');\\n"\n'
        '        "const url = \'/api?until=2026-12-14T00:00:00Z\';\\n"\n'  # allow-fixed-date: planted JS fixture
        "    )\n"
        "    assert script\n"
        "\n"
        "def test_invalid_calendar_422_inputs(client):\n"
        '    client.get("/api/journal?since=2026-02-30T12:00:00Z")\n'  # allow-fixed-date: planted 422 fixture
        '    client.get("/api/journal?since=2026-11-24T12:00:00+25:00")\n'  # allow-fixed-date: planted 422 fixture
        '    client.get("/api/journal?since=0001-01-01T00:00:00Z")\n'  # allow-fixed-date: planted 422 fixture
        '    client.get("/api/journal?since=9999-12-31T23:59:59Z")\n'  # allow-fixed-date: planted 422 fixture
        "\n"
        "def test_allowed_directive(client):\n"
        '    client.get("/api/journal?since=2026-12-01")  # allow-fixed-date: static mocked CLI payload\n'  # allow-fixed-date: planted directive fixture
    )
    root, baseline = _tree(tmp_path, source)
    write_baseline(baseline, [])
    assert evaluate(root, baseline) == []


def test_bare_allow_fixed_date_without_reason_still_fails(tmp_path: Path) -> None:
    """Defect class: hardcoded absolute date-time literal in relative-window test parameter bypassed by bare directive."""
    source = (
        "def test_bare(client):\n"
        '    client.get("/api/journal?since=2026-12-01")  # allow-fixed-date\n'  # allow-fixed-date: planted violation fixture
        '    client.get("/api/journal?until=2026-12-02")  # allow-fixed-date:   \n'  # allow-fixed-date: planted violation fixture
    )
    root, baseline = _tree(tmp_path, source)
    write_baseline(baseline, [])
    violations = evaluate(root, baseline)
    assert len(violations) == 2
    assert all("new query-param in test_bare " in v for v in violations)


def test_clock_patch_in_one_test_does_not_blind_unpatched_sibling(tmp_path: Path) -> None:
    """Defect class: hardcoded absolute date-time literal in relative-window test parameter masked by sibling clock patch."""
    source = (
        "def test_patched(client, monkeypatch, mod):\n"
        '    monkeypatch.setattr(mod, "_utcnow", lambda: 0)\n'
        '    client.get("/api/x?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
        "\n"
        "def test_unpatched(client):\n"
        '    client.get("/api/x?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
    )
    root, baseline = _tree(tmp_path, source)
    write_baseline(baseline, [])
    violations = evaluate(root, baseline)
    assert len(violations) == 1
    assert "in test_unpatched " in violations[0]


def test_ratchet_line_shift_duplicate_and_stale_row(tmp_path: Path) -> None:
    """Defect class: hardcoded absolute date-time literal in relative-window test parameter ratchet invariants."""
    base_source = (
        "def test_dates(client):\n"
        '    client.get("/api/x?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
    )
    root, baseline = _tree(tmp_path, base_source)
    current, fatal = collect(root)
    assert fatal == []
    assert len(current) == 1
    write_baseline(baseline, current)

    # Line shift above a baselined violation passes.
    shifted = "\n\n# extra comment\n\n" + base_source  # allow-fixed-date: derived from planted violation fixture
    (root / "tests" / "test_sample.py").write_text(shifted, encoding="utf-8")
    assert evaluate(root, baseline) == []

    # Second identical occurrence fails as occurrence 1.
    duplicated = (
        "def test_dates(client):\n"
        '    client.get("/api/x?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
        '    client.get("/api/x?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
    )
    (root / "tests" / "test_sample.py").write_text(duplicated, encoding="utf-8")
    dup_violations = evaluate(root, baseline)
    assert len(dup_violations) == 1
    assert "new query-param in test_dates occurrence 1 " in dup_violations[0]
    assert "stale" not in dup_violations[0]

    # Removing the violation leaves a stale baseline row and fails.
    (root / "tests" / "test_sample.py").write_text("def test_dates(client):\n    assert True\n", encoding="utf-8")
    stale_violations = evaluate(root, baseline)
    assert len(stale_violations) == 1
    assert stale_violations[0].startswith("tests/test_sample.py: stale baseline query-param in test_dates occurrence 0 ")


def test_ratchet_rejects_baseline_growth_against_origin_main_and_write_guard(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: hardcoded absolute date-time literal in relative-window test parameter baseline growth."""
    root = tmp_path / "repo"
    (root / "tests").mkdir(parents=True)
    baseline = root / "lu_machinery" / "lint" / "test_dates_baseline.json"
    (root / "tests" / "test_sample.py").write_text("def test_clean():\n    assert True\n", encoding="utf-8")
    write_baseline(baseline, [])

    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "Test")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "init")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")

    # Add a new planted violation.
    (root / "tests" / "test_sample.py").write_text(
        "def test_new(client):\n"
        '    client.get("/api/x?until=2026-12-14T00:00:00Z")\n',  # allow-fixed-date: planted violation fixture
        encoding="utf-8",
    )
    # --write-baseline refuses to grow an existing baseline.
    rc = main(["--root", str(root), "--baseline", str(baseline), "--write-baseline"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "Refusing to grow existing baseline" in captured.err

    # Even if forced onto disk, evaluate rejects growth against origin/main.
    current, fatal = collect(root)
    assert fatal == []
    write_baseline(baseline, current)
    violations = evaluate(root, baseline)
    assert any("baseline may only shrink; freeze/growth differs from origin/main" in v for v in violations)

    # Missing baseline requires --allow-initial-write.
    missing = root / "missing.json"
    rc_missing = main(["--root", str(root), "--baseline", str(missing), "--write-baseline"])
    assert rc_missing == 1
    assert not missing.exists()


def test_non_wall_clock_patches_and_clock_reads_do_not_exempt(tmp_path: Path) -> None:
    """Defect class: hardcoded absolute date-time literal in relative-window test parameter masked by sleep/monotonic patch or clock read (F1)."""
    source = (
        "from unittest.mock import patch\n"
        "\n"
        "def test_sleep_attr(client, monkeypatch, mod):\n"
        '    monkeypatch.setattr(mod.time, "sleep", lambda _: None)\n'
        '    client.get("/api/telemetry/v1/process-report?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
        "\n"
        "def test_sleep_str(client):\n"
        '    with patch("time.sleep"):\n'
        '        client.get("/api/telemetry/v1/process-report?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
        "\n"
        "def test_monotonic(client, monkeypatch, mod):\n"
        '    monkeypatch.setattr(mod.time, "monotonic", lambda: 0.0)\n'
        '    client.get("/api/telemetry/v1/process-report?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
        "\n"
        "def test_plain_now_read(client, mod):\n"
        "    _ = mod._now()\n"
        '    client.get("/api/telemetry/v1/process-report?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
    )
    root, baseline = _tree(tmp_path, source)
    write_baseline(baseline, [])
    violations = evaluate(root, baseline)
    assert len(violations) == 4
    scopes = [v.split(" in ", 1)[1].split(" occurrence ", 1)[0] for v in violations]
    assert set(scopes) == {"test_sleep_attr", "test_sleep_str", "test_monotonic", "test_plain_now_read"}


def test_autouse_class_and_module_clock_patches_and_initial_origin_main_skip(tmp_path: Path) -> None:
    """Defect class: hardcoded absolute date-time literal in relative-window test parameter autouse/class/module clock exemptions and initial ratchet landing (F2)."""
    autouse_src = (
        "import pytest\n"
        "@pytest.fixture(autouse=True)\n"
        "def _freeze(monkeypatch, mod):\n"
        '    monkeypatch.setattr(mod, "_utcnow", lambda: 0)\n'
        "def test_one(client):\n"
        '    client.get("/api/x?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
    )
    root_a, base_a = _tree(tmp_path / "autouse", autouse_src)
    write_baseline(base_a, [])
    assert evaluate(root_a, base_a) == []

    class_src = (
        "class TestSuite:\n"
        "    def setup_method(self):\n"
        '        from unittest.mock import patch\n'
        '        patch("pkg.mod._utcnow").start()\n'
        "    def test_one(self, client):\n"
        '        client.get("/api/x?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
    )
    root_c, base_c = _tree(tmp_path / "cls", class_src)
    write_baseline(base_c, [])
    assert evaluate(root_c, base_c) == []

    module_src = (
        "from unittest.mock import patch\n"
        'patch("pkg.mod._utcnow").start()\n'
        "def test_one(client):\n"
        '    client.get("/api/x?until=2026-12-14T00:00:00Z")\n'  # allow-fixed-date: planted violation fixture
    )
    root_m, base_m = _tree(tmp_path / "mod", module_src)
    write_baseline(base_m, [])
    assert evaluate(root_m, base_m) == []

    # When origin/main does not yet contain the baseline, matching the census passes without shrink failure.
    repo = tmp_path / "initial_repo"
    (repo / "tests").mkdir(parents=True)
    baseline = repo / "lu_machinery" / "lint" / "test_dates_baseline.json"
    (repo / "tests" / "test_sample.py").write_text("def test_clean():\n    assert True\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init without baseline")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    (repo / "tests" / "test_sample.py").write_text(
        "def test_existing(client):\n"
        '    client.get("/api/x?until=2026-12-14T00:00:00Z")\n',  # allow-fixed-date: planted violation fixture
        encoding="utf-8",
    )
    current, fatal = collect(repo)
    assert fatal == []
    write_baseline(baseline, current)
    assert evaluate(repo, baseline) == []
