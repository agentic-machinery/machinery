"""Dispatch refuses open task-card dependencies and lists owned-path overlap with live workers (#583)."""

import json

import pytest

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
        "None - no blockers.",
    ):
        card = _card(tmp_path, accepted)
        assert checks.card_dependencies(f"## Dependencies\n- {accepted}\n") == []
        assert checks.check_task_card(card, [], None)["dependencies"] == []

    for refused in (
        "None. Lands before #575 (new file only).",
        "None; wait for example/phase#575.",
        "None (#575).",
        "None. See https://github.com/example/phase/issues/575.",
        "None. Lands after https://github.com/example/phase/pull/575.",
        "None. Lands after example/phase/pull/575.",
        "None, but wait for PR 575.",
        "None. Waits for pull request 575.",
        "None (GH-575).",
        "None. Lands after [the parser work][dep].",
        "None. Lands after [dep].",
        "None. Lands after <a href='/example/phase/pull/x'>that</a>.",
        "None. Waits for issue number 575.",
        "None. Waits for www.example.com/tracker.",
        "None of the upstream blockers are closed.",
        "None except the parser work.",
        "None until the parser work lands.",
        "None, except the parser work.",
        "None: the parser work is still open.",
        "None needed for this change.",
    ):
        card = _card(tmp_path, refused)
        assert checks.card_dependencies(f"## Dependencies\n- {refused}\n") == [refused]
        with pytest.raises(ValueError, match=r"task_card_dependency_refused.*unparseable"):
            checks.check_task_card(card, [], None)


def test_none_followed_by_plain_prose_in_dependencies_is_accepted_and_issue_refs_fail_closed(
    admission_dispatch, tmp_path, capsys,  # noqa: F811
):
    """Defect class: CLI dispatch wiring rejects 'None. <prose>' or fails to refuse 'None' prose hiding #123 (#2984 AC-01)."""
    accepted_card = _card(tmp_path, "None. Lands before or after other work (new file only).")
    assert admission_dispatch.dispatch("--task-card", accepted_card, "--dry-run") == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["task_card"]["dependencies"] == []

    refused_card = _card(tmp_path, "None. Lands before #575 (new file only).")
    assert admission_dispatch.dispatch("--task-card", refused_card, "--dry-run") == 2
    err = capsys.readouterr().err
    assert "task_card_dependency_refused" in err and "unparseable" in err


def test_worklist_requires_an_open_issue_even_when_the_body_has_no_blockers(tmp_path, monkeypatch):
    """The issues endpoint can also return a PR, a closed issue or incomplete evidence."""
    body = "## Dependencies\nNone.\n"
    for issue in ({"state": "closed"}, {"state": "open", "pull_request": {}}, {}):
        monkeypatch.setattr(git, "_gh", lambda *_args, issue=issue: json.dumps({**issue, "body": body}))
        with pytest.raises(ValueError, match="task_card_unreadable"):
            checks.check_task_card(OPEN, [], None, require_open_issue=True)
    with pytest.raises(ValueError, match="requires a GitHub issue"):
        checks.check_task_card(_card(tmp_path, "None."), [], None, require_open_issue=True)


