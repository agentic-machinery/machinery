"""Dispatch refuses open task-card dependencies and lists owned-path overlap with live workers (#583)."""

import json

from lu_machinery.common import git_credentials
from lu_machinery.dispatcher import checks, git, store
from tests.dispatcher.test_core_admission import admission_dispatch  # noqa: F401
from tests.helpers.product_tree import configured_roots  # noqa: F401
from tests.test_fleet_repos import transferred_catalog

# The sandbox repository's GitHub field is a local remote path, so the card names fully qualified references.
OPEN, CLOSED = "example/phase#575", "example/phase#12"


def _github(states, monkeypatch, *, slug="example/phase"):
    """Answer the dispatcher's GitHub issue reads from ``states``; a missing issue raises like a refused read."""
    def gh(*args, **_kwargs):
        assert args[0] == "api" and args[1].startswith(f"repos/{slug}/issues/"), args
        number = int(args[1].rpartition("/")[2])
        if number not in states:
            raise git.GitHubRefused("GitHub admission refused the read")
        return json.dumps({"state": states[number]})

    monkeypatch.setattr(git, "_gh", gh)


def _card(tmp_path, *entries):
    path = tmp_path / "card.md"
    lines = "".join(f"- {entry}\n" for entry in entries)
    path.write_text(f"## Outcome\nShip it.\n\n## Dependencies\n{lines}\n## Terminal goal\nmerge\n", encoding="utf-8")
    return str(path)


def test_open_or_unparseable_dependency_is_refused_before_launch(admission_dispatch, tmp_path, monkeypatch, capsys):  # noqa: F811
    """Defect class: a dispatch whose card names an open dependency (or one the gate cannot read as a reference) is admitted."""
    _github({575: "open", 12: "closed"}, monkeypatch)
    card = _card(tmp_path, OPEN, CLOSED, "Follow-up for #12")
    assert admission_dispatch.dispatch("--task-card", card, "--dry-run") == 2
    error = capsys.readouterr().err
    assert "task_card_dependency_refused" in error
    assert f"{OPEN} (open)" in error and "Follow-up for #12 (unparseable)" in error and f"{CLOSED} (" not in error
    assert admission_dispatch.spawned == []


def test_override_admits_the_named_dependency_and_is_recorded(admission_dispatch, tmp_path, monkeypatch, capsys):  # noqa: F811
    """Defect class: the per-reference override admits the dispatch but the task record does not name it."""
    repo = transferred_catalog(monkeypatch)
    opened, closed = f"{repo.github}#575", f"{repo.github}#12"
    card = _card(tmp_path, opened, closed)
    monkeypatch.delenv(git_credentials.SELECTOR_ENV, raising=False)
    _github({575: "open", 12: "closed"}, monkeypatch, slug="neworg/repo")
    args = ("--task-card", card, "--allow-open-dependency", opened)
    assert admission_dispatch.dispatch(*args, "--dry-run") == 2
    assert f"{closed} (unreadable (FleetRepoError))" in capsys.readouterr().err

    monkeypatch.setattr(
        git_credentials, "load_selector",
        lambda **_kwargs: git_credentials.SelectorState({repo.key: "neworg/repo"}, "d" * 64),
    )
    assert admission_dispatch.dispatch(*args) == 0
    gate = store.read("adm-worker")["task_card"]
    assert gate["dependencies"] == [{"ref": opened, "state": "open"}, {"ref": closed, "state": "closed"}]
    assert gate["allowed_open_dependencies"] == [opened]


def test_github_read_failure_refuses_unless_that_reference_is_allowed(admission_dispatch, tmp_path, monkeypatch, capsys):  # noqa: F811
    """Defect class: a dependency whose state cannot be read is admitted (the gate fails open)."""
    _github({575: "closed"}, monkeypatch)
    card = _card(tmp_path, OPEN, CLOSED)
    assert admission_dispatch.dispatch("--task-card", card, "--dry-run") == 2
    assert f"{CLOSED} (unreadable (GitHubRefused))" in capsys.readouterr().err
    assert admission_dispatch.dispatch("--task-card", card, "--allow-open-dependency", CLOSED, "--dry-run") == 0


