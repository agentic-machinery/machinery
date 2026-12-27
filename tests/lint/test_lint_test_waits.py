"""Gate defects for lint L4: timer waits, reruns, and loose xfails."""

from __future__ import annotations

from pathlib import Path

import pytest

from lu_machinery.lint.lint_test_waits import WaitFinding, collect, evaluate, write_baseline


def _tree(tmp_path: Path, source: str) -> tuple[Path, Path]:
    root = tmp_path / "tree"
    tests = root / "tests"
    tests.mkdir(parents=True)
    (tests / "test_sample.py").write_text(source, encoding="utf-8")
    return root, root / "baseline.json"


def test_new_time_sleep_in_a_test_body_fails(tmp_path: Path) -> None:
    """Defect class: a new time.sleep in a test body waits on a timer."""

    source = (
        "import threading\n"
        "import time\n"
        "\n"
        "def test_body():\n"
        "    threading.Event().wait(timeout=1)\n"
        "    time.sleep(0)\n"
    )
    root, baseline = _tree(tmp_path, source)
    write_baseline(baseline, [])
    violations = evaluate(root, baseline)
    assert len(violations) == 1
    assert violations[0].startswith("tests/test_sample.py: new sleep in test_body occurrence 0 ")
    assert "tests.wait_helpers.wait_until" in violations[0]
    assert "stale" not in violations[0]


def test_timer_polling_loop_fails(tmp_path: Path) -> None:
    """Defect class: a while or for loop that sleeps polls on a timer."""

    source = (
        "import time\n"
        "\n"
        "def test_poll():\n"
        "    while True:\n"
        "        time.sleep(0.01)\n"
        "    for _ in range(3):\n"
        "        time.sleep(0.01)\n"
    )
    root, baseline = _tree(tmp_path, source)
    write_baseline(baseline, [])
    violations = evaluate(root, baseline)
    assert len(violations) == 2
    assert all(item.startswith("tests/test_sample.py: new timer-poll in test_poll ") for item in violations)
    assert all("tests.wait_helpers.wait_for_line" in item for item in violations)
    assert all(": new sleep " not in item for item in violations)


def test_existence_can_race_a_child_writing_json_before_the_file_is_complete(tmp_path: Path) -> None:
    source = """
import subprocess, sys

def test_child():
    program = '''import json, sys
from pathlib import Path
Path(sys.argv[2]).write_text(json.dumps({"result": 1}))
'''
    child = subprocess.Popen([sys.executable, "-c", program, str(other), str(output)])
    while not output.exists():
        check_child(child)
    consume(output.read_text())
"""
    root, baseline = _tree(tmp_path, source)
    write_baseline(baseline, [])
    violations = evaluate(root, baseline)
    assert len(violations) == 1
    assert "partial-json" in violations[0]
    assert "replace" in violations[0]

    sample = root / "tests/test_sample.py"
    sample.write_text(source.replace("output.exists()", "other.exists()"), encoding="utf-8")
    assert evaluate(root, baseline) == []
    atomic = source.replace("Path(sys.argv[2])", 'tmp = Path(sys.argv[2] + ".tmp")\ntmp')
    sample.write_text(atomic.replace("}))", "}))\ntmp.replace(sys.argv[2])"), encoding="utf-8")
    assert evaluate(root, baseline) == []


def test_baselined_occurrence_passes_and_second_identical_occurrence_fails(tmp_path: Path) -> None:
    """Defect class: a second identical sleep in a baselined function is a new occurrence."""

    source = (
        "import time\n"
        "\n"
        "def test_waits():\n"
        "    time.sleep(1)\n"
        "    time.sleep(1)\n"
    )
    root, baseline = _tree(tmp_path, source)
    current, fatal = collect(root)
    assert fatal == []
    sleeps = sorted((item for item in current if item.kind == "sleep"), key=lambda item: item.occurrence)
    assert [item.occurrence for item in sleeps] == [0, 1]
    assert sleeps[0].fingerprint == sleeps[1].fingerprint
    assert sleeps[0].scope == sleeps[1].scope == "test_waits"
    write_baseline(baseline, [sleeps[0]])
    violations = evaluate(root, baseline)
    assert len(violations) == 1
    assert "new sleep in test_waits occurrence 1 " in violations[0]
    assert "occurrence 0 " not in violations[0]
    assert "stale" not in violations[0]


