"""Reachability checks for task-scoped instruction and fragile mode routing."""
import json
import re
import shlex
import subprocess
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import machinery_path

ROOT = Path(__file__).resolve().parents[2]
SKILLS = machinery_path('agents_extensions/shared/skills')


def _cto_recipe_commands() -> list[str]:
    recipes = (ROOT / "agents_extensions/shared/skills/cto/references/recipes.md").read_text(encoding="utf-8")
    return re.findall(r"```bash\n(.*?)\n```", recipes, re.DOTALL)


def test_documented_archive_failure_command_parses_with_real_cli() -> None:
    from lu_machinery.orchestration.thread_handoff import build_parser

    text = (SKILLS / "thread-rollover/references/archive.md").read_text()
    blocks = re.findall(r"```bash\n(.*?)```", text, re.DOTALL)
    failures = [block for block in blocks if "record-native-result" in block and "--failed" in block]
    assert len(failures) == 1
    command = failures[0].replace("\\\n", " ").strip()
    substitutions = {
        "<lineage-id>": "codex-test-lineage",
        "<rollover-id>": "rollover-test-archive",
        "<actual native failure>": "Native archive returned an error",
        "<tool-backed evidence of the attempted archive and its failure>": "set_thread_archived returned error for the exact predecessor",
    }
    for placeholder, value in substitutions.items():
        command = command.replace(placeholder, value)
    words = shlex.split(command)
    assert words[:3] == [".venv/bin/python", "-m", "lu_machinery.orchestration.thread_handoff"]
    arguments = build_parser().parse_args(words[3:])
    assert arguments.action == "archive"
    assert arguments.succeeded is False
    assert arguments.error == substitutions["<actual native failure>"]
    assert arguments.evidence == substitutions["<tool-backed evidence of the attempted archive and its failure>"]


