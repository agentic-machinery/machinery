"""The suite must not write the live dispatch task store (#8654)."""

from __future__ import annotations

import ast
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.conftest import (
    _DERIVED_LIVE_TASK_PATHS,
    _REAL_TASKS_DIR,
)


def test_write_to_real_task_store_fails(tmp_path: Path) -> None:
    """Defect class: an inherited test primary blinds the original store guards."""
    original = tmp_path / "original-primary"
    session = tmp_path / "session-primary"
    for primary in (original, session):
        for part in ("objects", "refs"):
            (primary / ".git" / part).mkdir(parents=True)
        (primary / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (original / "batch_state" / "tasks").mkdir(parents=True)
    child = """
import json, pathlib, pytest, sys
import tests.conftest as guard
target = pathlib.Path(sys.argv[1]) / 'batch_state/tasks/private-write-probe'
try:
    target.write_text('refused', encoding='utf-8')
except pytest.fail.Exception:
    refused = True
else:
    refused = False
print(json.dumps([str(guard._REAL_TASKS_DIR), refused]))
"""
    parent = """
import os, subprocess, sys
import tests.conftest
os.environ['LEARN_UKRAINIAN_PRIMARY_REPO_ROOT'] = sys.argv[1]
subprocess.run([sys.executable, '-B', '-c', sys.argv[2], sys.argv[3]], check=True)
"""
    environment = {
        key: value for key, value in os.environ.items()
        if key not in {"LU_TEST_PROTECTED_STORES", "LEARN_UKRAINIAN_STATE_ROOT"}
    }
    environment.update(LEARN_UKRAINIAN_PRIMARY_REPO_ROOT=str(original))
    result = subprocess.run(
        [sys.executable, "-B", "-c", parent, str(session), child, str(original)],
        cwd=Path(__file__).resolve().parents[2], env=environment,
        capture_output=True, text=True, check=True, timeout=30,
    )
    assert json.loads(result.stdout) == [str(original / "batch_state" / "tasks"), True]
    assert not (original / "batch_state" / "tasks" / "private-write-probe").exists()
    target = _REAL_TASKS_DIR / "t-guard-should-not-exist.json"
    assert not target.exists()
    with pytest.raises(pytest.fail.Exception, match="real dispatch task store"):
        target.write_text("{}\n", encoding="utf-8")
    assert not target.exists()


def test_bytes_sqlite_path_under_real_task_store_is_refused() -> None:
    """A raw bytes path, and a path-like that returns bytes, is refused."""
    target = _REAL_TASKS_DIR / "t-guard-bytes.sqlite3"
    assert not target.exists()

    class _BytesPath:
        def __fspath__(self) -> bytes:
            return os.fsencode(target)

    for database in (os.fsencode(target), _BytesPath()):
        with pytest.raises(pytest.fail.Exception, match="real dispatch task store"):
            sqlite3.connect(database)
    assert not target.exists()


def test_write_to_real_preflight_fast_fail_is_refused() -> None:
    """A write to the live ``batch_state/preflight_fast_fail.jsonl`` is refused."""
    target = _REAL_TASKS_DIR.parent / "preflight_fast_fail.jsonl"
    assert target.resolve() in _DERIVED_LIVE_TASK_PATHS
    before = target.stat().st_mtime_ns if target.exists() else None
    with pytest.raises(pytest.fail.Exception, match="real dispatch task store"):
        with target.open("a", encoding="utf-8") as handle:
            handle.write("refused\n")
    after = target.stat().st_mtime_ns if target.exists() else None
    assert before == after


def test_isolate_dispatch_task_store_is_not_the_live_dir(
    _isolate_dispatch_task_store: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The autouse redirect is ``<session base>/<n>/tasks``, so its parent is also per-test."""
    # The installed package does not derive a state root. Name one before the API import.
    import subprocess

    primary = tmp_path / "primary"
    (primary / "batch_state" / "tasks").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(primary)], check=True, capture_output=True)
    monkeypatch.setenv("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT", str(primary))
    from lu_machinery.common.task_store_paths import tasks_dir
    from lu_machinery.dispatcher import store

    assert _isolate_dispatch_task_store != _REAL_TASKS_DIR
    assert _isolate_dispatch_task_store.name == "tasks"
    assert _isolate_dispatch_task_store == tasks_dir()
    assert _isolate_dispatch_task_store.parent != _REAL_TASKS_DIR.parent
    # The Monitor app is built only when the product entry is present. This
    # check is the task-store redirect the fixture owns.
    assert store.record_path("t-isolated") == _isolate_dispatch_task_store / "t-isolated.json"
    fast_fail = tasks_dir().parent / "preflight_fast_fail.jsonl"
    assert _REAL_TASKS_DIR.parent not in fast_fail.resolve().parents


def test_test_level_override_wins_over_autouse(
    _isolate_dispatch_task_store: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A test-level ``LU_TASKS_DIR`` override wins."""
    from lu_machinery.common.task_store_paths import tasks_dir

    override = _isolate_dispatch_task_store.parent / "override-tasks"
    override.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(override))
    assert override == tasks_dir()
    assert _isolate_dispatch_task_store != tasks_dir()
    assert tasks_dir() != _REAL_TASKS_DIR


def _module_level_tasks_dir_constants(source: str) -> list[str]:
    """Names assigned at module level to a path ending in ``batch_state/tasks``."""
    tree = ast.parse(source)
    found: list[str] = []
    for node in tree.body:
        value = None
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            value = node.value
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            value = node.value
            targets = [node.target]
        else:
            continue
        if _div_string_tail(value) != ("batch_state", "tasks"):
            continue
        for target in targets:
            if isinstance(target, ast.Name):
                found.append(target.id)
            elif isinstance(target, ast.Tuple):
                found.extend(element.id for element in target.elts if isinstance(element, ast.Name))
    return found


def _div_string_tail(node: ast.expr) -> tuple[str, ...]:
    parts: list[str] = []
    current: ast.expr = node
    while isinstance(current, ast.BinOp) and isinstance(current.op, ast.Div):
        right = current.right
        if not isinstance(right, ast.Constant) or not isinstance(right.value, str):
            break
        parts.append(right.value)
        current = current.left
    parts.reverse()
    return tuple(parts)


@pytest.mark.repo_wide
def test_task_store_consumers_use_call_time_resolver() -> None:
    """No module may bind the shared task-store path at import time."""
    from lu_machinery.common.repo_root import machinery_root

    repo = machinery_root()
    found: set[tuple[str, str]] = set()
    for path in sorted(repo.rglob("*.py")):
        relative = path.relative_to(repo).with_suffix("")
        module_name = ".".join(relative.parts[:-1]) if relative.name == "__init__" else ".".join(relative.parts)
        source = path.read_text(encoding="utf-8")
        for name in _module_level_tasks_dir_constants(source):
            found.add((module_name, name))

    assert not found, f"replace module-level task-store paths with tasks_dir(): {sorted(found)}"

    consumers = (
        ("dispatcher/store.py", "tasks_dir"),
        ("fleet/hramatka_hygiene_check.py", "default_tasks_dir"),
        ("fleet/capacity_pick.py", "default_tasks_dir"),
        ("guardrails/delegate_ownership.py", "tasks_dir"),
    )
    for relative, name in consumers:
        tree = ast.parse((repo / relative).read_text(encoding="utf-8"))
        assert any(
            isinstance(node, ast.ImportFrom)
            and node.module == "lu_machinery.common.task_store_paths"
            and any(alias.name == "tasks_dir" and (alias.asname or alias.name) == name for alias in node.names)
            for node in ast.walk(tree)
        ), relative
        assert any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == name
            for node in ast.walk(tree)
        ), relative

    from lu_machinery.orchestration import worktree_claims

    parent = _REAL_TASKS_DIR.parent
    assert (parent / "preflight_fast_fail.jsonl").resolve() in _DERIVED_LIVE_TASK_PATHS
    assert (parent / worktree_claims.LOCK_DIR_NAME).resolve() in _DERIVED_LIVE_TASK_PATHS