def test_overlap_by_directory_prefix_is_listed_and_refusable_and_a_pattern_path_never_refuses(admission_dispatch, monkeypatch, capsys):  # noqa: F811
    """Defect classes: a live writer owning the same path or a directory above or below is missed, or a non-overlap is
    listed; a glob owned path (either side) is silently dropped, or is guessed into an overlap that refuses."""
    def writer(task_id, owned, repo="public", status="running", mode="workspace-write"):
        return {"task_id": task_id, "status": status, "mode": mode, "repo": repo, "owned_paths": owned}

    live = [
        writer("dir-writer", ["docs/runbooks/"]),
        writer("child-writer", ["./docs/runbooks/sub/x.md"]),
        writer("live-reader", ["docs/runbooks"], mode="read-only"),
        writer("done-writer", ["docs/runbooks"], status="done"),
        writer("sibling-writer", ["docs/runbooks-old", "docs/runbooks/subway"]),
        writer("other-repo-writer", ["docs/runbooks"], repo="private"),
    ]
    monkeypatch.setattr(store, "list_tasks", lambda *_a, **_k: live)
    owned = ("--owned-path", "docs/runbooks/sub")
    overlap = "child-writer, dir-writer"
    assert admission_dispatch.dispatch(*owned, "--refuse-on-overlap", "--dry-run") == 2
    assert f"owned_path_overlap_refused: owned paths overlap live write tasks {overlap}" in capsys.readouterr().err
    assert admission_dispatch.dispatch(*owned, "--dry-run") == 0
    out = capsys.readouterr()
    assert json.loads(out.out)["owned_path_overlap"] == overlap.split(", ")
    assert f"overlap live write tasks: {overlap}" in out.err

    live[:] = [writer("pattern-writer", ["docs/runbooks/*.md"])]
    assert admission_dispatch.dispatch("--owned-path", "docs/runbooks/[a]x.md", "--refuse-on-overlap", "--dry-run") == 0
    out = capsys.readouterr()
    not_checked = ["adm-worker: docs/runbooks/[a]x.md", "pattern-writer: docs/runbooks/*.md"]
    assert json.loads(out.out)["owned_path_overlap"] == []
    assert json.loads(out.out)["owned_path_overlap_not_checked"] == not_checked
    assert f"overlap not checked (pattern): {'; '.join(not_checked)}" in out.err


def test_card_dependencies_accepts_none_plain_prose_and_refuses_issue_refs_in_none_prose(tmp_path):
    """Defect class: card_dependencies rejects 'None. <prose>' or silently ignores '#123' hidden in None prose (#2984 AC-01)."""
    for accepted in (
        "None",
        "None.",
        "None. Lands before or after other work (new file only).",
        "None; standalone change.",
        "None (new file only).",
        "None — no blockers.",
    ):
        card = _card(tmp_path, accepted)
        assert checks.card_dependencies(f"## Dependencies\n- {accepted}\n") == []
        assert checks.check_task_card(card, [], None)["dependencies"] == []

    for refused in (
        "None. Lands before #575 (new file only).",
        "None; wait for example/phase#575.",
        "None (#575).",
        "None. See https://github.com/example/phase/issues/575.",
        "None of the upstream blockers are closed.",
    ):
        card = _card(tmp_path, refused)
        assert checks.card_dependencies(f"## Dependencies\n- {refused}\n") == [refused]
        try:
            checks.check_task_card(card, [], None)
        except ValueError as exc:
            assert "task_card_dependency_refused" in str(exc) and "unparseable" in str(exc)
        else:
            raise AssertionError(f"expected refusal for {refused!r}")


def test_none_followed_by_plain_prose_in_dependencies_is_accepted_and_issue_refs_fail_closed(
    admission_dispatch, tmp_path, capsys,  # noqa: F811
):
    """Defect class: 'None. <prose>' is refused as unparseable, or 'None' prose hiding #123 is silently ignored (#2984 AC-01)."""
    for accepted in (
        "None. Lands before or after other work (new file only).",
        "None; standalone change.",
        "None (new file only).",
        "None — no blockers.",
    ):
        card = _card(tmp_path, accepted)
        assert admission_dispatch.dispatch("--task-card", card, "--dry-run") == 0
        plan = json.loads(capsys.readouterr().out)
        assert plan["task_card"]["dependencies"] == []

    for refused in (
        "None. Lands before #575 (new file only).",
        "None; wait for example/phase#575.",
        "None (#575).",
        "None. See https://github.com/example/phase/issues/575.",
        "None of the upstream blockers are closed.",
    ):
        card = _card(tmp_path, refused)
        assert admission_dispatch.dispatch("--task-card", card, "--dry-run") == 2
        err = capsys.readouterr().err
        assert "task_card_dependency_refused" in err and "unparseable" in err


def test_complete_card_replays_all_three_recorded_refusals_and_succeeds_first_try(
    admission_dispatch, tmp_path, capsys,  # noqa: F811
):
    """Defect class: starting a worker from a complete card still trips delivery, new-path, or None-prose refusals (#2984 AC-01)."""
    card = tmp_path / "card-2984.md"
    card.write_text(
        "## Outcome\nAdd first-try dispatch support.\n\n"
        "## In scope\nCreate `docs/first-try.md` (new file).\n\n"
        "## Dependencies\nNone. Lands before or after other work (new file only).\n\n"
        "## Terminal goal\nmerge\n",
        encoding="utf-8",
    )
    flags = ("--task-card", str(card), "--owned-path", "docs/first-try.md")
    assert admission_dispatch.dispatch(*flags, "--dry-run") == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["task_card"]["dependencies"] == []
    assert plan["brief_gate"]["derived"] == {
        "delivery": {"value": "full-send", "source": "task_card", "terminal_goal": "merge"},
        "new_paths": [{"path": "docs/first-try.md", "source": "task_card"}],
    }
