"""Admission at the submitted brief and the exact Git tree it will run on."""

import json
import os
import shutil
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.config_layer import load_config_data
from lu_machinery.dispatcher import brief_gate, checks, cli, git, queue, store, worker
from lu_machinery.fleet import ignored_task_output
from lu_machinery.orchestration.task_record_causes import counts_as_lost_work
from lu_machinery.review import record_cf_verdict as recorder
from tests.dispatcher.conftest import run_git
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots  # noqa: F401

BRIEF = "Card: example/project#42\nX-Agent: codex/adm-worker\nFull-send. Fix the reader.\n"
SOURCE = "MANIFEST.in"
pytestmark = pytest.mark.usefixtures("configured_roots")


@pytest.fixture(autouse=True)
def own_message_store(tmp_path, monkeypatch):
    """A refused start writes a letter. The store that all tests of one process share must not get it."""
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(tmp_path / "fleet-comms"))


def inspect(tmp_path, text, *flags, mode="workspace-write"):
    args = cli.build_parser().parse_args([
        "dispatch", "--agent", "codex", "--model", current_sol(), "--task-id", "adm-worker",
        "--mode", mode, "--prompt", text, *flags,
    ])
    return args, brief_gate.inspect(args, text, "codex", tmp_path / "adm-worker.json")


@pytest.fixture
def tree(tmp_path):
    tmp_path = tmp_path / "repo"
    tmp_path.mkdir()
    run_git(tmp_path, "init", "-q", "-b", "main")
    for item in ("MANIFEST.in", "tests/machinery_tests.txt", "lu_machinery/agent_deploy/release.v1.json",
                 "agents_extensions/shared/rules/existing.md", "src/parser.py", "tests/src/test_parser.py",
                 "pages/[slug].astro", "pages/s.astro"):
        file = tmp_path / item
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("fixture")
    (tmp_path / "link").symlink_to("src")
    run_git(tmp_path, "add", ".")
    run_git(tmp_path, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "base")
    return tmp_path, run_git(tmp_path, "rev-parse", "HEAD")


def scoped(tree, text, *paths):
    repo, sha = tree
    args, report = inspect(repo, text, *(arg for path in paths for arg in ("--owned-path", path)))
    brief_gate.check_scope(report, args, repo, sha)
    return report


def evaluate(tree, text, *paths):
    return scoped(tree, text, *paths).refusals


@pytest.mark.parametrize(("directory", "count", "warned"), [
    ("src/wide", 41, True), ("src/wide", 40, False), ("curriculum/a1", 41, False),
])
def test_owned_directory_far_wider_than_a_small_pr_warns_without_refusing(tree, capsys, directory, count, warned):
    """Defect: a brief that owns a whole package looks as narrow as one that owns its files, or a lesson
    directory or the warning itself blocks a dispatch."""
    repo, _ = tree
    (repo / directory).mkdir(parents=True)
    for number in range(count):
        (repo / directory / f"part_{number}.txt").touch()
    run_git(repo, "add", ".")
    run_git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "wide")
    assert evaluate((repo, run_git(repo, "rev-parse", "HEAD")), BRIEF, directory) == []
    assert ("broad brief" in capsys.readouterr().err) is warned


def test_new_path_lines_come_from_the_owned_paths_and_the_start_commit(tree):
    """Defect: a start is refused, or sent with a wrong header, because its brief does not repeat what the owned
    paths and the start commit already say."""
    (tree[0] / "added.py").touch()  # untracked, so still absent from the start commit
    silent = scoped(tree, BRIEF, "added.py", SOURCE)
    declared = scoped(tree, BRIEF + "New path: added.py", "added.py", SOURCE)
    stale = scoped(tree, BRIEF + f"- New path: {SOURCE}\nKeep this line.\n", "added.py", SOURCE)
    for report in (silent, declared, stale):
        assert report.refusals == []
        assert brief_gate._HEADER.findall(report.prompt).count(("New path", "added.py")) == 1
        assert ("New path", SOURCE) not in brief_gate._HEADER.findall(report.prompt)
    assert ["added.py" in change for change in silent.header_changes] == [True]
    assert declared.header_changes == []
    assert SOURCE in " ".join(stale.header_changes) and "Keep this line.\n" in stale.prompt


def test_deleting_an_absent_path_is_not_read_as_adding_it(tree):
    """Defect: a misspelled Delete path becomes a new file."""
    assert [code for code, _ in evaluate(tree, BRIEF + "Delete path: gone.py", "gone.py")] == ["brief_path_missing"]
    assert [code for code, _ in evaluate(tree, BRIEF + "New path: gone.py\nDelete path: gone.py", "gone.py")
            ] == ["brief_path_missing"]


def test_new_path_outside_the_owned_paths_never_grants_itself(tree):
    """Defect: a brief widens its own write scope through a header line."""
    assert evaluate(tree, BRIEF + "New path: other.py", SOURCE) == [
        ("brief_scope_incomplete", "missing --owned-path other.py")]


@pytest.mark.parametrize("operation,name", [("New", "added"), ("Delete", "existing")])
def test_shared_resource_change_cannot_omit_either_registry(tree, operation, name):
    path = f"agents_extensions/shared/rules/{name}.md"
    text = BRIEF + f"{operation} path: {path}"
    assert evaluate(tree, text, path) == [
        ("brief_scope_incomplete", "missing --owned-path MANIFEST.in"),
        ("brief_scope_incomplete", "missing --owned-path lu_machinery/agent_deploy/release.v1.json"),
    ]
    assert evaluate(tree, text, path, "MANIFEST.in", "lu_machinery/agent_deploy") == []


def test_omitted_companion_or_declared_test_requires_ownership_without_auto_grants(tree):
    assert evaluate(tree, BRIEF, "src/parser.py") == [
        ("brief_scope_incomplete", "missing --owned-path tests/src/test_parser.py")
    ]
    assert evaluate(tree, BRIEF, "src/parser.py", "tests/src") == []
    assert evaluate(tree, BRIEF + "Test path: tests/src/test_parser.py", "MANIFEST.in")[0][0] == "brief_scope_incomplete"


@pytest.mark.parametrize("bad", ["link", "link/new.py", "../src", "/etc", "./src", ".git/config", "x\\y",
                                 "src/*.py", "src/[ab]", "x\u202e.md", "x\n.md", "x\x00.md", "src/parser.py/a"])