def test_stale_baseline_row_fails(tmp_path: Path) -> None:
    """Defect class: a baseline row whose sleep was removed is stale and fails."""

    root, baseline = _tree(tmp_path, "import time\n\ndef test_clean():\n    time.sleep(1)\n")
    current, fatal = collect(root)
    assert fatal == []
    assert len(current) == 1
    write_baseline(baseline, current)
    (root / "tests" / "test_sample.py").write_text("def test_clean():\n    assert True\n", encoding="utf-8")
    violations = evaluate(root, baseline)
    assert len(violations) == 1
    assert violations[0].startswith("tests/test_sample.py: stale baseline sleep in test_clean occurrence 0 ")


def test_non_strict_xfail_fails_and_strict_xfail_passes(tmp_path: Path) -> None:
    """Defect class: xfail without strict=True conceals a failure."""

    source = (
        "import pytest\n"
        "\n"
        "@pytest.mark.xfail\n"
        "def test_loose():\n"
        "    assert False\n"
        "\n"
        "@pytest.mark.xfail(strict=True)\n"
        "def test_strict():\n"
        "    assert False\n"
    )
    root, baseline = _tree(tmp_path, source)
    write_baseline(baseline, [])
    violations = evaluate(root, baseline)
    assert len(violations) == 1
    assert "new xfail in test_loose " in violations[0]
    assert "strict=True" in violations[0]
    assert "test_strict" not in violations[0]


def test_hook_fixture_leaks_unlisted_environment_keys_after_in_process_call(tmp_path: Path) -> None:
    source = """
@pytest.fixture
def bound(monkeypatch, layout):
    for key, value in installed_hook_env(layout).items():
        monkeypatch.setenv(key, value)
    return layout

def test_local(bound):
    assert hook.main(["--agy-hook"]) == 0

def test_other():
    assert hook.main(["--agy-hook"]) == 0

def test_child(bound):
    subprocess.run([sys.executable, "-m", "hook", "--agy-hook"])
"""
    root, baseline = _tree(tmp_path, source)
    write_baseline(baseline, [])
    violations = evaluate(root, baseline)
    assert len(violations) == 1
    assert "hook-environment in test_local" in violations[0]

    sample = root / "tests/test_sample.py"
    for context in ("patch.dict(os.environ)", "patch.dict(other)"):
        protected = source.replace("return layout", f"with {context}:\n        yield layout")
        sample.write_text(protected, encoding="utf-8")
        assert len(evaluate(root, baseline)) == int(context == "patch.dict(other)")


def test_signal_between_readiness_and_blocking_shell_read_can_stall_trap(tmp_path: Path) -> None:
    source = '''
def test_signal():
    launch(f"""#!/bin/bash
trap 'forward {sig}' TERM
echo ready > "$NOTICE"
IFS= read -r token < "$PIPE"
""")
    child.send_signal(sig)
'''
    root, baseline = _tree(tmp_path, source)
    write_baseline(baseline, [])
    violations = evaluate(root, baseline)
    assert len(violations) == 1
    assert "signal-window in test_signal" in violations[0]

    sample = root / "tests/test_sample.py"
    sample.write_text(source.replace("read -r", "read -r -t 10"), encoding="utf-8")
    assert evaluate(root, baseline) == []


def test_fixture_violations_cannot_corrupt_a_readable_baseline(tmp_path: Path) -> None:
    root, baseline = _tree(tmp_path, "def test_fixture(): pass")
    write_baseline(baseline, [])
    for kind, remedy in (("hook-environment", r"patch\.dict"), ("signal-window", "-t")):
        entry = WaitFinding("tests/test_fixture.py", kind, "test_fixture", "a" * 64, 0)
        with pytest.raises(ValueError, match=remedy):
            write_baseline(baseline, [entry])
        assert evaluate(root, baseline) == []


def test_spent_timeout_budget_can_be_below_an_approximate_cap(tmp_path: Path) -> None:
    source = """
import pytest as pt

def test_remaining():
    request(timeout_s=30)
    assert seen["timeout"] == pt.approx(2.0, abs=0.05)
"""
    root, baseline = _tree(tmp_path, source)
    write_baseline(baseline, [])
    assert [entry.kind for entry in collect(root)[0]] == ["timeout-budget"]
    sample = root / "tests/test_sample.py"
    sample.write_text(source.replace('seen["timeout"] == pt.approx(2.0, abs=0.05)', '0 < seen["timeout"] <= 2.0'))
    assert evaluate(root, baseline) == []
    sample.write_text(source.replace('seen["timeout"]', 'seen["price"]'))
    assert evaluate(root, baseline) == []
    sample.write_text(source.replace("approx(2.0", "approx(True"))
    assert evaluate(root, baseline) == []
    sample.write_text(source.replace('request(timeout_s=30)', 'request(timeout_s=2)'))
    assert evaluate(root, baseline) == []