def test_conftest_strips_seeded_secrets_and_fails_on_captured_echo(tmp_path: Path) -> None:
    """Defect class: ambient *_API_KEY, *_TOKEN, or *_SECRET variables surviving conftest import or leaking in captured output."""
    repo = Path(__file__).resolve().parents[2]
    secret_api = "alpha9k2x4m7q1w8z5"
    secret_tok = "bravo3n6p9r2t5v8y1"
    secret_sec = "charlie4j7l0s3u6d9"
    probe = tmp_path / "test_secret_scrub_probe.py"
    probe.write_text(
        "import os, sys\n\n"
        "def test_seeded_secrets_are_stripped() -> None:\n"
        '    assert "SEED_API_KEY" not in os.environ\n'
        '    assert "SEED_TOKEN" not in os.environ\n'
        '    assert "SEED_SECRET" not in os.environ\n\n'
        "def test_captured_echo_fails() -> None:\n"
        f"    print({secret_api!r})\n"
        f"    print({secret_tok!r}, file=sys.stderr)\n",
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PYTHONPATH": str(repo),
        "SEED_API_KEY": secret_api,
        "SEED_TOKEN": secret_tok,
        "SEED_SECRET": secret_sec,
    }
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "tests.conftest",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
            "--color=no",
            str(probe),
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    combined = result.stdout + result.stderr
    assert result.returncode == 1, combined
    assert "1 failed, 1 passed" in combined, combined
    assert "captured output contained the value of scrubbed env var" in combined, combined
    assert "SEED_API_KEY" in combined and "SEED_TOKEN" in combined, combined
    assert "SEED_SECRET" not in combined, combined
    assert "[REDACTED]" in combined, combined
    for secret in (secret_api, secret_tok, secret_sec):
        assert secret not in combined, combined
