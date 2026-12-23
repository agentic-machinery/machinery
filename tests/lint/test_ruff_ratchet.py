"""Gate defects for the shrink-only Ruff bug-oriented ratchet (#3135 AC-01)."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from lu_machinery.lint import ruff_ratchet as ratchet
from lu_machinery.lint.local_rules import unchecked_membership
from lu_machinery.lint.ruff_ratchet import (
    RuffFinding,
    evaluate,
    load_entries,
    prune_baseline,
    write_baseline,
)


def _find_real_ruff() -> Path | None:
    env_bin = os.environ.get("RUFF_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    exe_name = "ruff.exe" if os.name == "nt" else "ruff"
    sibling = Path(sys.executable).parent / exe_name
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return sibling
    which = shutil.which("ruff")
    return Path(which) if which is not None else None


_REAL_RUFF = _find_real_ruff()
_NEEDS_RUFF = pytest.mark.skipif(_REAL_RUFF is None, reason="pinned ruff binary not installed in this environment")


def _pin_root(root: Path, version: str = "0.15.21") -> None:
    workflows = root / ".github" / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / "pins.txt").write_text(f"RUFF_VERSION={version}\n", encoding="utf-8")


def _make_fake_ruff(
    path: Path,
    *,
    version: str = "0.15.21",
    diagnostics: list[dict[str, object]] | None = None,
    returncode: int | None = None,
    stderr: str = "",
) -> Path:
    payload = json.dumps(diagnostics if diagnostics is not None else [])
    exit_code = returncode if returncode is not None else (1 if diagnostics else 0)
    script = (
        f"#!{sys.executable}\n"
        "import sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        f"    print('ruff {version}')\n"
        "    raise SystemExit(0)\n"
        f"sys.stderr.write({stderr!r})\n"
        f"sys.stdout.write({payload!r})\n"
        f"raise SystemExit({exit_code})\n"
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def _fixture_tree(
    tmp_path: Path,
    *,
    prod_source: str | None = None,
    test_source: str | None = None,
    pin_version: str = "0.15.21",
) -> tuple[Path, Path]:
    root = tmp_path / "tree"
    root.mkdir()
    _pin_root(root, version=pin_version)
    if prod_source is not None:
        pkg = root / "lu_machinery"
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "sample.py").write_text(prod_source, encoding="utf-8")
    if test_source is not None:
        tests = root / "tests"
        tests.mkdir(parents=True, exist_ok=True)
        (tests / "test_sample.py").write_text(test_source, encoding="utf-8")
    baseline = root / "lu_machinery" / "lint" / "ruff_baseline.json"
    baseline.parent.mkdir(parents=True, exist_ok=True)
    return root, baseline


def _sha256_collapsed(line: str) -> str:
    return hashlib.sha256(" ".join(line.strip().split()).encode("utf-8")).hexdigest()


def _diag(filename: str, code: str, row: int, col: int = 1) -> dict[str, object]:
    return {
        "code": code,
        "filename": filename,
        "location": {"row": row, "column": col},
        "message": f"synthetic {code}",
    }


@_NEEDS_RUFF
@pytest.mark.parametrize(
    ("target", "source", "expected_code"),
    [
        (
            "prod",
            "import datetime\n\ndef f() -> datetime.datetime:\n    return datetime.datetime.now()\n",
            "DTZ005",
        ),
        (
            "prod",
            "def f() -> int:\n    try:\n        return 1\n    except Exception:\n        return 0\n",
            "BLE001",
        ),
        (
            "prod",
            "class C:\n    def __init__(self) -> None:\n        return 1\n",
            "PLE0101",
        ),
        (
            "prod",
            "def f(s: str) -> str:\n    return s.strip('abaa')\n",
            "PLE1310",
        ),
        (
            "prod",
            "import subprocess\n\ndef f() -> None:\n    subprocess.run(['true'])\n",
            "PLW1510",
        ),
        (
            "tests",
            "import pytest\n\ndef test_bare_raises() -> None:\n    with pytest.raises(ValueError):\n        raise ValueError('boom')\n",
            "PT011",
        ),
        (
            "tests",
            (
                "import pytest\n\n"
                "def test_multi_raises() -> None:\n"
                "    with pytest.raises(ValueError, match='boom'):\n"
                "        x = 1\n"
                "        raise ValueError(str(x))\n"
            ),
            "PT012",
        ),
        (
            "prod",
            "import asyncio\n\nasync def f() -> None:\n    while True:\n        await asyncio.sleep(0.1)\n",
            "ASYNC110",
        ),
        (
            "prod",
            "import time\n\nasync def f() -> None:\n    time.sleep(0.1)\n",
            "ASYNC251",
        ),
        (
            "prod",
            "def f() -> None:\n    try:\n        int('1')\n    except Exception:\n        pass\n",
            "S110",
        ),
        (
            "prod",
            "import subprocess\n\ndef f() -> None:\n    subprocess.run('echo hi', shell=True, check=True)\n",
            "S602",
        ),
        (
            "prod",
            "def f(x: int) -> None:\n    assert x > 0\n",
            "S101",
        ),
        (
            "tests",
            (
                "def test_closure_capture() -> None:\n"
                "    fns = []\n"
                "    for i in range(3):\n"
                "        fns.append(lambda: i)\n"
            ),
            "B023",
        ),
    ],
)
def test_planted_violation_per_rule_set_fails_exit_1(
    tmp_path: Path,
    target: str,
    source: str,
    expected_code: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: an enabled bug-oriented Ruff rule silently fails to trigger or exits 0."""
    assert _REAL_RUFF is not None
    if target == "prod":
        root, baseline = _fixture_tree(tmp_path, prod_source=source)
    else:
        root, baseline = _fixture_tree(tmp_path, prod_source="def _ok() -> None:\n    pass\n", test_source=source)
    write_baseline(baseline, [], ruff_version="0.15.21")

    rc = ratchet.main(["--root", str(root), "--baseline", str(baseline), "--ruff-bin", str(_REAL_RUFF)])
    err = capsys.readouterr().err

    assert rc == 1
    assert f": new {expected_code} " in err