@pytest.mark.parametrize(
    ("prefix", "filename"),
    [
        ("/absolute/bound/python -I -m lu_machinery.dispatch status", "task-status.json"),
        ("curl -fsS", "journal-page.json"),
        ("/absolute/bound/python -IB -m lu_machinery.orchestration.cto_start_probe", "provider-readiness.json"),
        ("gh pr view", "pr-head.json"),
    ],
)
def test_cto_diagnostics_keep_capture_paths_literal_and_projection_separate(prefix: str, filename: str) -> None:
    """Catch dynamic scratch redirects or projections that hide the diagnostic's exit status."""
    commands = _cto_recipe_commands()
    capture, = [command for command in commands if command.startswith(prefix)]
    projection, = [command for command in commands if command.startswith("jq ") and filename in command]
    target = f"<absolute private scratch path>/{filename}"

    lexer = shlex.shlex(capture.replace("\\\n", " "), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    words = list(lexer)
    assert words[-2:] == [">", target]
    assert not set(words[:-2]) & {"&&", "||", "|", ";", "&", ">", ">>", "<"}
    assert shlex.split(projection)[-1] == target


DISPATCH_STATUS = {"task_id": "test-task", "run_nonce": "test-nonce", "status": "done"}
PROVIDER_CHECK = {"code": "configured", "ok": True}
PR_HEAD = {"headRefName": "test/topic", "headRefOid": "a" * 40}
JOURNAL_ENTRY = {"id": 7, "type": "decision", "project": "test"}
JOURNAL_PAGE = {
    "availability": "available",
    "total": 2,
    "next_offset": 1,
    "entries": [JOURNAL_ENTRY],
}
EMPTY_JOURNAL = {**JOURNAL_PAGE, "total": 0, "next_offset": None, "entries": []}


@pytest.mark.parametrize(
    ("filename", "reply", "expected"),
    [
        pytest.param("task-status.json", {**DISPATCH_STATUS, "private": "omit"}, {
            **DISPATCH_STATUS, "head_sha": None, "delivery_merge_sha": None, "worktree_disposition": None,
        }, id="status-usable"),
        pytest.param("task-status.json", {"task_id": "test-task", "status": "done"}, None, id="status-missing-nonce"),
        pytest.param("task-status.json", {**DISPATCH_STATUS, "status": False}, None, id="status-nonstring"),
        pytest.param("provider-readiness.json", {
            "ready": True, "checks": [{**PROVIDER_CHECK, "detail": "omit"}],
        }, {"ready": True, "checks": [PROVIDER_CHECK]}, id="readiness-usable"),
        pytest.param("provider-readiness.json", {"ready": True}, None, id="readiness-missing-checks"),
        pytest.param("provider-readiness.json", {
            "ready": False, "checks": [PROVIDER_CHECK],
        }, None, id="readiness-not-ready"),
        pytest.param("provider-readiness.json", {"ready": True, "checks": []}, None, id="readiness-empty-checks"),
        pytest.param("provider-readiness.json", {
            "ready": True, "checks": [PROVIDER_CHECK, {"code": "other", "ok": False}],
        }, None, id="readiness-failed-check"),
        pytest.param("provider-readiness.json", {
            "ready": True, "checks": [PROVIDER_CHECK, {"code": "", "ok": True}],
        }, None, id="readiness-empty-check-code"),
        pytest.param("pr-head.json", {**PR_HEAD, "private": "omit"}, PR_HEAD, id="pr-head-usable"),
        pytest.param("pr-head.json", {"headRefName": PR_HEAD["headRefName"]}, None, id="pr-head-missing-oid"),
        pytest.param("pr-head.json", {**PR_HEAD, "headRefOid": "a" * 39}, None, id="pr-head-malformed-oid"),
        pytest.param("pr-head.json", {
            **PR_HEAD, "headRefOid": PR_HEAD["headRefOid"] + "\n",
        }, None, id="pr-head-oid-with-trailing-newline"),
        pytest.param("journal-page.json", {
            **JOURNAL_PAGE, "entries": [{**JOURNAL_ENTRY, "body": "omit"}],
        }, JOURNAL_PAGE, id="journal-usable-with-next-page"),
        pytest.param("journal-page.json", {
            **EMPTY_JOURNAL, "status": "ok", "heartbeat": True,
        }, EMPTY_JOURNAL, id="journal-usable-empty-page"),
        pytest.param("journal-page.json", {
            **EMPTY_JOURNAL, "availability": "unavailable", "total": None,
        }, None, id="journal-unavailable-empty"),
        # Retain usable page data so each gate must reject on its own.
        pytest.param("journal-page.json", {
            **JOURNAL_PAGE, "availability": "unavailable",
        }, None, id="journal-unavailable-with-data"),
        pytest.param("journal-page.json", {**JOURNAL_PAGE, "status": "failed"}, None, id="journal-failed-status"),
        pytest.param("journal-page.json", {**JOURNAL_PAGE, "status": False}, None, id="journal-malformed-status"),
        pytest.param("journal-page.json", {**JOURNAL_PAGE, "heartbeat": False}, None, id="journal-negative-heartbeat"),
        pytest.param("journal-page.json", {**JOURNAL_PAGE, "heartbeat": "stale"}, None, id="journal-malformed-heartbeat"),
        pytest.param("journal-page.json", {
            "availability": "available", "total": 0, "entries": [],
        }, None, id="journal-missing-next-offset"),
        pytest.param("journal-page.json", {**JOURNAL_PAGE, "next_offset": 1.5}, None, id="journal-fractional-offset"),
        pytest.param("journal-page.json", {
            **JOURNAL_PAGE, "entries": [{"id": 7, "type": "decision"}],
        }, None, id="journal-incomplete-entry"),
        *[
            pytest.param(filename, raw, None, id=f"{filename}-{case}")
            for filename in ("task-status.json", "journal-page.json", "provider-readiness.json", "pr-head.json")
            for case, raw in (("empty", ""), ("malformed-json", '{"broken":'))
        ],
        *[
            pytest.param(filename, json.dumps(reply) + "\n{}", None, id=f"{filename}-two-documents")
            for filename, reply in (
                ("task-status.json", DISPATCH_STATUS),
                ("journal-page.json", JOURNAL_PAGE),
                ("provider-readiness.json", {"ready": True, "checks": [PROVIDER_CHECK]}),
                ("pr-head.json", PR_HEAD),
            )
        ],
    ],
)
def test_cto_projections_report_unknown_for_unusable_replies(
    filename: str, reply: dict[str, object] | str, expected: dict[str, object] | None, tmp_path: Path,
) -> None:
    """Catch documented projections that return success or a diagnostic for unusable data."""
    projection, = [command for command in _cto_recipe_commands() if command.startswith("jq ") and filename in command]
    executable, flags, query, path = shlex.split(projection)
    assert executable == "jq"
    assert re.fullmatch(r"-[ecs]+", flags)
    assert path == f"<absolute private scratch path>/{filename}"

    fixture = tmp_path / filename
    fixture.write_text(reply if isinstance(reply, str) else json.dumps(reply), encoding="utf-8")
    result = subprocess.run(
        ["jq", flags, query, str(fixture)], cwd=tmp_path, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=5, check=False,
    )
    if expected is None:
        assert result.returncode != 0
        assert result.stdout == ""
    else:
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == expected