def test_new_path_cannot_smuggle_an_escape_pattern_symlink_or_control_character(tree, bad):
    errors = evaluate(tree, BRIEF + f"New path: {bad}", bad)
    assert "brief_path_invalid" in dict(errors)
    assert all("\n" not in msg and "\u202e" not in msg for _, msg in errors)


def test_unreadable_base_is_not_treated_as_an_empty_tree(tree):
    assert evaluate((tree[0], "a" * 40), BRIEF + "New path: target", "target")[0][0] == "brief_base_unreadable"


def test_unreadable_staged_input_and_isolated_review_refuse_even_with_a_readable_sibling(tmp_path):
    root = tmp_path / "adm-worker.inputs"
    root.mkdir()
    (root / "file").write_text("data")
    (root / "link").symlink_to(root / "file")
    (root / "dir").symlink_to(root)
    os.mkfifo(root / "fifo")
    (root / "unreadable").touch(mode=0o000)

    def inputs(path, *flags):
        return inspect(tmp_path, f"Inputs: batch_state/tasks/{path}", *flags, mode="read-only")[1].refusals

    assert not inputs("adm-worker.inputs/file")
    assert not inputs("adm-worker.inputs/")
    for path in ("other.inputs/file", "adm-worker.inputs/missing", "adm-worker.inputs/link", "adm-worker.inputs/fifo",
                 "adm-worker.inputs/dir/file", "adm-worker.inputs/../file", "adm-worker.inputs/unreadable"):
        assert "brief_input_unreadable" in dict(inputs(path))
    assert not inputs("adm-worker.inputs/file", "--server", "some-peer")
    assert "brief_input_unreadable" in dict(inputs("adm-worker.inputs/file", "--review-attempt", "manifest"))


def test_wrong_review_profile_and_risk_report_both_argument_and_brief_defects(tmp_path):
    for text, flags in [
        ("Review: profile docs, risk normal", []),
        ("Run --review-profile=docs --risk normal", []),
        ("Check the reader.", ["--review-profile", "docs", "--risk=normal"]),
    ]:
        _, result = inspect(tmp_path, text, *flags, mode="read-only")
        assert set(dict(result.refusals)) == {"brief_review_profile_invalid", "brief_review_risk_invalid"}


@pytest.mark.parametrize("line", ["X-Agent: codex/wrong", "X-Agent: other/adm-worker", "X-Agent: adm-worker",
                                  "Task-ID: wrong", "X-Agent: codex/adm-worker\nX-Agent: codex/adm-worker"])
def test_x_agent_or_task_id_drift_cannot_misattribute_commits(tmp_path, line):
    """Defect: a header copied from another task refuses the start, or reaches the worker and misattributes its commits."""
    _, result = inspect(tmp_path, f"Full-send.\n{line}\r\nThen fix it.\n", "--owned-path", SOURCE)
    assert result.refusals == []
    stated = {(key, value.strip()) for key, value in brief_gate._HEADER.findall(result.prompt)}
    assert stated == {("X-Agent", "codex/adm-worker"), ("Task-ID", "adm-worker")}
    assert "\r\nThen fix it.\n" in result.prompt
    assert bool(result.header_changes) is ("wrong" in line or "other" in line or line == "X-Agent: adm-worker")


@pytest.mark.parametrize("quoted", [
    "```text\nX-Agent: codex/other\nNew path: MANIFEST.in\n```\n", "> X-Agent: codex/other\n> New path: MANIFEST.in\n",
    "    X-Agent: codex/other\n    New path: MANIFEST.in\n", "\tX-Agent: codex/other\n",
])
@pytest.mark.parametrize("brief", ["Full-send.\n\n{}", "{}\nFull-send."])
def test_quoted_header_example_is_left_as_written(tree, brief, quoted):
    """Defect: writing the header rewrites an example the brief quotes, or turns it into a second, wrong header."""
    text = brief.format(quoted)
    report = scoped(tree, text, SOURCE, "added.py")
    assert report.refusals == [] and len(report.header_changes) == 1
    assert report.prompt.partition("\n- ")[0].endswith(text.rstrip("\n") + "\n")
    visible = brief_gate._without_code_fences(report.prompt, keep_unclosed=False)
    assert {(key, value) for key, value in brief_gate._HEADER.findall(visible)} == {
        ("X-Agent", "codex/adm-worker"), ("Task-ID", "adm-worker"), ("New path", "added.py")}


def test_a_brief_sent_without_a_header_reports_no_header_change(tree):
    """Defect: a freeform short-rules start says it added a line that its prompt does not have."""
    args, report = inspect(tree[0], "Create the reader.", "--owned-path", "added.py", "--rules", "short")
    brief_gate.check_scope(report, args, *tree)
    assert report.refusals == [] and report.header_changes == [] and "New path" not in report.prompt


def test_structured_write_without_delivery_or_scope_and_an_unsafe_prompt_refuse_together(tmp_path):
    _, result = inspect(tmp_path, "Card: #42\nFix it.\x1b")
    assert set(dict(result.refusals)) == {"brief_scope_missing", "brief_delivery_missing", "brief_text_invalid"}


def test_standard_clauses_append_once_and_changed_marker_cannot_replace_policy(tmp_path):
    _, result = inspect(tmp_path, BRIEF, "--owned-path", SOURCE)
    clauses = load_config_data("brief_clauses.yaml")["clauses"]
    assert result.appended == list(clauses)
    for key, body in clauses.items():
        assert result.prompt.count(f"- {key}: {body}") == 1
    _, replay = inspect(tmp_path, result.prompt, "--owned-path", SOURCE)
    assert not replay.refusals and not replay.appended and replay.prompt == result.prompt
    _, drift = inspect(tmp_path, BRIEF + "- NO-TMUX: other rules", "--owned-path", SOURCE)
    assert "brief_clause_invalid" in dict(drift.refusals)


def test_account_conflict_with_abbreviated_and_equals_flags_is_never_last_pin_wins(tmp_path):
    _, report = inspect(tmp_path, BRIEF, "--codex-account=sub", "--codex-acc", "b-sub")
    assert "brief_account_refused" in dict(report.refusals)