def test_busy_intake_checks_real_brief_scope_model_and_dependencies_without_launch(
    admission_dispatch, tmp_path, monkeypatch, capsys,  # noqa: F811
):
    """A full host cannot hide a bad future job, turn intake into a launch or relax ordinary admission."""
    from lu_machinery.dispatcher import cli
    from lu_machinery.fleet import account_watch as aw
    from tests.helpers import current_sol

    monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "0")
    brief = tmp_path / "brief.md"
    brief.write_bytes(b"Delivery: full-send\r\nUpdate the guide.\r\n")
    item = dict(item_id="job", repo="public", agent="codex", model=current_sol(), job_kind="everyday_code",
                mode="workspace-write", track="machinery", owned_paths=["docs/guide.md"], issue_ref=OPEN,
                owner_coordinator="claude-cto", max_duration_s=900, expires_at="2099-01-01T00:00:00Z",
                brief_path=str(brief), brief_sha256=store.digest(brief.read_bytes()))
    card = {"state": "open", "body": "## Dependencies\n- #12\n"}
    dependency = {"state": "closed"}
    monkeypatch.setattr(git, "_gh", lambda _, url: json.dumps(card if url.endswith("/575") else dependency))
    args = aw._build_dispatch_command(None, item, "preview", "python")[4:]
    assert cli.main(args[:-1]) == 3
    assert "live write workers" in capsys.readouterr().err
    assert cli.main([arg for arg in args if arg != "--dry-run"]) == 2
    assert "requires --dry-run" in capsys.readouterr().err
    assert cli.main([*args, "--codex-account", "sub"]) == 2
    assert "no overrides" in capsys.readouterr().err
    assert cli.main([*args, "--job-kind", "unknown"]) == 2
    assert "invalid_job_kind" in capsys.readouterr().err
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out) == {"worklist_brief_sha256": item["brief_sha256"],
                                                  "deferred_limits": ["write_workers"]}
    start = aw._build_dispatch_command("codex:a", item, "real-start", "python")[4:]
    for override in (["--allow-open-dependency", CLOSED], ["--dry-run"]):
        assert cli.main([*start, *override]) == 2
        assert "--worklist-start requires" in capsys.readouterr().err
    assert cli.main([arg for arg in start if arg != "--no-queue"]) == 2
    assert "--worklist-start requires" in capsys.readouterr().err
    assert cli.main(start) == 3
    assert capsys.readouterr().out.strip() == "worklist_refused real-start"
    dependency["state"] = "open"
    assert cli.main(start) == 2
    assert "task_card_dependency_refused" in capsys.readouterr().err
    assert cli.main(args) == 2
    assert "task_card_dependency_refused" in capsys.readouterr().err
    assert cli.main([*args, "--allow-open-dependency", CLOSED]) == 2
    dependency["state"] = "closed"
    card["state"] = "closed"
    assert cli.main(start) == 2
    assert "requires an open issue" in capsys.readouterr().err
    assert cli.main(args) == 2
    assert "requires an open issue" in capsys.readouterr().err
    card["state"] = "open"
    assert cli.main([*args, "--model", "not-a-catalog-model"]) == 2
    assert "invalid_agent_model" in capsys.readouterr().err
    assert cli.main([*args, "--owned-path", "../outside"]) == 2
    assert "invalid_owned_paths" in capsys.readouterr().err
    outside = b"Delivery: full-send\nTest path: tests/outside.py\n"
    brief.write_bytes(outside)
    assert cli.main([*args, "--brief-sha256", store.digest(outside)]) == 2
    assert "brief_scope_incomplete" in capsys.readouterr().err
    brief.write_bytes(b"Delivery: full-send\r\nUpdate the guide.\r\n")

    def dispatch(cmd):
        code = cli.main(cmd[4:])
        captured = capsys.readouterr()
        return code, captured.out or captured.err

    monkeypatch.setattr(aw, "_default_dispatch", dispatch)
    state = tmp_path / "state"
    stored = aw.enqueue_item(state, item)
    assert aw.load_queue(state) == [stored]
    brief.write_bytes(brief.read_bytes().replace(b"\r\n", b"\n"))
    for command in (args, aw._build_dispatch_command("codex:b", {**item, "mode": "read-only", "owned_paths": [],
                                                               "job_kind": "fact_gathering"}, "start", "python")[4:]):
        assert cli.main(command) == 2
        assert "brief_sha256_mismatch" in capsys.readouterr().err
    assert not admission_dispatch.spawned and not (admission_dispatch.box.tasks / "preview.json").exists()


