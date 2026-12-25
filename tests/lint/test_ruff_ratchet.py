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


def _make_recording_ruff(path: Path, log_path: Path, *, version: str = "0.15.21") -> Path:
    script = (
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "if sys.argv[1:] == ['--version']:\n"
        f"    print('ruff {version}')\n"
        "    raise SystemExit(0)\n"
        f"log = pathlib.Path({str(log_path)!r})\n"
        "existing = json.loads(log.read_text(encoding='utf-8')) if log.exists() else []\n"
        "existing.append(sys.argv[1:])\n"
        "log.write_text(json.dumps(existing), encoding='utf-8')\n"
        "sys.stdout.write('[]')\n"
        "raise SystemExit(0)\n"
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


@_NEEDS_RUFF
def test_project_config_freezes_refuses_new_and_lowers_baseline(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: --project-config fails to enforce a project's own Ruff rules across freeze, new-finding refusal, and pruning."""
    assert _REAL_RUFF is not None
    root = tmp_path / "external_project"
    (root / "src").mkdir(parents=True)
    (root / "tests").mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n\n'
        "[tool.ruff.lint]\n"
        'select = ["F401"]\n\n'
        "[tool.ruff.lint.per-file-ignores]\n"
        '"tests/*.py" = ["F401"]\n',
        encoding="utf-8",
    )
    # Two F401 sites (project rule) plus unshielded LU001 and BLE001 sites (machinery-only rules that must not trigger).
    src_file = root / "src" / "app.py"
    src_file.write_text(
        "import os\n"
        "import sys\n"
        "\n"
        "def run(data: dict[str, object]) -> bool:\n"
        "    ok = data.get('state') in {'ok'}\n"
        "    try:\n"
        "        return ok\n"
        "    except Exception:\n"
        "        return False\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_app.py").write_text(
        "import json\n\ndef test_ok() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    baseline = root / "lint" / "ruff_baseline.json"
    base_args = [
        "--root",
        str(root),
        "--baseline",
        str(baseline),
        "--ruff-bin",
        str(_REAL_RUFF),
        "--project-config",
    ]

    # Initial freeze under the project's own rules.
    assert ratchet.main([*base_args, "--write-baseline", "--allow-initial-write"]) == 0
    capsys.readouterr()
    frozen = load_entries(baseline)
    assert len(frozen) == 2
    assert {entry.code for entry in frozen} == {"F401"}
    assert {entry.path for entry in frozen} == {"src/app.py"}
    payload = json.loads(baseline.read_text(encoding="utf-8"))
    assert payload["local_rules"] == []

    # Matching check passes.
    assert ratchet.main(base_args) == 0
    capsys.readouterr()

    # Commit on git main so shrink-only guard is also exercised for project-config baselines.
    git = ["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid"]
    for cmd in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "initial"]):
        subprocess.run([*git, *cmd], check=True, capture_output=True, timeout=30)
    subprocess.run([*git, "update-ref", "refs/remotes/origin/main", "HEAD"], check=True, timeout=30)

    # A new finding under the project's rules is refused by both check and --write-baseline.
    src_file.write_text("import math\n" + src_file.read_text(encoding="utf-8"), encoding="utf-8")
    assert ratchet.main(base_args) == 1
    assert "new F401" in capsys.readouterr().err
    before_bytes = baseline.read_bytes()
    assert ratchet.main([*base_args, "--write-baseline"]) == 1
    assert "new F401" in capsys.readouterr().err
    assert baseline.read_bytes() == before_bytes

    # Removing one frozen finding fails as stale until --write-baseline lowers the baseline.
    src_file.write_text(
        "import os\n"
        "\n"
        "def run(data: dict[str, object]) -> bool:\n"
        "    ok = data.get('state') in {'ok'}\n"
        "    try:\n"
        "        return ok\n"
        "    except Exception:\n"
        "        return False\n",
        encoding="utf-8",
    )
    assert ratchet.main(base_args) == 1
    assert "stale baseline F401" in capsys.readouterr().err
    assert ratchet.main([*base_args, "--write-baseline"]) == 0
    capsys.readouterr()
    assert len(load_entries(baseline)) == 1
    assert ratchet.main(base_args) == 0