@pytest.mark.parametrize("profile", [None, "code", "infra"])
def test_excluded_review_profile_cannot_borrow_eligibility_from_another_account(monkeypatch, profile):
    model = "gemini-4-neon-high"
    seats = recorder.REVIEW_CANDIDATES
    monkeypatch.setitem(seats, model, replace(seats[model], review_profiles=frozenset({"ukrainian"})))
    options = {"review_profile": profile, "research_role": "review"}
    for extra in ({}, {"agy_account": "a"}):
        with pytest.raises(store.RefusalError, match="review_profile_refused") as refusal:
            checks.check_model_admission("agy", model, "read-only", {**options, **extra}, b"Review")
        assert refusal.value.refusal_reason == store.RefusalReason.REVIEW_REVIEWER_INELIGIBLE
    checks.check_model_admission("agy", model, "read-only", {**options, "agy_account": "b"}, b"Review")
    checks.check_model_admission("agy", model, "read-only", {"review_profile": "ukrainian"}, b"Review")


@pytest.fixture
def admission_dispatch(tree, tmp_path, monkeypatch, hermetic_monitor):
    # This fixture is the main dispatcher even when pytest itself runs inside a placed worker.
    monkeypatch.delenv(worker.ownership.PLACED_WORKTREE_ENV, raising=False)
    repo, _ = tree
    tasks = tmp_path / "tasks"
    remote = tmp_path / "origin.git"
    run_git(repo, "clone", "--bare", ".", str(remote))
    run_git(repo, "remote", "add", "origin", str(remote))
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.setenv("LEARN_UKRAINIAN_PYTHON", sys.executable)
    monkeypatch.setattr(git, "resolve_repo", lambda _: (repo, dict(key="public", github=str(remote), transport="file")))
    spawned = []

    def start(spec, record, prompt, timeout, **kwargs):
        store.create(record, prompt)
        spawned.append(record)

    monkeypatch.setattr(worker, "start", start)

    def dispatch(*args):
        return cli.main(["dispatch", "--agent", "codex", "--model", current_sol(), "--mode", "workspace-write",
                         "--task-id", "adm-worker", *args])

    return SimpleNamespace(dispatch=dispatch, tasks=tasks, spawned=spawned)


@pytest.mark.parametrize("dry", [True, False])
def test_all_brief_refusals_precede_task_publication_and_start(admission_dispatch, capsys, dry):
    text = "Card: #21\nX-Agent: codex/old\nReview: --risk normal --review-profile docs\nInput: old.inputs/file\nDelete path: missing"
    assert admission_dispatch.dispatch("--prompt", text, "--owned-path", "missing", *(["--dry-run"] if dry else [])) == 2
    error = capsys.readouterr().err
    for code in ("brief_path_missing", "brief_delivery_missing",
                 "brief_review_risk_invalid", "brief_review_profile_invalid", "brief_input_unreadable"):
        assert code in error
    assert not admission_dispatch.spawned and not list(admission_dispatch.tasks.glob("*.json"))


def test_standing_issue_and_continuation_words_do_not_select_a_branch_or_require_a_list(
    admission_dispatch, capsys,
):
    flags = ("--prompt", BRIEF + "Adopt the best parts of #12 and #13.\n", "--owned-path", SOURCE,
             "--owned-path", SOURCE, "--codex-account=sub", "--account-reason", "pinned")
    assert admission_dispatch.dispatch(*flags, "--dry-run") == 0
    dry_run = capsys.readouterr()
    assert "honoured" not in dry_run.err
    plan = json.loads(dry_run.out)
    assert plan["account_choice"]["source"] == "explicit" and plan["codex_account"] == "sub"
    assert "NO-TMUX" in plan["brief_gate"]["appended_clauses"]
    assert not admission_dispatch.spawned and not list(admission_dispatch.tasks.glob("*.json"))
    assert admission_dispatch.dispatch(*flags) == 0
    assert "--codex-account honoured (sub)" in capsys.readouterr().err
    record, = admission_dispatch.spawned
    assert record["owned_paths"] == [SOURCE]
    saved = store.read("adm-worker")["job_shadow"]
    assert saved["job_kind"] == "everyday_code" and saved["source"] == "inferred"
    assert (saved["actual_model"], saved["actual_pool"]) == (current_sol(), "codex:a")
    prompt = Path(record["prompt_file"]).read_bytes()
    assert b"- NO-TMUX:" in prompt and store.digest(prompt) == record["prompt_sha256"]


def test_read_only_file_delivery_requires_a_destination_and_host_files_need_staging(tmp_path):
    brief = "## Inputs\n- /outside/data\n## Output\nDeliver the revised files."
    _, result = inspect(tmp_path, brief, mode="read-only")
    assert set(dict(result.refusals)) == {"brief_delivery_missing", "brief_input_unreadable"}
    _, valid = inspect(tmp_path, "Inputs: included below\nDeliver the revised files inline.", mode="read-only")
    assert not valid.refusals


def test_protected_tooling_cannot_request_an_ordinary_code_review_in_the_write_brief(tmp_path):
    flags = ("--owned-path", "lu_machinery/agent_runtime/example.py")
    _, wrong = inspect(tmp_path, BRIEF + "Review: risk critical, profile code.", *flags)
    assert "brief_review_profile_invalid" in dict(wrong.refusals)
    _, right = inspect(tmp_path, BRIEF + "Review: risk critical, profile infra.", *flags)
    assert not right.refusals


@pytest.mark.usefixtures("grok_open")
def test_unlisted_route_cannot_borrow_the_models_review_profile():
    with pytest.raises(store.RefusalError, match="review_profile_refused"):
        checks.check_model_admission("cursor", "grok-4.7-high", "read-only", {"review_profile": "code"}, b"Review")


def test_missing_generated_output_is_reported_before_grant_or_launch(admission_dispatch, capsys):
    assert admission_dispatch.dispatch("--prompt", BRIEF + "New path: site/src/components/front.ts",
                                        "--owned-path", "site/src/components/front.ts", "--dry-run") == 2
    assert "brief_scope_incomplete: missing --owned-path docs/lesson-schema.yaml" in capsys.readouterr().err
    assert not admission_dispatch.spawned


def test_write_pr_requires_a_real_publish_branch_not_a_narrative_mention(tmp_path):
    _, result = inspect(tmp_path, BRIEF + "Continue #42 on the same branch.", "--owned-path", SOURCE, "--pr", "42")
    assert "brief_delivery_missing" in dict(result.refusals)


def test_input_manifest_name_is_not_another_tasks_directory(tmp_path):
    text = "Inputs: ./notes.md and manifest.inputs"
    assert not inspect(tmp_path, text, mode="read-only")[1].refusals


