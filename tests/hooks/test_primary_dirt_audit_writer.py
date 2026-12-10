"""Primary-dirt audit attribution: the writer task and the kind of checkout (#2402).

Each test is named for the defect class it catches.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path

from lu_machinery.guardrails import primary_dirt_audit as audit

_HOOK = Path(__file__).resolve().parents[2] / "agents_extensions/shared/hooks/audit-primary-checkout-dirt.py"


def _load_hook():
    spec = importlib.util.spec_from_file_location("audit_primary_checkout_dirt_under_test", _HOOK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _checkout(path: Path) -> Path:
    """A standalone checkout on ``main`` with one commit, outside any caller repository."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    path.mkdir()
    for args in (
        ("init", "-q", "-b", "main"),
        ("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "init"),
    ):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, env=env, timeout=60)
    return path.resolve()


def _attribute(state: Path, dirty: Path, env: dict[str, str]) -> dict:
    audit.take_snapshot(state, "session", "call", [dirty])
    (dirty / "new-dirt.txt").write_text("fixture\n")
    result = audit.finish_call(
        state, session_id="session", tool_use_id="call", command="python script.py", cwd=str(dirty),
        hook_event="PostToolUse", tool_name="Bash", candidates=[dirty], environ=env,
    )
    record, = result["records"]
    return record


def test_audit_record_omits_the_dispatch_task_that_wrote_the_dirt(tmp_path):
    """Defect class: a record of new primary dirt does not name the dispatch task that made it."""
    primary = _checkout(tmp_path / "primary")
    env = {
        "LU_PRIMARY_REPO_ROOT": str(primary), "LU_PRODUCT_ROOT": str(primary),
        "LEARN_UKRAINIAN_DISPATCH_TASK_ID": "fixture-task", "LEARN_UKRAINIAN_DISPATCH_AGENT": "codex",
    }
    record = _attribute(tmp_path / "state", primary, env)

    assert record["x_agent"] == "codex/fixture-task"
    assert "writer: dispatch task fixture-task (agent codex)" in _load_hook()._report([record], "session")
    stored, = (tmp_path / "state" / "records").rglob(f"{record['record_id']}.json")
    assert (audit.load_record(stored).get("task_id"), record.get("agent")) == ("fixture-task", "codex")


def test_non_configured_main_branch_checkout_is_reported_as_the_protected_primary(tmp_path):
    """Defect class: dirt in a main-branch checkout that is not a configured primary (a worker's
    scratch clone) is reported as dirt in the protected primary checkout."""
    primary = _checkout(tmp_path / "primary")
    scratch_clone = _checkout(tmp_path / "scratch-clone")
    env = {"LU_PRIMARY_REPO_ROOT": str(primary), "LU_PRODUCT_ROOT": str(primary)}
    hook = _load_hook()

    clone_record = _attribute(tmp_path / "state", scratch_clone, env)
    clone_report = hook._report([clone_record], "session")
    assert "protected primary checkout" not in clone_report, clone_report
    assert clone_report.startswith("MAIN-BRANCH CHECKOUT DIRTIED during this shell call"), clone_report
    assert clone_record.get("configured_primary") is False

    primary_record = _attribute(tmp_path / "state", primary, env)
    primary_report = hook._report([primary_record], "session")
    assert f"in the protected primary checkout {primary} " in primary_report, primary_report
    assert primary_record.get("configured_primary") is True