@_NEEDS_RUFF
def test_project_config_discovery_precedence_explicit_path_and_targets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: --project-config breaks Ruff config precedence (.ruff.toml > ruff.toml > pyproject.toml), explicit PATH, cwd default, or scoped pruning."""
    assert _REAL_RUFF is not None
    root = tmp_path / "precedence_repo"
    (root / "src").mkdir(parents=True)
    (root / "extra").mkdir(parents=True)
    (root / "src" / "a.py").write_text("import os\nassert True\n", encoding="utf-8")
    (root / "extra" / "b.py").write_text("import sys\n", encoding="utf-8")
    (root / "pyproject.toml").write_text('[tool.ruff.lint]\nselect = ["S101"]\n', encoding="utf-8")
    (root / "ruff.toml").write_text('[lint]\nselect = ["F401"]\n', encoding="utf-8")
    (root / ".ruff.toml").write_text('[lint]\nselect = ["S101", "F401"]\n', encoding="utf-8")
    custom = root / "custom-ruff.toml"
    custom.write_text('[lint]\nselect = ["S101"]\n', encoding="utf-8")

    # .ruff.toml wins over ruff.toml and pyproject.toml.
    found_dot, fatal = ratchet.collect(root, _REAL_RUFF, project_config=True)
    assert fatal == []
    assert {item.code for item in found_dot} == {"F401", "S101"}

    # Explicit PATH overrides .ruff.toml.
    found_custom, fatal = ratchet.collect(root, _REAL_RUFF, project_config=Path("custom-ruff.toml"))
    assert fatal == []
    assert {item.code for item in found_custom} == {"S101"}

    # Removing .ruff.toml falls through to ruff.toml (not pyproject.toml).
    (root / ".ruff.toml").unlink()
    found_ruff_toml, fatal = ratchet.collect(root, _REAL_RUFF, project_config=True)
    assert fatal == []
    assert {item.code for item in found_ruff_toml} == {"F401"}

    # Omitting --root with --project-config defaults to cwd even without lu_machinery/ or tests/.
    baseline = root / "ruff_baseline.json"
    monkeypatch.chdir(root)
    assert (
        ratchet.main([
            "--project-config",
            "--baseline",
            "ruff_baseline.json",
            "--ruff-bin",
            str(_REAL_RUFF),
            "--write-baseline",
            "--allow-initial-write",
        ])
        == 0
    )
    capsys.readouterr()
    assert len(load_entries(baseline)) == 2
    assert ratchet.main(["--project-config", "--baseline", "ruff_baseline.json", "--ruff-bin", str(_REAL_RUFF)]) == 0

    # --write-baseline with --targets refuses to drop out-of-scope baseline entries.
    assert (
        ratchet.main([
            "--project-config",
            "--baseline",
            "ruff_baseline.json",
            "--ruff-bin",
            str(_REAL_RUFF),
            "--targets",
            "src",
            "--write-baseline",
        ])
        == 1
    )
    assert "out-of-scope entries" in capsys.readouterr().err
    assert len(load_entries(baseline)) == 2


@_NEEDS_RUFF
def test_without_project_config_preserves_machinery_behavior(tmp_path: Path) -> None:
    """Defect class: omitting --project-config lets pyproject.toml alter built-in rules or changes this repository's result."""
    assert _REAL_RUFF is not None
    # 1. Fixture with a conflicting pyproject.toml must still use machinery's isolated rules + LU001.
    source = (
        "import os\n"
        "\n"
        "def f(data: dict[str, object]) -> bool:\n"
        "    ok = data.get('k') in {'v'}\n"
        "    try:\n"
        "        return ok\n"
        "    except Exception:\n"
        "        return False\n"
    )
    root, _baseline = _fixture_tree(tmp_path, prod_source=source)
    (root / "pyproject.toml").write_text('[tool.ruff.lint]\nselect = ["F401"]\n', encoding="utf-8")

    default_findings, default_fatal = ratchet.collect(root, _REAL_RUFF)
    assert default_fatal == []
    assert {item.code for item in default_findings} == {"BLE001", "LU001"}

    project_findings, project_fatal = ratchet.collect(root, _REAL_RUFF, project_config=True)
    assert project_fatal == []
    assert {item.code for item in project_findings} == {"F401"}

    # 2. This repository's own committed baseline still passes identically without --project-config.
    # Copy the baseline outside repo_root so unrelated origin/main shrink updates do not flake the unit test.
    repo_root = Path(__file__).resolve().parents[2]
    baseline_copy = tmp_path / "repo_ruff_baseline.json"
    shutil.copy2(repo_root / ratchet.BASELINE_PATH, baseline_copy)
    assert (
        evaluate(
            repo_root,
            baseline_copy,
            ruff_bin=_REAL_RUFF,
            targets=["lu_machinery/lint"],
        )
        == []
    )