def test_unknown_pin_and_wrong_seat_are_reported_with_other_errors_without_echoing_input(tmp_path):
    _, report = inspect(tmp_path, BRIEF, "--codex-account", "untrusted-value", "--claude-account", "a")
    assert [code for code, _ in report.refusals].count("brief_account_refused") == 2
    assert "brief_scope_missing" in dict(report.refusals)
    assert "untrusted-value" not in str(report.refusals)


def test_wrong_publish_pr_head_refused_before_any_worker_start(admission_dispatch, monkeypatch, capsys):
    monkeypatch.setattr(recorder, "_pr", lambda *_: {"headRefName": "other", "headRefOid": "0" * 40})
    monkeypatch.setattr(git, "publish_start", lambda repo, *_: (run_git(repo, "rev-parse", "HEAD"), "origin"))
    assert admission_dispatch.dispatch("--prompt", BRIEF, "--branch", "feature", "--pr", "42",
                                       "--owned-path", SOURCE) == 2
    assert "brief_delivery_missing" in capsys.readouterr().err
    assert not admission_dispatch.spawned and not list(admission_dispatch.tasks.glob("*.json"))


def test_explicit_input_requires_the_workers_mount_not_the_host_source(tmp_path):
    args, _ = inspect(tmp_path, "Read", "--input", "/outside/input", mode="read-only")
    for path in ("/outside/input", "/agy-inputs/1", "/agy-inputs/0", "/outside/bad.inputs.bak"):
        report = brief_gate.inspect(args, f"Input: {path}", "agy", tmp_path / "adm-worker.json",
                                    mounts=frozenset({"/agy-inputs/0"}))
        assert ("brief_input_unreadable" in dict(report.refusals)) == (path != "/agy-inputs/0")


@pytest.mark.parametrize("operation,name", [("New", "test_added"), ("Delete", "test_parser")])
def test_unregistered_test_change_would_stop_collection_before_any_shard_runs(tree, operation, name):
    path = f"tests/src/{name}.py"
    text = BRIEF + f"{operation} path: {path}"
    assert evaluate(tree, text, path) == [
        ("brief_scope_incomplete", "missing --owned-path tests/machinery_tests.txt")
    ]
    assert evaluate(tree, text, path, "tests/machinery_tests.txt") == []


@pytest.mark.parametrize("text", [
    "## Input contract\nGET /api/orient\n/metrics\n| cold / warm | driver / worker |",
    "## Inputs\nGET /api/orient and driver / worker",
    "Fix how --risk is parsed in the reader.",
    "--review-profile is the option the reader should display.",
    "Document what --review-profile means.",
    "Risk: this change touches a shared reader.",
    "Deliver a ranked list of findings with evidence.",
    "Deliverable: a short summary.",
    "Deliver findings with file:line evidence.",
    "Deliver a list of the files that import it.",
    "Deliver a verdict on release 0.1.128.",
    "Deliverable: one table, e.g. path and reason.",
    "Deliver your findings as JSON with file, line and reason.",
    "Deliver file:line evidence for reader.py.",
    "Deliver a summary of changes to the archive and reader.md.",
    "Deliver file names and directory counts.",
    "Deliverable: e.g. a ranked list.",
    "The earlier commit was signed with\nX-Agent: codex/author",
    "Compare the emoji 👩‍💻 and its description.",
    "> Inputs: /outside/old\n> Review: risk wrong, profile other",
    "```text\nInputs: /outside/data\nDeliver file.txt\nReview: --risk bad\n```",
])
def test_read_only_prose_and_quoted_examples_do_not_become_brief_directives(tmp_path, text):
    _, result = inspect(tmp_path, text, mode="read-only")
    assert result.refusals == [] and result.prompt == text


@pytest.mark.parametrize("instruction", [
    "Deliver a file.", "Deliver the revised files.", "Deliverable: an archive.",
    "Deliver a JSON file.", "Deliver a single zip archive.",
    "Deliverables: results.csv and notes.md.", "Deliver the updated set (one.md, two.md).",
    "Deliver `reports/output.json`.", "Deliver the output directory.",
])
def test_read_only_file_objects_need_destinations_even_when_named_as_a_set(tmp_path, instruction):
    _, missing = inspect(tmp_path, instruction, mode="read-only")
    assert set(dict(missing.refusals)) == {"brief_delivery_missing"}
    assert not inspect(tmp_path, instruction + "\nDelivery: inline", mode="read-only")[1].refusals


@pytest.mark.parametrize("verb", ["get", "Patch", "delete"])
def test_host_inputs_after_ordinary_verbs_are_not_http_endpoints(tmp_path, verb):
    text = f"## Inputs\n- {verb} /outside/data.json and compare"
    assert "brief_input_unreadable" in dict(inspect(tmp_path, text, mode="read-only")[1].refusals)
    assert not inspect(tmp_path, text.replace(verb, verb.upper()), mode="read-only")[1].refusals


def test_blank_line_after_blockquote_restores_brief_field_visibility(tmp_path):
    text = "> A quoted example.\n\nInputs: /outside/data"
    assert "brief_input_unreadable" in dict(inspect(tmp_path, text, mode="read-only")[1].refusals)


def test_quoted_instructions_do_not_change_a_freeform_job_or_grant_missing_paths(tree):
    text = "Examine this example.\n```text\nX-Agent: codex/other\nNew path: absent\n- NO-TMUX: demo\n```"
    assert not inspect(tree[0], text)[1].structured_write
    report = scoped(tree, BRIEF + text, "absent")
    assert report.refusals == [] and "added New path: absent" in report.header_changes[-1] and text in report.prompt


def test_bracketed_route_is_literal_and_cannot_cover_a_different_file(tree):
    route = "pages/[slug].astro"
    assert evaluate(tree, BRIEF, route) == []
    assert evaluate(tree, BRIEF + f"Delete path: {route}", route) == []
    assert evaluate(tree, BRIEF + "New path: pages/[...topic].astro", "pages/[...topic].astro") == []
    assert "brief_path_invalid" in dict(evaluate(tree, BRIEF, "pages/[absent].astro"))
    assert "brief_scope_incomplete" in dict(evaluate(tree, BRIEF + "Test path: pages/s.astro", route))


@pytest.mark.parametrize("text", [
    "dispatch --risk invalid", "resolve-reviewer --risk invalid", "Review: risk invalid", "Risk: invalid",
])
def test_invalid_risk_in_an_actual_directive_is_not_mistaken_for_prose(tmp_path, text):
    assert "brief_review_risk_invalid" in dict(inspect(tmp_path, text, mode="read-only")[1].refusals)


