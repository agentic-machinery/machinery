"""Reachability checks for task-scoped instruction and fragile mode routing."""
import json
import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.control_plane.driver_tracker import startup_items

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


def _documented_command(relative: str, marker: str) -> tuple[str, list[str]]:
    """Return the module and arguments of the one documented command that contains the marker."""
    blocks = re.findall(r"```bash\n(.*?)\n```", (SKILLS / relative).read_text(encoding="utf-8"), re.DOTALL)
    command, = [block for block in blocks if marker in block]
    words = shlex.split(command.replace("\\\n", " "))
    module = words.index("-m") + 1
    return words[module], words[module + 1:]


CTO_TRANSFER_VALUES = {
    "$SESSION_HANDOFF_AGENT": "claude-epics", "$packet_agent": "claude-epics", "$source_slot": "claude-epics",
    "$destination_provider": "codex", "$generation": "1", "$handoff_note_id": "C-77",
    "$lineage_id": "lineage-test", "$rollover_id": "rollover-test", "$cto_receipt": "a" * 64,
    "<fence-token>": "1", "<outcome digest>": "b" * 64,
}


@pytest.mark.parametrize(
    ("relative", "marker", "operation", "step_one"),
    [
        ("thread-rollover/references/prepare.md", "--cto-target", "prepare", False),
        ("thread-rollover/references/prepare.md", "ready-cto", "ready-cto", True),
        ("thread-rollover/references/prepare.md", "cancel-cto", "cancel-cto", False),
        ("thread-rollover/references/resume.md", "advance-cto", "advance-cto", False),
        ("cto/references/handoff.md", "cto-transfer", "cto-transfer", True),
        ("cto/references/recipes.md", "deliveries effect", "effect", True),
        ("cto/references/recipes.md", "deliveries ack", "ack", False),
    ],
)
def test_documented_cto_transfer_commands_parse_with_real_cli(
    relative: str, marker: str, operation: str, step_one: bool,
) -> None:
    """Catch a CTO handoff step whose documented flags the real command refuses at the last action."""
    from lu_machinery.fleet_comms import authority, cli
    from lu_machinery.orchestration import thread_handoff

    # Any one of these proves #2802 is in the tree, so renaming a single command fails instead of skipping.
    ready_record = (
        hasattr(thread_handoff, "cmd_ready_cto") or hasattr(cli, "_cto_delivery")
        or hasattr(authority.AuthorityService, "cto_effect")
    )
    if step_one and not ready_record:
        pytest.skip("the ready-record commands land with #2802")
    module, words = _documented_command(relative, marker)
    parser = {
        "lu_machinery.fleet_comms": cli.build_parser,
        "lu_machinery.orchestration.thread_handoff": thread_handoff.build_parser,
    }[module]()
    arguments = parser.parse_args([CTO_TRANSFER_VALUES.get(word, word) for word in words])
    assert operation in {getattr(arguments, "command", None), getattr(arguments, "deliveries_command", None)}


def _cto_transfer_instructions() -> list[str]:
    """Return the instructions that follow the documented `cto-transfer` read, in reading order."""
    text = (SKILLS / "cto/references/handoff.md").read_text(encoding="utf-8")
    after_read = text.split("deliveries cto-transfer", 1)[1]
    return [" ".join(line.split()) for line in re.findall(r"^- (.*(?:\n  .*)*)", after_read, re.MULTILINE)]


@pytest.mark.parametrize("consumed", ["true", "false"])
def test_cto_holds_are_read_first_in_either_consumed_state(consumed: str) -> None:
    """Defect class (#2813): a consumed record ends the turn before its populated holds list is read."""
    other = {"true": "false", "false": "true"}[consumed]
    applicable = [line for line in _cto_transfer_instructions() if not line.startswith(f"`consumed: {other}`")]
    assert "`holds`" in applicable[0]


def test_cto_refusal_code_is_documented_under_the_tag_the_supervisor_writes(tmp_path: Path) -> None:
    """Defect class (#2813): the procedure sends the reader to a journal tag that holds no refusal code."""
    tag, = re.findall(r"`journalctl -t ([\w-]+)`", " ".join(_cto_transfer_instructions()))
    logger = tmp_path / "logger"
    logger.write_text('#!/bin/sh\nprintf "%s\\n" "$*" > "$JOURNAL"\n', encoding="utf-8")
    logger.chmod(0o755)
    journal = tmp_path / "journal"
    subprocess.run(
        ["bash", "-c", 'source "$1"; session_supervisor_cto_stop_refused CTO_ROLLOVER_WAKE_EXPIRED', "bash",
         str(machinery_path("lib/session_supervisor.sh"))],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "JOURNAL": str(journal),
             "LC_SUPERVISORY_DELIVERY": ""},
        stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=True,
    )
    assert journal.read_text(encoding="utf-8") == f"-t {tag} CTO_ROLLOVER_WAKE_EXPIRED\n"


