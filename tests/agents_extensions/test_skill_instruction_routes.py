"""Reachability checks for task-scoped instruction and fragile mode routing."""
import inspect
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import UTC, datetime, timedelta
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


@pytest.mark.parametrize("operation", ["effect", "ack"])
def test_documented_cto_delivery_commands_parse_with_real_cli(operation):
    """Ordinary mail must still support the documented fence and effect arguments."""
    from lu_machinery.fleet_comms import cli

    module, words = _documented_command("cto/references/recipes.md", f"deliveries {operation}")
    assert module == "lu_machinery.fleet_comms"
    values = {"<fence-token>": "1", "<outcome digest>": "b" * 64}
    args = cli.build_parser().parse_args([values.get(word, word) for word in words])
    assert args.deliveries_command == operation


def test_startup_inventory_includes_unlisted_and_settled_cto_runs_across_prefixes():
    """Execute the published recovery recipe without a note, historical prefix or access to live records."""
    text = (SKILLS / "cto/references/startup.md").read_text()
    recipe, = re.findall(r"<<'PYTHON'\n(.*?)\nPYTHON", text, re.DOTALL)
    fixture = """
from lu_machinery.dispatcher import store

def inventory(*, include_archive):
    assert not include_archive
    return [
        dict(task_id="before", status="running", initiator="claude-cto", run_nonce="a"),
        dict(task_id="other", status="done", initiator="claude-cto-first", run_nonce="b"),
        dict(task_id="cto-older", status="failed", initiator=None, run_nonce="c"),
        dict(task_id="starting", status="spawning"),
        dict(task_id="lane", status="running", initiator="devops", run_nonce="d"),
    ]

store.strict_task_inventory = inventory
"""
    result = subprocess.run([sys.executable, "-c", fixture + recipe], cwd=ROOT, timeout=15,
                            check=True, text=True, capture_output=True)
    assert result.stdout.splitlines() == [
        "before running a None", "other done b None", "cto-older failed c None", "starting spawning None None",
    ]


def test_documented_kinds_for_held_work_are_listed_by_the_startup_render() -> None:
    """Defect class: held work filed under a tracker kind the successor's default render omits."""
    recipe = " ".join((SKILLS / "cto/references/recipes.md").read_text(encoding="utf-8").split())
    kinds = re.findall(r"`([a-z_]+)`", recipe.split("Give the item one of these:", 1)[1].split(".", 1)[0])
    assert kinds
    for kind in kinds:
        assert startup_items([{"kind": kind, "id": "item-1", "statement": "held"}]), kind


def test_cto_note_template_keeps_the_successor_recall_anchors() -> None:
    """Catch a note template that loses a label the successor's checks read."""
    from lu_machinery.session_canary.recall_core import _cto_anchors

    template, = re.findall(
        r"```text\n(.*?)\n```", (SKILLS / "cto/references/handoff.md").read_text(encoding="utf-8"), re.DOTALL,
    )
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


NEWS_CLOCK = datetime(2026, 12, 28, 7, 36, 12, 500_000, tzinfo=UTC)


def _news(name: str, *, stored_ago: timedelta, source: str = "cli-watch:codex") -> dict[str, str]:
    stored = NEWS_CLOCK - stored_ago
    return {
        "title": name, "summary": "notes", "link": "https://example.com/r", "source": source,
        "published_at": (stored - timedelta(hours=23)).isoformat().replace("+00:00", "Z"),
        "fetched_at": stored.isoformat().replace("+00:00", "Z"),
    }


NEWS_PAGE = {"availability": "available", "next_offset": None, "entries": [
    _news("codex 9.2", stored_ago=timedelta(hours=2)),
    _news("codex 9.1", stored_ago=timedelta(hours=24, milliseconds=-100)),
    _news("codex 9.0", stored_ago=timedelta(hours=24, seconds=2)),
    _news("a brief", stored_ago=timedelta(hours=2), source="eggbot"),
]}
NEWS_LINES = "".join(f"codex {version} | notes | https://example.com/r\n" for version in ("9.2", "9.1"))


def _news_command() -> str:
    command, = re.findall(r"```bash\n(.*?/api/news.*?)\n *```", (SKILLS / "cto/SKILL.md").read_text(encoding="utf-8"), re.DOTALL)
    return command