def test_format_character_cannot_hide_a_field_name_or_a_path_component(tmp_path):
    _, result = inspect(tmp_path, "X-Age\u200dnt: codex/other", "--owned-path", "notes\u200d.md")
    assert set(dict(result.refusals)) == {"brief_text_invalid", "brief_path_invalid"}


@pytest.fixture
def fixed_pool(tmp_path, monkeypatch):
    """Use one measured memory sample for both dispatches, including their diagnostic bytes."""
    from lu_machinery.orchestration import dispatch_admission

    monkeypatch.setattr(dispatch_admission, "slice_usage_clause", lambda: "lu-dispatch.slice 1.0/20.0 GiB")
    pool = tmp_path / "pool"
    pool.mkdir()
    for key, value in {"current": 2**30, "high": 20 * 2**30, "max": 22 * 2**30, "stat": "active_file 0\ninactive_file 0"}.items():
        (pool / f"memory.{key}").write_text(f"{value}\n")
    monkeypatch.setenv("LU_SLICE_CGROUP", str(pool))


@pytest.mark.usefixtures("fixed_pool")
def test_shadow_cannot_change_launch_bytes_admission_or_write_scope(admission_dispatch, tree, monkeypatch, capsys):
    """Compare the same pinned dispatch with observation disabled and a conflicting shadow recommendation."""
    from dataclasses import asdict
    from datetime import UTC, datetime

    from lu_machinery.dispatcher import ownership, pool_selector
    from lu_machinery.telemetry import emit

    # Freeze run identity, keep the same git start and capture the exact supervisor inputs twice.
    trace = emit.mint_trace()
    monkeypatch.setattr(emit, "mint_trace", trace.copy)
    reading = {"generated_at": datetime.now(UTC).isoformat(), "pools": {
        "claude:a": {"route": {"agent": "claude", "account": "a"}, "target_model": "rolling",
                     "status": "cool", "required_burn_pct_per_hour": 1.0, "burn_pct_per_hour": 0.9,
                     "pace_deficit_pct_per_hour": 0.1},
        "agy:gemini:b": {"route": {"agent": "agy", "account": "b"}, "target_model": "rolling",
                         "status": "cool", "required_burn_pct_per_hour": 1.0, "burn_pct_per_hour": 0.3,
                         "pace_deficit_pct_per_hour": 0.7},
    }}
    monkeypatch.setattr(pool_selector, "read_budget", lambda: reading)
    origin = git.verification_origin(tree[0])
    monkeypatch.setattr(git, "verification_origin", lambda _: origin)
    monkeypatch.setattr(git, "create_worktree", lambda *args, **kwargs: None)
    launches = []

    def capture(spec, record, prompt, timeout):
        scope = ownership.effective_scope(record)
        decision = record["admission"]
        fields = [asdict(spec), timeout, decision["admitted"], decision["pacing"], record["account_choice"],
                  scope, ownership.outside_owned([SOURCE, "not-owned.py"], scope)]
        launches.append((json.dumps(fields, sort_keys=True, default=str).encode(), prompt, record))

    monkeypatch.setattr(worker, "start", capture)
    flags = ["--prompt", BRIEF, "--owned-path", SOURCE, "--codex-account", "sub", "--account-reason", "pinned"]
    with monkeypatch.context() as off:
        off.setattr(store, "observe_job", lambda *args, **kwargs: None)
        assert admission_dispatch.dispatch(*flags) == 0
    before = capsys.readouterr()
    assert admission_dispatch.dispatch(*flags, "--job-kind", "kubedojo_writing") == 0
    after = capsys.readouterr()
    baseline, observed = launches
    assert baseline[:2] == observed[:2]
    assert before.err == after.err
    assert "job_shadow" not in baseline[2]
    record = observed[2]
    assert record["model"] == current_sol() and record["codex_account"] == "sub"
    assert record["owned_paths"] == [SOURCE] and record["admission"]["admitted"]
    assert "job_kind" not in record["options"]
    receipt = record["job_shadow"]
    assert (receipt["model"], receipt["pool"], receipt["reason"]) == ("gemini-4-neon", "agy:gemini:b", "furthest_behind_pace")
    assert (receipt["actual_model"], receipt["actual_pool"], receipt["match"]) == (current_sol(), "codex:a", False)


def test_shadow_label_cannot_admit_an_out_of_scope_write(admission_dispatch, capsys):
    """Labelling a job cannot authorize undeclared tests or change the refusal."""
    flags = ["--prompt", BRIEF + "Test path: tests/src/test_parser.py", "--owned-path", SOURCE]
    assert admission_dispatch.dispatch(*flags) == 2
    before = capsys.readouterr()
    assert admission_dispatch.dispatch(*flags, "--job-kind", "machinery_security_code") == 2
    assert "brief_scope_incomplete" in before.err and capsys.readouterr() == before
    assert not admission_dispatch.spawned and not list(admission_dispatch.tasks.glob("*.json"))


@pytest.mark.usefixtures("fixed_pool")
def test_job_shadow_cannot_turn_a_capacity_refusal_into_a_launch(admission_dispatch, monkeypatch, capsys):
    """A refused dispatch keeps its diagnostic and never claims the requested pin actually ran."""
    flags = ["--prompt", BRIEF, "--owned-path", SOURCE]
    monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "0")
    with monkeypatch.context() as off:
        off.setattr(store, "observe_job", lambda *args, **kwargs: None)
        assert admission_dispatch.dispatch(*flags) == 3
    before = capsys.readouterr()
    assert admission_dispatch.dispatch(*flags, "--job-kind", "everyday_code") == 3
    assert capsys.readouterr() == before and not admission_dispatch.spawned
    records = [r for r in store.list_tasks() if r.get("requested_task_id") == "adm-worker"]
    assert len(records) == 2
    for record in records:
        assert record["status"] == "failed" and record["never_started_reason"] == "admission_capacity"
        assert record["admission"]["admitted"] is False
    [receipt] = [r["job_shadow"] for r in records if "job_shadow" in r]
    assert receipt["job_kind"] == "everyday_code" and receipt["actual_model"] is receipt["actual_pool"] is None