def test_without_project_config_cli_flags_and_targets_guard_unchanged(tmp_path: Path) -> None:
    """Defect class: omitting --project-config drops --isolated/--select/--ignore flags or weakens --write-baseline --targets refusal."""
    root, baseline = _fixture_tree(tmp_path, prod_source="def f() -> None:\n    pass\n")
    (root / "pyproject.toml").write_text('[tool.ruff.lint]\nselect = ["F401"]\n', encoding="utf-8")
    write_baseline(baseline, [], ruff_version="0.15.21")

    default_log = tmp_path / "default_argv.json"
    fake_default = _make_recording_ruff(tmp_path / "ruff_default", default_log)
    assert ratchet.main(["--root", str(root), "--baseline", str(baseline), "--ruff-bin", str(fake_default)]) == 0
    default_calls = json.loads(default_log.read_text(encoding="utf-8"))
    assert len(default_calls) == 1
    assert "--isolated" in default_calls[0]
    assert "--select" in default_calls[0]
    assert "--ignore" in default_calls[0]
    assert "--config" not in default_calls[0]

    project_log = tmp_path / "project_argv.json"
    fake_project = _make_recording_ruff(tmp_path / "ruff_project", project_log)
    assert (
        ratchet.main([
            "--root",
            str(root),
            "--baseline",
            str(baseline),
            "--ruff-bin",
            str(fake_project),
            "--project-config",
        ])
        == 0
    )
    project_calls = json.loads(project_log.read_text(encoding="utf-8"))
    assert len(project_calls) == 1
    assert "--config" in project_calls[0]
    assert "--no-fix" in project_calls[0]
    assert "--no-fix-only" in project_calls[0]
    assert str((root / "pyproject.toml").resolve()) in project_calls[0]
    assert project_calls[0][-1] == "."
    assert "--isolated" not in project_calls[0]
    assert "--select" not in project_calls[0]
    assert "--ignore" not in project_calls[0]
    assert "--target-version" not in project_calls[0]

    # Without --project-config, --write-baseline + --targets remains a CLI error.
    with pytest.raises(SystemExit) as exc_info:
        ratchet.main([
            "--root",
            str(root),
            "--baseline",
            str(baseline),
            "--ruff-bin",
            str(fake_default),
            "--targets",
            "lu_machinery",
            "--write-baseline",
        ])
    assert exc_info.value.code == 2