@_NEEDS_RUFF
def test_dropped_rules_do_not_false_positive(tmp_path: Path) -> None:
    """Defect class: intentionally dropped style/high-FP rules (PLW0603, S603, S607, S105, PT018, S101-in-tests) fail."""
    assert _REAL_RUFF is not None
    prod_source = (
        "import subprocess\n"
        "\n"
        "TOKEN_ENV = 'MY_TOKEN_ENV'\n"
        "_STATE = 0\n"
        "\n"
        "def bump() -> None:\n"
        "    global _STATE\n"
        "    _STATE += 1\n"
        "\n"
        "def probe() -> None:\n"
        "    subprocess.run(['git', 'status'], check=True)\n"
    )
    test_source = (
        "import subprocess\n"
        "\n"
        "TOKEN_ENV = 'MY_TOKEN_ENV'\n"
        "\n"
        "def test_allowed_patterns() -> None:\n"
        "    a = 1\n"
        "    b = 2\n"
        "    assert a == 1 and b == 2\n"
        "    subprocess.run(['git', 'status'], check=True)\n"
    )
    root, baseline = _fixture_tree(tmp_path, prod_source=prod_source, test_source=test_source)
    write_baseline(baseline, [], ruff_version="0.15.21")

    violations = evaluate(root, baseline, ruff_bin=_REAL_RUFF)

    assert violations == []