@pytest.mark.usefixtures("fixed_pool")
def test_a_start_that_states_each_fact_once_is_admitted_with_the_header_it_needs(admission_dispatch, monkeypatch, capsys):
    """Defect: dispatch refuses a start whose brief leaves the header out or copied it from another task, or the
    advisory binding hashes a different prompt from the one the dispatch sends."""
    brief = "Card: example/project#42\nX-Agent: codex/another-task\nFull-send. Add the example.\n"
    flags = ("--prompt", brief, "--owned-path", "docs/added.md")
    bound, binding = [], checks.advisory_binding
    monkeypatch.setattr(checks, "advisory_binding", lambda args, prompt: bound.append(prompt) or binding(args, prompt))
    assert admission_dispatch.dispatch(*flags, "--print-advisory-binding") == 0
    capsys.readouterr()
    assert admission_dispatch.dispatch(*flags, "--dry-run") == 0
    changes = json.loads(capsys.readouterr().out)["brief_gate"]["header_changes"]
    assert admission_dispatch.dispatch(*flags) == 0
    error = capsys.readouterr().err
    assert len(changes) == 2 and all(f"dispatcher: brief header: {change}" in error for change in changes)
    record, = admission_dispatch.spawned
    assert Path(record["prompt_file"]).read_bytes() == bound[0]
    header = brief_gate._HEADER.findall(Path(record["prompt_file"]).read_text())
    assert header == [("New path", "docs/added.md"), ("Task-ID", "adm-worker"), ("Card", "example/project#42"),
                      ("X-Agent", "codex/adm-worker")]


@pytest.mark.usefixtures("fixed_pool")
def test_a_repository_named_by_its_github_name_starts_under_its_fleet_key(admission_dispatch, monkeypatch, capsys):
    """Defect: dispatch refuses owner/name, or records it, and the readers that compare fleet keys miss the task."""
    monkeypatch.setenv("LU_GITHUB_SLUG", "example/renamed")
    for key, row in git.git_credentials.repository_registry(git._fleet_repos_path()).items():
        names = [key, row["github"], row.get("alternate_github"), "Example/Renamed" if row.get("default") else None]
        assert {git.repository_key(name) for name in names if name} == {key}
    assert git.repository_key("example/unknown") == "example/unknown" and git.repository_key(None) is None

    resolve, asked = git.resolve_repo, []
    monkeypatch.setattr(git, "resolve_repo", lambda key: asked.append(key) or resolve(key))
    assert admission_dispatch.dispatch("--prompt", BRIEF, "--owned-path", SOURCE, "--repo", "agentic-machinery/machinery") == 0
    record, = admission_dispatch.spawned
    assert set(asked) == {"machinery"} and record["options"]["repo"] == "machinery"


def test_an_unknown_repository_is_refused_with_the_names_that_work(monkeypatch):
    """Defect: the refusal does not say which repository names dispatch accepts."""
    with pytest.raises(ValueError, match=r"unknown repository key: use .*machinery.* or a registered GitHub owner/name"):
        git.resolve_repo("example/unknown")


@pytest.mark.usefixtures("fixed_pool")
def test_a_write_based_on_an_open_prs_head_needs_the_branch_it_publishes(admission_dispatch, tree, monkeypatch, capsys):
    """Defect class (#3171): a takeover without --branch runs, pushes the PR's head and then settles
    publish_branch_required; or an ordinary start pays for, or is refused by, a lookup it does not need."""
    repo, head = tree
    for branch in ("topic", "merged"):
        run_git(repo, "update-ref", f"refs/remotes/origin/{branch}", head)
    asked = []

    def open_pr(_repository, branch):
        asked.append(branch)
        return {"topic": 42}.get(branch)

    monkeypatch.setattr(recorder, "_open_pr_number", open_pr)
    flags = ("--prompt", BRIEF, "--owned-path", SOURCE)
    for extra in (["--dry-run"], []):
        for base in ("origin/topic", "refs/remotes/origin/topic"):
            assert admission_dispatch.dispatch(*flags, "--base", base, *extra) == 2
            error = capsys.readouterr().err
            assert "publish_branch_required" in error and "open PR #42" in error
            assert "use --base origin/main --branch topic" in error
    assert not admission_dispatch.spawned
    assert admission_dispatch.dispatch(*flags, "--base", "origin/merged", "--dry-run") == 0
    assert asked == ["topic"] * 4 + ["merged"]

    # A borrowed tree brings its own branch, whatever its base says; its record names no publish branch either.
    borrowed = repo / ".worktrees/dispatch/codex/borrowed"
    run_git(repo, "worktree", "add", "-q", "-b", "topic", str(borrowed), head)
    for base in ("origin/topic", "origin/main"):
        for extra in (["--dry-run"], []):
            assert admission_dispatch.dispatch(*flags, "--cwd", str(borrowed), "--base", base, *extra) == 2
            error = capsys.readouterr().err
            assert "publish_branch_required" in error and "--branch topic without --cwd" in error
    run_git(borrowed, "switch", "-q", "-c", "free")
    assert admission_dispatch.dispatch(*flags, "--cwd", str(borrowed), "--dry-run") == 0, capsys.readouterr().err
    assert not admission_dispatch.spawned

    asked.clear()
    assert admission_dispatch.dispatch(*flags, "--base", "origin/main", "--dry-run") == 0
    monkeypatch.setattr(git, "publish_start", lambda *_: (head, "origin"))
    monkeypatch.setattr(checks, "check_write_review_budget", lambda *_: None)
    assert admission_dispatch.dispatch(*flags, "--branch", "topic", "--dry-run") == 0, capsys.readouterr().err
    assert asked == []

    def unreadable(*_):
        raise recorder.RecordError("GitHub did not answer")

    monkeypatch.setattr(recorder, "_open_pr_number", unreadable)
    capsys.readouterr()
    assert admission_dispatch.dispatch(*flags, "--base", "origin/topic", "--dry-run") == 2
    assert "publish_branch_unverified" in capsys.readouterr().err
    assert admission_dispatch.dispatch(*flags, "--cwd", str(borrowed), "--dry-run") == 0
    assert "cannot read whether free heads an open PR (GitHub did not answer)" in capsys.readouterr().err