def test_morning_report_news_window_covers_the_intake_lookback() -> None:
    """Defect class: the intake stores an older release today, and the report's publication window leaves it out."""
    from lu_machinery.api.journal_router import _SINCE_WINDOWS
    from lu_machinery.intake.cli_watch import collect_cli_releases

    window, = re.findall(r"[?&]since=(\w+)", _news_command())
    lookback = inspect.signature(collect_cli_releases).parameters["lookback_days"].default
    assert _SINCE_WINDOWS[window] > timedelta(days=lookback)


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        pytest.param(NEWS_PAGE, NEWS_LINES, id="stored-in-the-last-day"),
        pytest.param({**NEWS_PAGE, "entries": []}, "", id="quiet-day"),
        pytest.param({**NEWS_PAGE, "availability": "db_unavailable", "entries": []}, None, id="unavailable"),
        pytest.param({**NEWS_PAGE, "next_offset": 100}, None, id="more-pages"),
        pytest.param({"detail": "unknown_project"}, None, id="refused-query"),
        pytest.param(None, None, id="monitor-down"),
    ],
)
def test_morning_report_news_command_tells_a_quiet_day_from_an_unreadable_list(
    reply: dict[str, object] | None, expected: str | None, tmp_path: Path,
) -> None:
    """Defect class: an unreadable news list looks like a quiet day, or a release stored today is lost by its date."""
    command, clocks = re.subn(r"\bnow\b", str(NEWS_CLOCK.timestamp()), _news_command())
    assert clocks == 1
    curl = tmp_path / "curl"
    body = "exit 7" if reply is None else f"printf '%s' {shlex.quote(json.dumps(reply))}"
    curl.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    curl.chmod(0o755)
    result = subprocess.run(
        ["bash", "-c", command], cwd=tmp_path, env={"PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.stdout == (expected or "")
    assert (result.returncode == 0) == (expected is not None), result.stderr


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


# The product adds these routes, and a machinery checkout has no product to ask.
PRODUCT_ROUTES = {"/api/dashboard/track/{}", "/api/dashboard/module/{}/{}"}


def test_instructions_name_only_routes_the_monitor_serves(tmp_path: Path) -> None:
    """Defect class: an instruction sends agents to a Monitor route that does not exist."""
    from lu_machinery.api.main import create_app
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import EMPTY

    paths = create_app(fixture_context(tmp_path), product=EMPTY).openapi()["paths"]
    served = {re.sub(r"\{[^}]+\}", "{}", path) for path in paths} | PRODUCT_ROUTES
    shared = SKILLS.parent
    sources = [*SKILLS.rglob("*.md"), *(shared / "prompts").rglob("*.md"), *(shared / "rules").glob("*.md")]
    named = {
        (source.relative_to(shared).as_posix(), raw)
        for source in sources
        for raw in re.findall(
            # A route alone or after a host and port, as in a curl command.
            r"(?:(?<![\w.])|(?<=:\d{4}))/api/(?:<[^>\n]+>|\{[^}\n]+\}|[\w./:-])+", source.read_text(encoding="utf-8"))
    }
    assert named
    missing = set()
    for source, raw in named:
        # A path segment holding a placeholder, such as `epic:<N>`, is one parameter.
        route = re.sub(r"[^/]*(?:<[^>]+>|\{[^}]+\}|\b[A-Z][A-Z_]+\b)[^/]*", "{}", raw.rstrip(".:/"))
        if route not in served:
            missing.add((source, raw))
    assert not missing


def test_url_map_names_served_operations_and_covers_every_route_group(tmp_path: Path) -> None:
    """Defect class: the rules URL map names an operation the Monitor does not serve, omits a required
    query parameter, drops the /api index, or leaves out a whole group of live machinery routes."""
    from urllib.parse import parse_qs

    from fastapi.testclient import TestClient

    from lu_machinery.api.api_index import group_of
    from lu_machinery.api.main import create_app
    from lu_machinery.api.monitor_context import fixture_context
    from lu_machinery.api.product_contribution import EMPTY

    client = TestClient(create_app(fixture_context(tmp_path), product=EMPTY))
    operations = {
        (method.upper(), re.sub(r"\{[^}]+\}", "{}", path)): operation
        for path, methods in client.get("/openapi.json").json()["paths"].items()
        for method, operation in methods.items()
    }
    workflow = (SKILLS.parent / "rules/workflow.md").read_text(encoding="utf-8")
    mapped = re.findall(r"`(GET|POST|PUT|PATCH|DELETE) (/api[^`?\s]*)(?:\?([^`\s]*))?`", workflow)
    assert ("GET", "/api", "") in mapped
    covered, wrong = set(), set()
    for method, raw, query in mapped:
        path = re.sub(r"<[^>]+>|\{[^}]+\}", "{}", raw)
        operation = operations.get((method, path))
        if operation is None:
            if path not in PRODUCT_ROUTES or method != "GET":
                wrong.add(f"{method} {raw}: not served")
            continue
        required = {p["name"] for p in operation.get("parameters", []) if p["in"] == "query" and p.get("required")}
        if missing := required - set(parse_qs(query, keep_blank_values=True)):
            wrong.add(f"{method} {raw}: missing {sorted(missing)}")
        covered.add(group_of(raw))
    assert not wrong
    index = client.get("/api").json()
    assert {group["name"] for group in index["groups"]} <= covered
