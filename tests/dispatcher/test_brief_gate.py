"""Admission at the submitted brief and the exact Git tree it will run on."""

import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from lu_machinery.config_layer import load_config_data
from lu_machinery.dispatcher import brief_gate, checks, cli, git, store, worker
from lu_machinery.review import record_cf_verdict as recorder
from tests.dispatcher.conftest import run_git
from tests.helpers import current_sol
from tests.helpers.product_tree import configured_roots  # noqa: F401

BRIEF = "Card: example/project#42\nX-Agent: codex/adm-worker\nFull-send. Fix the reader.\n"
SOURCE = "MANIFEST.in"
pytestmark = pytest.mark.usefixtures("configured_roots")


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


def evaluate(tree, text, *paths):
    repo, sha = tree
    args, report = inspect(repo, text, *(arg for path in paths for arg in ("--owned-path", path)))
    brief_gate.check_scope(report, args, repo, sha)
    return report.refusals


def test_missing_owned_path_at_exact_start_ignores_untracked_checkout_files(tree):
    (tree[0] / "missing.py").touch()
    assert [code for code, _ in evaluate(tree, BRIEF, "missing.py")] == ["brief_path_missing"]
    assert evaluate(tree, BRIEF + "New path: missing.py", "missing.py") == []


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
    _, result = inspect(tmp_path, line, "--owned-path", SOURCE)
    assert "brief_identity_mismatch" in dict(result.refusals)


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
    # This fixture is the main dispatcher even when pytest itself runs inside a placed or AGY worker.
    monkeypatch.delenv(worker.ownership.PLACED_WORKTREE_ENV, raising=False)
    monkeypatch.delenv("LU_AGY_REVIEW_BROKER", raising=False)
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
    text = "Card: #21\nX-Agent: codex/old\nReview: --risk normal --review-profile docs\nInput: old.inputs/file"
    assert admission_dispatch.dispatch("--prompt", text, "--owned-path", "missing", *(["--dry-run"] if dry else [])) == 2
    error = capsys.readouterr().err
    for code in ("brief_path_missing", "brief_delivery_missing", "brief_identity_mismatch",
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
    assert [code for code, _ in evaluate(tree, BRIEF + text, "absent")] == ["brief_path_missing"]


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


@pytest.mark.parametrize(("goal", "expected"), [
    ("merge", "full-send"),
    ("Merge.", "full-send"),
    ("- `merge`", "full-send"),
    ("pr", "full-stop"),
    ("ready", "full-stop"),
    ("full-stop", "full-stop"),
])
def test_delivery_derived_from_task_card_terminal_goal_and_recorded(
    admission_dispatch, tmp_path, capsys, goal, expected,
):
    """Defect class: structured write without Delivery: fails even when --task-card specifies ## Terminal goal (#2984 AC-01)."""
    card = tmp_path / "card.md"
    card.write_text(f"## Outcome\nShip it.\n\n## Dependencies\nNone.\n\n## Terminal goal\n{goal}\n", encoding="utf-8")
    brief = "Card: #2984\nX-Agent: codex/adm-worker\nFix the reader.\n"
    flags = ("--prompt", brief, "--owned-path", SOURCE, "--task-card", str(card))

    assert admission_dispatch.dispatch(*flags, "--dry-run") == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["brief_gate"]["derived"]["delivery"] == {
        "value": expected,
        "source": "task_card",
        "terminal_goal": goal.lstrip("- ").strip("`.").strip(),
    }

    assert admission_dispatch.dispatch(*flags) == 0
    err = capsys.readouterr().err
    assert f"derived from card/brief: delivery={expected}" in err
    record, = admission_dispatch.spawned
    assert record["brief_gate"]["derived"]["delivery"]["value"] == expected
    prompt = Path(record["prompt_file"]).read_text(encoding="utf-8")
    assert f"\nDelivery: {expected}\n" in prompt


@pytest.mark.parametrize("card_body", [
    None,
    "## Outcome\nShip it.\n\n## Dependencies\nNone.\n",
    "## Outcome\nShip it.\n\n## Dependencies\nNone.\n\n## Terminal goal\ndeploy\n",
    "## Outcome\nShip it.\n\n## Dependencies\nNone.\n\n## Terminal goal\ncertify\n",
    "## Outcome\nShip it.\n\n## Dependencies\nNone.\n\n## Terminal goal\ndecision-only\n",
    "## Outcome\nShip it.\n\n## Dependencies\nNone.\n\n## Terminal goal\nmerge\npr\n",
    "## Outcome\nShip it.\n\n## Dependencies\nNone.\n\n```markdown\n## Terminal goal\nmerge\n```\n",
])
def test_missing_delivery_without_valid_card_terminal_goal_stays_refused(
    admission_dispatch, tmp_path, capsys, card_body,
):
    """Defect class: missing Delivery: is admitted without a card or with an unrecognized/missing Terminal goal (#2984 AC-02)."""
    brief = "Card: #2984\nX-Agent: codex/adm-worker\nFix the reader.\n"
    flags = ["--prompt", brief, "--owned-path", SOURCE, "--dry-run"]
    if card_body is not None:
        card = tmp_path / "card.md"
        card.write_text(card_body, encoding="utf-8")
        flags.extend(["--task-card", str(card)])
    assert admission_dispatch.dispatch(*flags) == 2
    assert "brief_delivery_missing" in capsys.readouterr().err
    assert not admission_dispatch.spawned


@pytest.mark.parametrize(("source", "declaration"), [
    ("brief", "Create `docs/new-guide.md`."),
    ("brief", "New file: docs/new-guide.md"),
    ("brief", "- `docs/new-guide.md` (new file)"),
    ("brief", "## New files\n- `docs/new-guide.md`"),
    ("task_card", "## In scope\nAdd a new file `docs/new-guide.md`.\n"),
    ("task_card", "## Scope\n- `docs/new-guide.md` (new)\n"),
])
def test_absent_owned_path_named_as_new_in_card_or_brief_is_derived_and_recorded(
    admission_dispatch, tmp_path, capsys, source, declaration,
):
    """Defect class: absent owned path named as new in the card or brief still requires a redundant New path: header (#2984 AC-01)."""
    card = tmp_path / "card.md"
    card_extra = declaration if source == "task_card" else "## In scope\nUpdate docs.\n"
    card.write_text(
        f"## Outcome\nShip it.\n\n{card_extra}\n## Dependencies\nNone.\n\n## Terminal goal\nmerge\n",
        encoding="utf-8",
    )
    brief_extra = declaration if source == "brief" else "Implement the card."
    brief = f"Card: #2984\nX-Agent: codex/adm-worker\nDelivery: Full-send\n{brief_extra}\n"
    flags = ("--prompt", brief, "--owned-path", "docs/new-guide.md", "--task-card", str(card))

    assert admission_dispatch.dispatch(*flags, "--dry-run") == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["brief_gate"]["derived"]["new_paths"] == [{"path": "docs/new-guide.md", "source": source}]

    assert admission_dispatch.dispatch(*flags) == 0
    err = capsys.readouterr().err
    assert f"new_paths=[docs/new-guide.md ({source})]" in err
    record, = admission_dispatch.spawned
    assert record["brief_gate"]["derived"]["new_paths"] == [{"path": "docs/new-guide.md", "source": source}]


@pytest.mark.parametrize("prose", [
    "Edit `docs/new-guide.md` to fix a typo.",
    "Add error handling to `docs/new-guide.md`.",
    "Add `docs/new-guide.md` to the manifest.",
    "Add a test for `docs/new-guide.md`.",
    "Create a test for `docs/new-guide.md`.",
    "- `docs/new-guide.md` — new behavior for existing module",
    "Do not create `docs/new-guide.md`.",
    "Create `docs/new-guide.md`.\nDo not create `docs/new-guide.md`.",
    "## New files\n- `docs/new-guide.md`\n\n## Non-goals\n- Do not create `docs/new-guide.md`.",
    "## New files\n### Existing files\n- `docs/new-guide.md`",
    "## New files\nProse mentioning `docs/new-guide.md` without listing it.",
    "Create `other/docs/new-guide.md`.",
    "Create `docs/new-guide.md.bak`.",
    "## Non-goals\n- Create `docs/new-guide.md`.",
    "> Create `docs/new-guide.md`.",
    "```markdown\nCreate `docs/new-guide.md`.\n```",
])
def test_absent_owned_path_not_named_as_new_stays_refused(tree, prose):
    """Defect class: owned-path check weakens and admits an absent path merely mentioned, negated, or quoted (#2984)."""
    repo, sha = tree
    text = BRIEF + prose + "\n"
    args, report = inspect(repo, text, "--owned-path", "docs/new-guide.md")
    brief_gate.check_scope(report, args, repo, sha, card_text=prose)
    assert [code for code, _ in report.refusals] == ["brief_path_missing"]
    assert "new_paths" not in report.derived


@pytest.mark.parametrize(("declaration", "new_path"), [
    ("Edit absent/typo.py and create new file tests/real_new.py", "tests/real_new.py"),
    ("Edit `absent/typo.py` and create new file `docs/real-new.md`.", "docs/real-new.md"),
    ("Update `absent/typo.py` and add `docs/real-new.md` (new file).", "docs/real-new.md"),
    ("New file: `docs/real-new.md` (imports `absent/typo.py`).", "docs/real-new.md"),
    ("## New files\n- `docs/real-new.md` — replaces `absent/typo.py`", "docs/real-new.md"),
    ("New files:\n- `docs/real-new.md`\n  which replaces `absent/typo.py`", "docs/real-new.md"),
    ("## New files\nDo not confuse with `absent/typo.py`.\n- `docs/real-new.md`", "docs/real-new.md"),
])
def test_new_path_marker_on_another_path_cannot_approve_absent_typo_path(tree, declaration, new_path):
    """Defect class: new-file marker or list continuation bound to path B fails open and approves absent typo path A (#2984 F1)."""
    repo, sha = tree
    text = BRIEF + declaration + "\n"
    args, report = inspect(repo, text, "--owned-path", "absent/typo.py", "--owned-path", new_path)
    brief_gate.check_scope(report, args, repo, sha)
    assert report.derived["new_paths"] == [{"path": new_path, "source": "brief"}]
    assert report.refusals == [
        ("brief_path_missing", "absent/typo.py absent at start, declare New path if intentional")
    ]


def test_brief_negation_blocks_card_new_path_derivation(tree):
    """Defect class: brief explicitly negating creation of a path still derives it as new from the task card (#2984 F1)."""
    repo, sha = tree
    text = BRIEF + "Do not create `docs/new-guide.md`.\n"
    card = "## In scope\nCreate `docs/new-guide.md` (new file).\n"
    args, report = inspect(repo, text, "--owned-path", "docs/new-guide.md")
    brief_gate.check_scope(report, args, repo, sha, card_text=card)
    assert [code for code, _ in report.refusals] == ["brief_path_missing"]
    assert "new_paths" not in report.derived


def test_derived_new_test_path_still_enforces_test_manifest_ownership(tree):
    """Defect class: deriving a new test file bypasses the tests/machinery_tests.txt ownership check (#2984)."""
    repo, sha = tree
    path = "tests/src/test_derived.py"
    text = BRIEF + f"Create `{path}`.\n"
    args, report = inspect(repo, text, "--owned-path", path)
    brief_gate.check_scope(report, args, repo, sha)
    assert report.derived["new_paths"] == [{"path": path, "source": "brief"}]
    assert report.refusals == [("brief_scope_incomplete", "missing --owned-path tests/machinery_tests.txt")]