def test_project_config_missing_or_unreadable_fails_with_clear_error(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: missing, malformed, table-less, or unreadable project config passes silently instead of exiting 1."""
    fake_ruff = _make_fake_ruff(tmp_path / "ruff", diagnostics=[])

    # 1. No config file at all.
    empty_root = tmp_path / "empty_repo"
    empty_root.mkdir()
    baseline = empty_root / "baseline.json"
    write_baseline(baseline, [], ruff_version="0.15.21")
    rc = ratchet.main(["--root", str(empty_root), "--baseline", str(baseline), "--ruff-bin", str(fake_ruff), "--project-config"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "no project Ruff configuration found" in err

    # 2. pyproject.toml without [tool.ruff].
    no_table_root = tmp_path / "no_table_repo"
    no_table_root.mkdir()
    (no_table_root / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    no_table_base = no_table_root / "baseline.json"
    write_baseline(no_table_base, [], ruff_version="0.15.21")
    rc = ratchet.main(["--root", str(no_table_root), "--baseline", str(no_table_base), "--ruff-bin", str(fake_ruff), "--project-config"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "no project Ruff configuration found" in err

    # Explicit pyproject.toml without [tool.ruff] also fails with a clear message.
    rc = ratchet.main([
        "--root",
        str(no_table_root),
        "--baseline",
        str(no_table_base),
        "--ruff-bin",
        str(fake_ruff),
        "--project-config",
        "pyproject.toml",
    ])
    err = capsys.readouterr().err
    assert rc == 1
    assert "no [tool.ruff] table" in err

    # 3. Malformed TOML in .ruff.toml must NOT silently fall through to a valid pyproject.toml.
    bad_toml_root = tmp_path / "bad_toml_repo"
    bad_toml_root.mkdir()
    (bad_toml_root / "pyproject.toml").write_text('[tool.ruff.lint]\nselect = ["F401"]\n', encoding="utf-8")
    (bad_toml_root / ".ruff.toml").write_text("[lint\nselect = ['F401']\n", encoding="utf-8")
    bad_toml_base = bad_toml_root / "baseline.json"
    write_baseline(bad_toml_base, [], ruff_version="0.15.21")
    rc = ratchet.main(["--root", str(bad_toml_root), "--baseline", str(bad_toml_base), "--ruff-bin", str(fake_ruff), "--project-config"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "invalid TOML" in err

    # 4. Non-UTF-8 bytes in ruff.toml.
    bad_utf8_root = tmp_path / "bad_utf8_repo"
    bad_utf8_root.mkdir()
    (bad_utf8_root / "ruff.toml").write_bytes(b"\xff\xfe[lint]\n")
    bad_utf8_base = bad_utf8_root / "baseline.json"
    write_baseline(bad_utf8_base, [], ruff_version="0.15.21")
    rc = ratchet.main(["--root", str(bad_utf8_root), "--baseline", str(bad_utf8_base), "--ruff-bin", str(fake_ruff), "--project-config"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "UTF-8" in err

    # 5. Missing explicit path, empty path, directory path, and broken symlink.
    rc = ratchet.main(["--root", str(empty_root), "--baseline", str(baseline), "--ruff-bin", str(fake_ruff), "--project-config", "missing.toml"])
    assert rc == 1
    assert "does not exist" in capsys.readouterr().err

    rc = ratchet.main(["--root", str(empty_root), "--baseline", str(baseline), "--ruff-bin", str(fake_ruff), "--project-config", ""])
    assert rc == 1
    assert "must not be empty" in capsys.readouterr().err

    dir_cfg = empty_root / "cfg_dir"
    dir_cfg.mkdir()
    rc = ratchet.main(["--root", str(empty_root), "--baseline", str(baseline), "--ruff-bin", str(fake_ruff), "--project-config", "cfg_dir"])
    assert rc == 1
    assert "not a regular file" in capsys.readouterr().err

    broken_root = tmp_path / "broken_symlink_repo"
    broken_root.mkdir()
    (broken_root / "ruff.toml").symlink_to(broken_root / "target_missing.toml")
    broken_base = broken_root / "baseline.json"
    write_baseline(broken_base, [], ruff_version="0.15.21")
    rc = ratchet.main(["--root", str(broken_root), "--baseline", str(broken_base), "--ruff-bin", str(fake_ruff), "--project-config"])
    assert rc == 1
    assert "broken symlink" in capsys.readouterr().err

    # 6. Unreadable file permissions (non-root).
    if os.geteuid() != 0:
        unreadable_root = tmp_path / "unreadable_repo"
        unreadable_root.mkdir()
        cfg = unreadable_root / "ruff.toml"
        cfg.write_text('[lint]\nselect = ["F401"]\n', encoding="utf-8")
        cfg.chmod(0o000)
        unreadable_base = unreadable_root / "baseline.json"
        write_baseline(unreadable_base, [], ruff_version="0.15.21")
        try:
            rc = ratchet.main([
                "--root",
                str(unreadable_root),
                "--baseline",
                str(unreadable_base),
                "--ruff-bin",
                str(fake_ruff),
                "--project-config",
            ])
            assert rc == 1
            assert "cannot read project Ruff config" in capsys.readouterr().err
        finally:
            cfg.chmod(0o600)


@_NEEDS_RUFF
def test_project_config_invalid_ruff_schema_fails_closed(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: syntactically valid TOML with an unknown Ruff option fails silently instead of exiting 1."""
    assert _REAL_RUFF is not None
    root = tmp_path / "bad_ruff_schema"
    root.mkdir()
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    (root / "ruff.toml").write_text("not-a-valid-ruff-setting = true\n", encoding="utf-8")
    baseline = root / "baseline.json"
    write_baseline(baseline, [], ruff_version="0.15.21")

    rc = ratchet.main(["--root", str(root), "--baseline", str(baseline), "--ruff-bin", str(_REAL_RUFF), "--project-config"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "ruff failed on ." in err


@_NEEDS_RUFF
@pytest.mark.parametrize("fix_setting", ["fix = true", "fix-only = true"])
def test_project_config_disables_config_fix_settings(
    tmp_path: Path,
    fix_setting: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: project config with fix=true or fix-only=true rewrites source files and lets a new finding pass."""
    assert _REAL_RUFF is not None
    root = tmp_path / "autofix_repo"
    root.mkdir()
    (root / "ruff.toml").write_text(f'{fix_setting}\n[lint]\nselect = ["F401"]\n', encoding="utf-8")
    src = root / "app.py"
    original = "import os\nx = 1\n"
    src.write_text(original, encoding="utf-8")
    baseline = root / "baseline.json"
    write_baseline(baseline, [], ruff_version="0.15.21")

    rc = ratchet.main(["--root", str(root), "--baseline", str(baseline), "--ruff-bin", str(_REAL_RUFF), "--project-config"])
    err = capsys.readouterr().err
    assert rc == 1
    assert "new F401" in err
    assert src.read_text(encoding="utf-8") == original


def test_notebook_diagnostic_fails_closed(tmp_path: Path) -> None:
    """Defect class: notebook (.ipynb) cell-relative row hashes an unrelated JSON line and allows silent violation swaps."""
    root = tmp_path / "nb_repo"
    root.mkdir()
    nb = root / "demo.ipynb"
    nb.write_text('{"cells": [{"cell_type": "code", "source": ["import os\\n"]}]}\n', encoding="utf-8")
    (root / "ruff.toml").write_text('[lint]\nselect = ["F401"]\n', encoding="utf-8")
    baseline = root / "baseline.json"
    write_baseline(baseline, [], ruff_version="0.15.21", local_rules=())
    fake_ruff = _make_fake_ruff(
        tmp_path / "ruff_nb",
        diagnostics=[{
            "cell": 1,
            "code": "F401",
            "filename": str(nb),
            "location": {"row": 1, "column": 8},
            "message": "`os` imported but unused",
        }],
    )

    violations = evaluate(root, baseline, ruff_bin=fake_ruff, project_config=True)
    assert len(violations) == 1
    assert "notebook (.ipynb) diagnostics are not supported" in violations[0]