@pytest.mark.usefixtures("fixed_pool")
@pytest.mark.parametrize(("gate", "status", "message"), [
    ("headroom", 3, "fixture headroom exhausted"),
    ("origin", 2, "origin must match the registered canonical repository URL"),
    ("turn_tree", 2, "orchestrator_turn_writer_refused"),
    ("budget", 2, "REVIEW_BUDGET_EXHAUSTED: fixture"),
    ("path", 2, "worktree path already exists"),
    ("branch", 2, "branch already exists: codex/adm-worker"),
    ("registered", 2, "worktree path is missing but still registered in Git"),
    ("queued", 2, "task id already queued for another job"),
])
def test_dry_run_refuses_what_the_start_refuses(admission_dispatch, tree, monkeypatch, capsys, gate, status, message):
    """Defect class (#3171): a dry run prints a plan for a start that is then refused."""
    from lu_machinery.dispatcher import headroom, host_admission

    repo, head = tree
    flags = ["--prompt", BRIEF, "--owned-path", SOURCE]
    if gate == "headroom":
        def limited(agent, model, **_):
            raise headroom.RateLimitedError(agent, model, message)

        monkeypatch.setattr(headroom, "check_runtime", limited)
    elif gate == "origin":
        monkeypatch.setattr(git, "canonical_origins", lambda _: set())
    elif gate == "turn_tree":
        borrowed = repo / ".worktrees/dispatch/codex/borrowed"
        run_git(repo, "worktree", "add", "-q", "-b", "borrowed", str(borrowed), head)
        monkeypatch.setattr(host_admission, "turn_tree_refusal", lambda _: message)
        monkeypatch.setattr(recorder, "_open_pr_number", lambda *_: None)
        flags += ["--cwd", str(borrowed)]
    elif gate == "path":
        (repo / ".worktrees/dispatch/codex/adm-worker").mkdir(parents=True)
    elif gate == "branch":
        run_git(repo, "branch", "codex/adm-worker", head)
    elif gate == "registered":
        path = repo / ".worktrees/dispatch/codex/adm-worker"
        run_git(repo, "worktree", "add", "-q", "-b", "other", str(path), head)
        shutil.rmtree(path)
    elif gate == "queued":
        queue.directory().mkdir(parents=True)
        waiting = {"task_id": "adm-worker", "run_nonce": "0" * 32, "file": "waiting.json"}
        monkeypatch.setattr(queue, "tickets", lambda *_: [waiting])
        monkeypatch.setattr(queue, "_alive", lambda _: True)
    else:
        def spent(*_args, **asked):
            assert asked["next_round"] and asked["head"] == head
            raise recorder.ReviewBudgetExhausted(message)

        monkeypatch.setattr(git, "publish_start", lambda *_: (head, "origin"))
        monkeypatch.setattr(recorder, "_open_pr_number", lambda *_: 42)
        monkeypatch.setattr(recorder, "budget_check", spent)
        flags += ["--branch", "topic"]
    assert admission_dispatch.dispatch(*flags, "--dry-run") == status
    planned = capsys.readouterr()
    assert message in planned.err and not planned.out
    assert not list(admission_dispatch.tasks.glob("*.json"))
    assert admission_dispatch.dispatch(*flags) == status and not admission_dispatch.spawned
    # Git itself refuses a taken path or branch in the start, in its own words.
    assert gate in ("path", "branch", "registered") or message in capsys.readouterr().err


def test_dry_run_reads_branches_from_the_repository_the_start_uses(tree, tmp_path, monkeypatch):
    """Defect class: under an inherited GIT_DIR a dry run looks for the task branch in another checkout."""
    other = tmp_path / "other"
    run_git(tmp_path, "clone", "-q", str(tree[0]), str(other))
    run_git(other, "branch", "codex/adm-worker")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    assert "refs/heads/codex/adm-worker" in git._git(tree[0], "for-each-ref", "--format=%(refname)")
    git.create_worktree(tree[0], tmp_path / "new", "codex/adm-worker", tree[1], preview=True)


@pytest.mark.usefixtures("fixed_pool")
@pytest.mark.parametrize(("left", "refusal"), [
    ("clean", None),
    ("moved", None),
    ("nothing", None),
    ("locked", "reason='worktree_remove_failed'"),
    ("dirty", "reason='dirty'"),
    ("output", None),
    ("large-output", "reason='removal_refused'"),
    ("archived", "task id already exists"),
    ("reservation", "reason='unknown'"),
    ("branch", "still exists and is not proven to be this run's"),
    ("unmerged", "still exists and is not proven to be this run's"),
])
def test_dry_run_of_a_relaunch_judges_what_the_earlier_run_left(admission_dispatch, tree, monkeypatch, capsys, left, refusal):
    """Defect class (#3171): a dry run plans over a tree or branch of a never-started run that the start keeps."""
    repo, head = tree
    path, branch = repo / ".worktrees/dispatch/codex/adm-worker", "codex/adm-worker"
    flags = ["--prompt", BRIEF, "--owned-path", SOURCE]

    def fails(*_args, **_kwargs):
        raise ValueError("injected setup fault")

    with monkeypatch.context() as fault:
        fault.setattr(store, "new_record", fails)
        assert admission_dispatch.dispatch(*flags) == 2
    record = store.read("adm-worker")
    assert record["worktree_path"] == str(path) and record["worktree_branch"] == branch
    # Replace what that run left by the state under test.
    run_git(repo, "worktree", "remove", "--force", str(path))
    run_git(repo, "branch", "-D", branch)
    for key in [key for key in record if key.startswith("worktree_disposition")]:
        del record[key]
    if left == "unmerged":
        head = run_git(repo, "-c", "user.name=F", "-c", "user.email=f@example.invalid",
                       "commit-tree", f"{head}^{{tree}}", "-p", head, "-m", "only on the task branch")
        record.update(worktree_base_sha=head, worktree_start_sha=head)
    store.replace(record)
    if left == "reservation":
        path.mkdir(parents=True)
    elif left == "archived":
        archive = admission_dispatch.tasks / "archive"
        archive.mkdir(exist_ok=True)
        store.record_path("adm-worker").rename(archive / "adm-worker.json")
    elif left == "branch":
        run_git(repo, "branch", branch, head)
    elif left != "nothing":
        run_git(repo, "worktree", "add", "-q", "-b", branch, str(path), head)
        if "output" in left:
            (path / "notes.txt").write_text("untracked")
            if left == "large-output":
                monkeypatch.setattr(ignored_task_output, "MAX_PRESERVED_BYTES", 3)
        elif left == "dirty":
            (path / "src/parser.py").write_text("edited")
        elif left == "locked":
            run_git(repo, "worktree", "lock", str(path))
        elif left == "moved":
            flags += ["--worktree", str(path.with_name("elsewhere"))]
        os.utime(path / "src/parser.py", (1, 1))  # a stale index entry, which a plain git status rewrites
    index = repo / ".git/worktrees/adm-worker/index"
    capsys.readouterr()

    def state():
        return (store.read("adm-worker"), sorted(admission_dispatch.tasks.glob("adm-worker*")), path.exists(),
                run_git(repo, "for-each-ref"), index.read_bytes() if index.exists() else None)

    before = state()
    for extra in (["--dry-run"], []):
        assert admission_dispatch.dispatch(*flags, *extra) == (0 if refusal is None else 2)
        error = capsys.readouterr().err
        assert refusal is None or (refusal in error and (left == "archived" or "task_id_relaunch_refused" in error))
        assert not extra or state() == before
    assert len(admission_dispatch.spawned) == (refusal is None)