@_NEEDS_RUFF
def test_line_shift_stability_and_duplicate_occurrence_rejection(tmp_path: Path) -> None:
    """Defect class: unrelated line shifts churn the baseline, or a duplicate violation in the same scope passes."""
    assert _REAL_RUFF is not None
    initial = (
        "def helper() -> int:\n"
        "    try:\n"
        "        return 1\n"
        "    except Exception:\n"
        "        return 0\n"
    )
    root, baseline = _fixture_tree(tmp_path, prod_source=initial)
    count, refusals = prune_baseline(root, baseline, ruff_bin=_REAL_RUFF, allow_initial_write=True)
    assert refusals == []
    assert count == 1

    # Inserting blank/comment lines above must keep the exact same identity.
    shifted = "# comment\n\n\n# another comment\n" + initial
    (root / "lu_machinery" / "sample.py").write_text(shifted, encoding="utf-8")
    assert evaluate(root, baseline, ruff_bin=_REAL_RUFF) == []

    # Adding a second identical blind except in the same scope increments occurrence to 1 and fails.
    duplicated = (
        "def helper() -> int:\n"
        "    try:\n"
        "        x = 1\n"
        "    except Exception:\n"
        "        x = 0\n"
        "    try:\n"
        "        return x\n"
        "    except Exception:\n"
        "        return 0\n"
    )
    (root / "lu_machinery" / "sample.py").write_text(duplicated, encoding="utf-8")
    violations = evaluate(root, baseline, ruff_bin=_REAL_RUFF)
    assert any(": new BLE001 in helper occurrence 1 " in item for item in violations)


def test_stale_baseline_row_fails_and_write_baseline_prunes_atomically(tmp_path: Path) -> None:
    """Defect class: a resolved violation stays green as a stale row, or pruning leaks temp files or loses file mode."""
    source = "def f() -> None:\n    pass\n"
    root, baseline = _fixture_tree(tmp_path, prod_source=source)
    fake_ruff = _make_fake_ruff(tmp_path / "ruff", diagnostics=[])
    stale = RuffFinding("lu_machinery/sample.py", "BLE001", "f", _sha256_collapsed("except Exception:"), 0)
    write_baseline(baseline, [stale], ruff_version="0.15.21")
    baseline.chmod(0o640)
    mode = stat.S_IMODE(baseline.stat().st_mode)

    violations = evaluate(root, baseline, ruff_bin=fake_ruff)
    assert len(violations) == 1
    assert "stale baseline BLE001" in violations[0]
    assert "--write-baseline" in violations[0]

    removed, refusals = prune_baseline(root, baseline, ruff_bin=fake_ruff)
    assert (removed, refusals) == (1, [])
    assert load_entries(baseline) == []
    assert stat.S_IMODE(baseline.stat().st_mode) == mode
    assert list(baseline.parent.glob(".ruff_baseline.json.*.tmp")) == []


