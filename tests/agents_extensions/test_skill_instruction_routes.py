"""Reachability checks for task-scoped instruction and fragile mode routing."""
import re
import shlex
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import machinery_path

ROOT = Path(__file__).resolve().parents[2]
SKILLS = machinery_path('agents_extensions/shared/skills')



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
    recipes = (ROOT / "agents_extensions/shared/skills/cto/references/recipes.md").read_text(encoding="utf-8")
    commands = re.findall(r"```bash\n(.*?)\n```", recipes, re.DOTALL)
    capture, = [command for command in commands if command.startswith(prefix)]
    projection, = [command for command in commands if command.startswith("jq ") and filename in command]
    target = f"<absolute private scratch path>/{filename}"

    lexer = shlex.shlex(capture.replace("\\\n", " "), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    words = list(lexer)
    assert words[-2:] == [">", target]
    assert not set(words[:-2]) & {"&&", "||", "|", ";", "&", ">", ">>", "<"}
    assert shlex.split(projection)[-1] == target