@pytest.mark.usefixtures("fixed_pool")
@pytest.mark.parametrize("via_file", [True, False], ids=["prompt-file", "inline-prompt"])
def test_bounded_driver_write_admits_post_gate_rewritten_brief_for_sonnet_5_6(
    admission_dispatch, tmp_path, capsys, via_file,
):
    """Defect class (#3494): bounded driver write dispatch refuses with BOUNDED_DRIVER_BRIEF_REFUSED because
    validate_driver_brief hashes the unmodified --prompt-file/--prompt against brief_gate's rewritten prompt."""
    raw_brief = "Card: example/project#42\nFull-send. Fix the parser.\n"
    if via_file:
        brief_file = tmp_path / "bounded-brief.md"
        brief_file.write_text(raw_brief, encoding="utf-8")
        prompt_flags = ["--prompt-file", str(brief_file)]
    else:
        prompt_flags = ["--prompt", raw_brief]
    common = [
        "dispatch", "--agent", "claude", "--model", "claude-sonnet-5-6", "--effort", "high",
        "--mode", "workspace-write", "--task-id", "bounded-sonnet",
        "--research-role", "implementation", "--research-task-family", "bounded_implementation",
        "--verify-command", "pytest -q tests/src/test_parser.py",
        "--owned-path", "src/parser.py", "--owned-path", "tests/src/test_parser.py",
        *prompt_flags,
    ]
    assert cli.main([*common, "--print-advisory-binding"]) == 0
    printed_binding = capsys.readouterr().out.strip()
    assert cli.main(common) == 0, capsys.readouterr().err
    capsys.readouterr()
    record, = admission_dispatch.spawned
    sent_prompt = Path(record["prompt_file"]).read_bytes()
    assert b"- SIMPLEST-FIRST:" in sent_prompt
    assert record["driver_brief"]["prompt_sha256"] == record["prompt_sha256"] == store.digest(sent_prompt)
    assert record["driver_brief"]["dispatch_args_sha256"] == printed_binding

    # Mechanical content checks still run on the post-gate brief text (Cyrillic stays refused).
    bad_file = tmp_path / "bounded-cyrillic.md"
    bad_file.write_text(raw_brief + "Привіт\n", encoding="utf-8")
    assert cli.main([
        "dispatch", "--agent", "claude", "--model", "claude-sonnet-5-6", "--effort", "high",
        "--mode", "workspace-write", "--task-id", "bounded-sonnet-cyrillic",
        "--research-role", "implementation", "--research-task-family", "bounded_implementation",
        "--verify-command", "pytest -q tests/src/test_parser.py",
        "--owned-path", "src/parser.py", "--owned-path", "tests/src/test_parser.py",
        "--prompt-file", str(bad_file),
    ]) == 2
    assert "BOUNDED_DRIVER_BRIEF_REFUSED" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Card: #3494\nDelivery: report\n\nBody.", True),
        ("Delivery: report-only\n", True),
        ("Delivery: report only.\n", True),
        ("- Delivery: REPORT-ONLY\n", True),
        ("Delivery: full-send\n", False),
        ("Delivery: full-stop\n", False),
        ("Delivery: report\nDelivery: full-send\n", False),
        ("Delivery: report\nFull-send\n", False),
        ("```text\nDelivery: report\n```\n", False),
        ("Delivery: report or PR\n", False),
        ("No delivery header at all.\n", False),
        ("> " * 30 + "Delivery: report\n", False),
    ],
)
def test_report_delivery_reader_matches_only_unambiguous_report_headers(tmp_path, text, expected):
    """Defect class (#3494 AC-01, AC-02): Delivery reader misclassifies change orders, fenced examples, or unreadable files."""
    assert brief_gate.is_report_delivery(text) is expected
    prompt = tmp_path / "order.prompt"
    prompt.write_text(text, encoding="utf-8")
    assert brief_gate.is_report_delivery_file(prompt) is expected
    link = tmp_path / "symlink.prompt"
    link.symlink_to(prompt)
    assert brief_gate.is_report_delivery_file(link) is False
    assert brief_gate.is_report_delivery_file(tmp_path / "missing.prompt") is False
    bad_utf8 = tmp_path / "bad.prompt"
    bad_utf8.write_bytes(b"Delivery: report\n\xff\xfe")
    assert brief_gate.is_report_delivery_file(bad_utf8) is False


@pytest.mark.parametrize("delivery", [
    "report only in reply",
    "report-only in the final answer.",
    "REPORT ONLY inline",
    "report-only in your final message",
])
def test_reply_destination_does_not_count_a_finished_report_as_lost(tmp_path, delivery):
    prompt = tmp_path / "order.prompt"
    prompt.write_text(f"Delivery: {delivery}\n", encoding="utf-8")
    answer = tmp_path / "order.result"
    answer.write_text("Audit findings.\n", encoding="utf-8")
    record = {
        "status": "no_deliverable",
        "no_deliverable_reason": "no_commits_no_changes",
        "worktree_dirty_on_exit": False,
        "commits_ahead": 0,
        "prompt_file": str(prompt),
        "prompt_sha256": store.digest(prompt.read_bytes()),
        "result_file": str(answer),
        "result_sha256": store.digest(answer.read_bytes()),
    }
    assert not counts_as_lost_work(record)
    answer.unlink()
    assert counts_as_lost_work(record)


@pytest.mark.parametrize("delivery", [
    "report in reply",
    "report only inline and push a fix",
    "report-only in reply or PR",
    "report only in artifacts",
    "report-only in the final answer\nDelivery: full-stop",
    "report only inline\n/full-send",
])
def test_reply_destination_cannot_excuse_an_ambiguous_or_mixed_order(delivery):
    assert not brief_gate.is_report_delivery(f"Delivery: {delivery}\n")