def test_write_baseline_refuses_new_violation_and_missing_initial_flag(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: --write-baseline silently bakes a new violation into the baseline or creates one unasked."""
    source = "def f() -> None:\n    try:\n        pass\n    except Exception:\n        pass\n"
    root, baseline = _fixture_tree(tmp_path, prod_source=source)
    fake_ruff = _make_fake_ruff(
        tmp_path / "ruff",
        diagnostics=[_diag(str(root / "lu_machinery" / "sample.py"), "BLE001", 4, 5)],
    )

    rc_missing = ratchet.main(["--root", str(root), "--baseline", str(baseline), "--ruff-bin", str(fake_ruff), "--write-baseline"])
    assert rc_missing == 1
    assert "--allow-initial-write" in capsys.readouterr().err
    assert not baseline.exists()

    stale = RuffFinding("lu_machinery/gone.py", "DTZ005", "old", _sha256_collapsed("datetime.now()"), 0)
    write_baseline(baseline, [stale], ruff_version="0.15.21")
    before = baseline.read_bytes()

    rc_new = ratchet.main(["--root", str(root), "--baseline", str(baseline), "--ruff-bin", str(fake_ruff), "--write-baseline"])
    assert rc_new == 1
    assert "new BLE001" in capsys.readouterr().err
    assert baseline.read_bytes() == before


def test_baseline_growth_against_git_refs_fails(tmp_path: Path) -> None:
    """Defect class: shrink guard allows a baseline to grow past origin/main or HEAD^."""
    root, baseline = _fixture_tree(tmp_path, prod_source="def f() -> None:\n    pass\n")
    entry_a = RuffFinding("lu_machinery/sample.py", "DTZ005", "f", _sha256_collapsed("datetime.now()"), 0)
    entry_b = RuffFinding("lu_machinery/sample.py", "BLE001", "f", _sha256_collapsed("except Exception:"), 0)
    write_baseline(baseline, [entry_a, entry_b], ruff_version="0.15.21")

    git = ["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "initial"]):
        subprocess.run([*git, *args], check=True, capture_output=True, timeout=30)
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True, timeout=30)

    # Shrink in a second commit on HEAD.
    write_baseline(baseline, [entry_a], ruff_version="0.15.21")
    for args in (["add", "-A"], ["commit", "-q", "-m", "shrink"]):
        subprocess.run([*git, *args], check=True, capture_output=True, timeout=30)
    assert ratchet.shrink_violations(root, baseline, load_entries(baseline)) == []

    # Grow back to include entry_b (matches origin/main and HEAD^, exceeds HEAD).
    write_baseline(baseline, [entry_a, entry_b], ruff_version="0.15.21")
    grown_vs_head = ratchet.shrink_violations(root, baseline, load_entries(baseline))
    assert any("may only shrink" in item and "HEAD" in item for item in grown_vs_head)

    # Grow beyond all refs with a third entry (fails against origin/main, HEAD^, and HEAD).
    entry_c = RuffFinding("lu_machinery/sample.py", "S101", "f", _sha256_collapsed("assert True"), 0)
    write_baseline(baseline, [entry_a, entry_b, entry_c], ruff_version="0.15.21")
    grown_vs_all = ratchet.shrink_violations(root, baseline, load_entries(baseline))
    assert any("origin/main" in item for item in grown_vs_all)
    assert any("HEAD^" in item for item in grown_vs_all)


def test_ruff_version_pin_mismatch_fails_closed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Defect class: unpinned host Ruff reports false baseline drift instead of failing closed."""
    root, baseline = _fixture_tree(tmp_path, prod_source="def f() -> None:\n    pass\n", pin_version="0.15.21")
    write_baseline(baseline, [], ruff_version="0.15.21")
    wrong_ruff = _make_fake_ruff(tmp_path / "ruff", version="0.17.4", diagnostics=[])

    rc = ratchet.main(["--root", str(root), "--baseline", str(baseline), "--ruff-bin", str(wrong_ruff)])
    err = capsys.readouterr().err

    assert rc == 1
    assert "0.17.4" in err
    assert "0.15.21" in err
    assert "uv sync --locked --no-build --only-group lint" in err


def test_ruff_error_exit_code_and_uncoded_diagnostic_fail_closed(tmp_path: Path) -> None:
    """Defect class: Ruff runner errors (exit 2) or syntax errors (null code) are treated as clean."""
    root, baseline = _fixture_tree(tmp_path, prod_source="def f() -> None:\n    pass\n")
    write_baseline(baseline, [], ruff_version="0.15.21")

    crashing = _make_fake_ruff(tmp_path / "ruff_crash", diagnostics=[], returncode=2, stderr="internal error\n")
    crash_violations = evaluate(root, baseline, ruff_bin=crashing)
    assert len(crash_violations) == 1
    assert "failed on lu_machinery (2)" in crash_violations[0]

    uncoded = _make_fake_ruff(
        tmp_path / "ruff_uncoded",
        diagnostics=[{"code": None, "filename": str(root / "lu_machinery" / "sample.py"), "location": {"row": 1, "column": 1}, "message": "SyntaxError"}],
        returncode=1,
    )
    uncoded_violations = evaluate(root, baseline, ruff_bin=uncoded)
    assert len(uncoded_violations) == 1
    assert "uncoded diagnostic" in uncoded_violations[0]


def test_physical_line_split_ignores_formfeed_and_unicode_separator(tmp_path: Path) -> None:
    """Defect class: str.splitlines() shifts row numbers on formfeed/U+2028 inside string literals."""
    source = "SEP = '\f\u2028'\ndef f() -> None:\n    assert True\n"
    root, baseline = _fixture_tree(tmp_path, prod_source=source)
    fake_ruff = _make_fake_ruff(
        tmp_path / "ruff",
        diagnostics=[_diag(str(root / "lu_machinery" / "sample.py"), "S101", 3, 5)],
    )
    count, refusals = prune_baseline(root, baseline, ruff_bin=fake_ruff, allow_initial_write=True)
    assert refusals == []
    assert count == 1
    entry = load_entries(baseline)[0]
    assert entry.line_fingerprint == _sha256_collapsed("assert True")
    assert entry.scope == "f"


def test_malformed_baseline_entries_fail_closed(tmp_path: Path) -> None:
    """Defect class: invalid baseline JSON (bool occurrence, traversal path, bad hash, duplicate) loads silently."""
    valid_fp = _sha256_collapsed("assert True")
    cases = [
        {"schema": "ruff-ratchet-baseline.v1", "entries": [{"path": "../escape.py", "code": "S101", "scope": "f", "line_fingerprint": valid_fp, "occurrence": 0}]},
        {"schema": "ruff-ratchet-baseline.v1", "entries": [{"path": "lu_machinery/a.py", "code": "S101", "scope": "f", "line_fingerprint": valid_fp, "occurrence": True}]},
        {"schema": "ruff-ratchet-baseline.v1", "entries": [{"path": "lu_machinery/a.py", "code": "S101", "scope": "f", "line_fingerprint": "not-hex", "occurrence": 0}]},
        {
            "schema": "ruff-ratchet-baseline.v1",
            "entries": [
                {"path": "lu_machinery/a.py", "code": "S101", "scope": "f", "line_fingerprint": valid_fp, "occurrence": 0},
                {"path": "lu_machinery/a.py", "code": "S101", "scope": "f", "line_fingerprint": valid_fp, "occurrence": 0},
            ],
        },
    ]
    for index, payload in enumerate(cases):
        path = tmp_path / f"bad-{index}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        with pytest.raises(ValueError, match=r"entry|duplicate"):
            load_entries(path)


def test_partial_targets_and_missing_binary_fail_safely(tmp_path: Path) -> None:
    """Defect class: --targets falsely flags other targets as stale, or missing ruff passes silently."""
    root, baseline = _fixture_tree(
        tmp_path,
        prod_source="def f() -> None:\n    pass\n",
        test_source="def test_ok() -> None:\n    pass\n",
    )
    test_entry = RuffFinding("tests/test_sample.py", "PT011", "test_ok", _sha256_collapsed("with pytest.raises(ValueError):"), 0)
    write_baseline(baseline, [test_entry], ruff_version="0.15.21")
    fake_ruff = _make_fake_ruff(tmp_path / "ruff", diagnostics=[])

    # Partial --targets lu_machinery must ignore tests/ baseline entries.
    assert evaluate(root, baseline, ruff_bin=fake_ruff, targets=["lu_machinery"]) == []

    # Missing explicit ruff binary must fail closed.
    missing = evaluate(root, baseline, ruff_bin=tmp_path / "no-such-ruff")
    assert len(missing) == 1
    assert "not executable" in missing[0]


def test_stderr_on_exit_zero_fails_closed(tmp_path: Path) -> None:
    """Defect class: Ruff skips unreadable/non-UTF-8 file with exit 0 and stderr warning (PR #3143 F1)."""
    root, baseline = _fixture_tree(tmp_path, prod_source="def f() -> None:\n    pass\n")
    entry = RuffFinding("lu_machinery/sample.py", "BLE001", "f", _sha256_collapsed("except Exception:"), 0)
    write_baseline(baseline, [entry], ruff_version="0.15.21")
    warning_ruff = _make_fake_ruff(
        tmp_path / "ruff_warn",
        diagnostics=[],
        returncode=0,
        stderr="warning: Failed to lint lu_machinery/sample.py: stream did not contain valid UTF-8\n",
    )

    violations = evaluate(root, baseline, ruff_bin=warning_ruff)
    assert len(violations) == 1
    assert "emitted stderr on lu_machinery" in violations[0]
    assert "valid UTF-8" in violations[0]

    removed, refusals = prune_baseline(root, baseline, ruff_bin=warning_ruff)
    assert removed == 0
    assert len(refusals) == 1
    assert "emitted stderr on lu_machinery" in refusals[0]
    assert load_entries(baseline) == [entry]


def test_missing_default_target_with_baseline_rows_fails_closed(tmp_path: Path) -> None:
    """Defect class: --write-baseline prunes live baseline rows when a default target dir is absent (PR #3143 F1)."""
    root, baseline = _fixture_tree(tmp_path, prod_source="def f() -> None:\n    pass\n")
    test_entry = RuffFinding("tests/test_sample.py", "PT011", "test_ok", _sha256_collapsed("with pytest.raises(ValueError):"), 0)
    write_baseline(baseline, [test_entry], ruff_version="0.15.21")
    clean_ruff = _make_fake_ruff(tmp_path / "ruff_clean", diagnostics=[])

    violations = evaluate(root, baseline, ruff_bin=clean_ruff)
    assert len(violations) == 1
    assert "missing default target directory with baseline entries: tests" in violations[0]

    removed, refusals = prune_baseline(root, baseline, ruff_bin=clean_ruff)
    assert removed == 0
    assert len(refusals) == 1
    assert "missing default target directory with baseline entries: tests" in refusals[0]
    assert load_entries(baseline) == [test_entry]


def test_relative_ruff_bin_resolves_to_absolute_for_other_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: relative --ruff-bin or RUFF_BIN fails when --root differs from cwd (PR #3143 F2)."""
    caller_dir = tmp_path / "caller"
    caller_dir.mkdir()
    relative_ruff = Path("v/bin/ruff")
    full_ruff = caller_dir / relative_ruff
    full_ruff.parent.mkdir(parents=True)
    _make_fake_ruff(full_ruff, diagnostics=[])

    other = tmp_path / "other"
    other.mkdir()
    root, baseline = _fixture_tree(other, prod_source="def f() -> None:\n    pass\n")
    write_baseline(baseline, [], ruff_version="0.15.21")

    monkeypatch.chdir(caller_dir)
    rc_flag = ratchet.main(["--root", str(root), "--baseline", str(baseline), "--ruff-bin", str(relative_ruff)])
    assert rc_flag == 0

    monkeypatch.setenv("RUFF_BIN", str(relative_ruff))
    rc_env = ratchet.main(["--root", str(root), "--baseline", str(baseline)])
    assert rc_env == 0



@pytest.mark.parametrize(
    ("body", "rows"),
    [
        ("return data.get('state') in {'a', 'b'}", [6]),
        ("return data.get('state') not in KNOWN", [6]),
        ("return data.get('state') in store.ACTIVE", [6]),
        ("state = data.get('state')\n    return state in KNOWN and isinstance(state, str)", [7]),
        ("return (state := data.get('state')) in KNOWN or state", [6]),
        ("try:\n        return data.get('state') in KNOWN\n    except ValueError:\n        return None", [7]),
        # Every spelling the text prefilter must let through.
        ("return data.get('state') in store.load().ACTIVE", [6]),
        ("return data.get('state') in ({'a', 'b'})", [6]),
        ("return (data.get('state') in  # known\n        KNOWN)", [6]),
        # A rebound name loses its earlier check.
        ("s = data.get('a')\n    assert type(s) is str\n    s = data.get('b')\n    return s in KNOWN", [9]),
        ("return isinstance(data.get('state'), str) and data.get('state') in KNOWN", []),
        ("state = data.get('state')\n    if not isinstance(state, str):\n        return None\n    return state in KNOWN", []),
        ("return isinstance(state := data.get('state'), str) and state in KNOWN", []),
        ("return type(state := data.get('state')) is str and state in KNOWN", []),
        # Logging the type checks nothing.
        ("print(type(state := data.get('state')))\n    return state in KNOWN", [7]),
        ("return data.get('state') in ('a', 'b') or data.get('state') in ORDERED", []),
        ("return os.environ.get('MODE') in KNOWN", []),
        ("state = data.get('state')\n    state = str(state)\n    return state in KNOWN", []),
        ("try:\n        return data.get('state') in KNOWN\n    except (KeyError, TypeError):\n        return None", []),
    ],
)
def test_unchecked_membership_sites(body: str, rows: list[int]) -> None:
    """Defect class: a JSON list in a field crashes a set membership test (#1232, #1482, #1824), or a checked one fails."""
    source = f"import os\nfrom app import store\nKNOWN = frozenset({{'a'}})\nORDERED = ('a',)\ndef f(data):\n    {body}\n"
    assert [row for row, _column in unchecked_membership(source, "sample.py")] == rows


def test_local_rule_freezes_existing_sites_once_and_then_only_shrinks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Defect class: a new local rule cannot land over old sites, or its baseline rows can be grown afterwards."""
    root, baseline = _fixture_tree(tmp_path, prod_source="def f(data):\n    return data.get('a') in {'x'}\n")
    args = ["--root", str(root), "--baseline", str(baseline), "--ruff-bin", str(_make_fake_ruff(tmp_path / "ruff"))]
    baseline.write_text(json.dumps({"schema": ratchet.SCHEMA, "entries": []}), encoding="utf-8")
    git = ["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
    for command in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "before the rule"]):
        subprocess.run([*git, *command], check=True, capture_output=True, timeout=30)
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True, timeout=30)

    def commit(message: str) -> None:
        for command in (["add", "-A"], ["commit", "-q", "-m", message]):
            subprocess.run([*git, *command], check=True, capture_output=True, timeout=30)

    def add_site(name: str) -> None:
        sample = root / "lu_machinery" / "sample.py"
        source = sample.read_text(encoding="utf-8")
        sample.write_text(f"{source}\n\ndef {name}(data):\n    return data.get('a') in {{'x'}}\n", encoding="utf-8")

    assert ratchet.main(args) == 1
    assert "new LU001 in f occurrence 0" in capsys.readouterr().err
    assert ratchet.main([*args, "--write-baseline"]) == 0
    commit("freeze")
    # Until the rule lands, a branch that merged a newer main freezes the sites main gained.
    add_site("from_main")
    assert ratchet.main([*args, "--write-baseline"]) == 0
    # The merge queue lands one squashed commit on top of the old main.
    subprocess.run([*git, "reset", "-q", "--soft", "refs/remotes/origin/main"], check=True, timeout=30)
    commit("landed")
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True, timeout=30)
    assert ratchet.main(args) == 0

    add_site("after_landing")
    capsys.readouterr()
    assert ratchet.main([*args, "--write-baseline"]) == 1
    assert "new LU001 in after_landing" in capsys.readouterr().err
    # The marker cannot be dropped to reopen the freeze for a later change, nor in the same change that adds rows.
    landed = baseline.read_text(encoding="utf-8")
    subprocess.run([*git, "checkout", "-q", "--", "lu_machinery/sample.py"], check=True, timeout=30)
    baseline.write_text(landed.replace('"LU001"\n  ]', "]"), encoding="utf-8")
    assert ratchet.main(args) == 1
    assert "local_rules must name LU001" in capsys.readouterr().err
    assert ratchet.main([*args, "--write-baseline"]) == 0
    assert ratchet.main(args) == 0
    add_site("after_landing")
    # Neither rows written by hand nor a removed marker reopen the freeze.
    current, _fatal = ratchet.collect(root, Path(args[-1]))
    write_baseline(baseline, current, ruff_version="0.15.21")
    baseline.write_text(baseline.read_text(encoding="utf-8").replace('"LU001"\n  ]', "]"), encoding="utf-8")
    assert ratchet.main(args) == 1
    assert "baseline may only shrink" in capsys.readouterr().err