def test_documented_kinds_for_held_work_are_listed_by_the_startup_render() -> None:
    """Defect class: held work filed under a tracker kind the successor's default render omits."""
    recipe = " ".join((SKILLS / "cto/references/recipes.md").read_text(encoding="utf-8").split())
    kinds = re.findall(r"`([a-z_]+)`", recipe.split("Give the item one of these:", 1)[1].split(".", 1)[0])
    assert kinds
    for kind in kinds:
        assert startup_items([{"kind": kind, "id": "item-1", "statement": "held"}]), kind


def test_cto_note_template_gives_the_successor_its_transfer_fields_and_recall_anchors() -> None:
    """Catch a note template that loses a transfer line or a label the successor's checks read."""
    from lu_machinery.session_canary.recall_core import _cto_anchors

    template, = re.findall(
        r"```text\n(.*?)\n```", (SKILLS / "cto/references/handoff.md").read_text(encoding="utf-8"), re.DOTALL,
    )
    for prefix in ("Request id: ", "Predecessor thread: ", "Stream generation: ", "Destination provider: "):
        assert sum(line.startswith(prefix) for line in template.splitlines()) == 1
    workers = [(f"cto-test-{index}", f"{index:032x}") for index in range(10)]
    worker_line, = [line for line in template.splitlines() if line.startswith("- <task ID> <full run nonce>")]
    note = template.replace(worker_line, "\n".join(
        f"- {task} {nonce} owner/repo#{index}: deliverable {index}" for index, (task, nonce) in enumerate(workers)
    ))
    actions = iter(("first", "second", "third"))
    note = re.sub("<next action>", lambda _: next(actions), note).replace("<C-item>", "C-9")
    note = re.sub(r"<([^<>\n]+)>", r"\1", note)
    _, anchors = _cto_anchors({"id": "C-77", "statement": note}, "epics", "epic:1", [])
    assert {"next-handoff-3", "workset-1", "constraint-1"} <= {anchor["id"] for anchor in anchors}
    assert len(anchors) == 10
    assert len(note) <= 4_000


@pytest.mark.parametrize(
    ("prefix", "filename"),
    [
        ("/absolute/bound/python -I -m lu_machinery.dispatch status", "task-status.json"),
        ("curl -fsS", "journal-page.json"),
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
            for filename in ("task-status.json", "journal-page.json", "pr-head.json")
            for case, raw in (("empty", ""), ("malformed-json", '{"broken":'))
        ],
        *[
            pytest.param(filename, json.dumps(reply) + "\n{}", None, id=f"{filename}-two-documents")
            for filename, reply in (
                ("task-status.json", DISPATCH_STATUS),
                ("journal-page.json", JOURNAL_PAGE),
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


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_driver_prompt_uses_monitor_and_github_without_ranked_pick_list(provider):
    """Cold-start guidance can outlive a retired reader on either native harness."""
    prompt = subprocess.run(
        ["bash", "-ec", """
            source "$2"
            LC_EPIC=fixture LC_PROVIDER="$1" LC_DRY_RUN=1 FLEET_COMMS_PLANE_MODE=authority
            LC_FORWARD_ARGS=(--agent fixture)
            launcher_bind_drive_epic
            printf '%s' "$LC_DRIVER_PROMPT"
        """, "bash", provider, str(machinery_path("lib/launcher_core.sh"))],
        cwd=ROOT, env={"PATH": os.environ["PATH"]}, capture_output=True, text=True, timeout=10, check=True,
    ).stdout
    assert "Monitor" in prompt and "GitHub" in prompt and "project" in prompt.lower()
    assert "grok-bot" in prompt and "handoff_note" in prompt and "plane-status" in prompt
    assert "/api/work/" not in prompt and "Work API" not in prompt


def test_orientation_sources_do_not_direct_agents_to_a_retired_queue():
    """Catch named routes and prose-only directions that survive a callsite removal."""
    sources = [
        SKILLS / "cto/references/recipes.md",
        SKILLS / "drive-epic/SKILL.md",
        SKILLS / "drive-epic/references/orient.md",
        SKILLS / "drive-epic/references/queue-and-capacity.md",
        machinery_path("agents_extensions/shared/rules/core.md"),
        machinery_path("agents_extensions/shared/hooks/session-setup.sh"),
        ROOT / "docs/runbooks/agent-seat-onboarding.md",
        machinery_path("lib/handoff_identity.sh"),
        machinery_path("session_canary/shared_hydration.py"),
    ]
    retired = re.compile(r"/api/work/|Work API|Work projection|/next\b|\bnext`? (?:list|queue)\b", re.I)
    assert not {p.name: m.group() for p in sources if (m := retired.search(" ".join(p.read_text().split())))}