def test_intake_never_masks_unknown_or_mixed_safety_failures(monkeypatch):
    """A transient limit beside a disk, telemetry or policy refusal must still block the dry run."""
    from lu_machinery.dispatcher import host_admission
    from lu_machinery.orchestration import dispatch_admission as admission

    for other in ("disk", "host_reading", "release_pause", "subscription", "other"):
        decision = admission.AdmissionDecision(
            mode="workspace-write", admitted=False, thresholds=admission.load_thresholds(), probe=admission.probe_host(),
            failures=(admission.LimitFailure("load", "busy"), admission.LimitFailure(other, "hard stop")),
        )
        monkeypatch.setattr(host_admission, "evaluate", lambda *_, result=decision, **_kw: result)
        with pytest.raises(host_admission.Refused, match="hard stop"):
            host_admission.check("workspace-write", dry_run=True, disk_guard=True, intake=True)


def test_busy_host_exception_cannot_authorize_a_real_launch(monkeypatch):
    from lu_machinery.dispatcher import host_admission
    from lu_machinery.orchestration import dispatch_admission as admission

    busy = admission.AdmissionDecision(
        mode="workspace-write", admitted=False, thresholds=admission.load_thresholds(), probe=admission.probe_host(),
        failures=(admission.LimitFailure("load", "busy"),),
    )
    monkeypatch.setattr(host_admission, "evaluate", lambda *_, **_kw: busy)
    with pytest.raises(host_admission.Refused, match="busy"):
        host_admission.check("workspace-write", dry_run=False, disk_guard=True, intake=True)


def test_worklist_rechecks_racing_writer_and_publishes_companions_in_hold(
    admission_dispatch, tmp_path, monkeypatch, capsys,  # noqa: F811
):
    """The first scan can be stale by reservation. A worktree in preparation already owns its generated files."""
    from lu_machinery.dispatcher import cli
    from lu_machinery.fleet import account_watch as aw
    from tests.helpers import current_sol

    brief = tmp_path / "work.md"
    brief.write_text("Delivery: full-send\nUpdate the components.\n")
    item = dict(repo="public", agent="codex", model=current_sol(), job_kind="everyday_code", mode="workspace-write",
                owned_paths=["site/src/components"], issue_ref=OPEN, max_duration_s=900, brief_path=str(brief),
                brief_sha256=store.digest(brief.read_bytes()))
    monkeypatch.setattr(git, "_gh", lambda *_: json.dumps({"state": "open", "body": "## Dependencies\nNone."}))
    args = aw._build_dispatch_command("codex:a", item, "race", "python")[4:]
    live = []
    scans = []

    def competing(*args, **kwargs):
        scans.append(1)
        if len(scans) == 2:
            live.append(dict(task_id="racing", repo="public", mode="workspace-write", status="spawning",
                             owned_paths=["docs/lesson-schema.yaml"]))
        return live

    list_records = store.list_tasks
    monkeypatch.setattr(store, "list_tasks", competing)
    assert cli.main(args) == 2
    output = capsys.readouterr()
    assert "owned_path_overlap_refused" in output.err and "worklist_refused race" in output.out
    assert not admission_dispatch.spawned and store.read("race", missing_ok=True) is None
    # A conflict visible at the first scan must leave durable evidence even if stdout is lost.
    args[args.index("race")] = "early"
    assert cli.main(args) == 2
    assert "owned_path_overlap_refused" in capsys.readouterr().err
    with monkeypatch.context() as real:
        real.setattr(store, "list_tasks", list_records)
        assert aw._launch_result({"task_id": "early", "dispatched_at": "2000-01-01"}, None, []) == "refused"
    live.clear()
    holds = []
    monkeypatch.setattr(cli, "_announce", lambda task, nonce: holds.append(store.read(task, nonce)))
    assert cli.main(args) == 0, capsys.readouterr().err
    [hold] = holds
    assert hold["repo"] == "public"
    assert hold["owned_paths"] == admission_dispatch.spawned[0]["owned_paths"] == [
        "site/src/components", "docs/lesson-schema.yaml"]
