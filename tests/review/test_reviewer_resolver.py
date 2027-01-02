"""Review rotation must stay bounded even when some publications never join."""

import json
import signal
import sys
from datetime import UTC, datetime

import pytest

from lu_machinery.review import reviewer_resolver


def test_unmatched_publications_do_not_force_decoding_unrelated_review_rows(tmp_path, monkeypatch):
    """Skip old UTC publications and substring matches without dropping in-window offset timestamps."""
    stats = tmp_path / "model-stats"
    stats.mkdir()
    now = datetime(2026, 1, 9, 0, 30, tzinfo=UTC)
    publication = {
        "schema": "review-publication.v1",
        "repository": "example/project",
        "head": "a" * 40,
        "pr": 1,
        "verdict": "APPROVED",
        "published_at": "2026-01-01T22:00:00-03:00",  # Jan 2 in UTC, inside the window
    }
    ids = [f"review-{i}" for i in range(500)]
    with (stats / "publications.jsonl").open("w", encoding="utf-8") as publications:
        for tid in ids:
            print(json.dumps(dict(publication, task_id=tid)), file=publications)
            print(json.dumps(dict(publication, task_id=tid + "-old", published_at="2026-01-01T22:00:00Z")), file=publications)
    row = {
        "schema": "model-stats-row.v1",
        "harness": "codex",
        "model": "model-a",
        "effort": "high",
        "role": "review",
        "class": "code/high",
        "status": "done",
        "repo": "project",
        "repository": publication["repository"],
        "tokens": {"fresh_input": 10, "cached_input": 0, "output": 5},
        "pr": 1,
        "pinned_head": publication["head"],
    }
    with (stats / "rows.jsonl").open("w", encoding="utf-8") as rows:
        # Nested keys and permitted JSON whitespace must not hide a matching top-level ID.
        print(json.dumps({"extra": {"task_id": "other"}, **row, "task_id": ids[0]}, separators=(",", "  :  ")), file=rows)
        for tid in ids:
            print(json.dumps(dict(row, task_id=tid + "-unpublished", sample=ids[0])), file=rows)

    reads = 0
    decode = reviewer_resolver._load_ledger_line

    def counted_read(line):
        nonlocal reads
        reads += 1
        return decode(line)

    monkeypatch.setattr(reviewer_resolver, "_load_ledger_line", counted_read)
    assert reviewer_resolver.read_recent_review_counts(tmp_path, window_days=7, now=now) == {"model-a": 1}
    assert reads == len(ids) + 1  # in-window publications and the single matching review


def test_resolve_reviewer_stops_on_stalled_routing_before_the_ledger_scan(tmp_path, monkeypatch, capsys):
    """The CLI must arm its deadline before routing, even if the snapshot never arrives."""
    from lu_machinery.fleet import credit_lane
    from lu_machinery.review import closeout_cli

    state = tmp_path / "state.json"
    monkeypatch.delenv("LU_PLACED_WORKTREE", raising=False)
    monkeypatch.setattr(sys, "argv", [
        "closeout_cli", "--state-file", str(state), "resolve-reviewer", "--author-model", "codex",
        "--owned-path", "example.py",
    ])
    original_handler = signal.getsignal(signal.SIGALRM)

    def stalled_routing(*, timeout):
        assert signal.getsignal(signal.SIGALRM) is not original_handler
        assert 0 < signal.getitimer(signal.ITIMER_REAL)[0] <= 30
        signal.raise_signal(signal.SIGALRM)

    monkeypatch.setattr(credit_lane, "read_routing_budget", stalled_routing)
    assert closeout_cli.main() == 1
    error = json.loads(capsys.readouterr().err)["error"]
    assert "timed out" in error and "retry" in error.lower()
    assert not state.exists()
    assert signal.getsignal(signal.SIGALRM) is original_handler


def test_standalone_placed_worker_keeps_relay_deadline_for_a_slow_authority_reply(tmp_path, monkeypatch):
    """The local selection alarm must not discard a valid reply still within the transport budget."""
    from lu_machinery.fleet_comms import peer_relay
    from lu_machinery.review import closeout_cli

    state = tmp_path / "state.json"
    state.write_text(json.dumps({
        "target": {
            "mode": "pr", "base_sha": "a" * 40, "head_sha": "b" * 40, "changed_paths": ["example.py"],
            "non_test_loc": 1, "clean_tree": True, "description": "example PR", "base_ref_name": "main",
        },
        "target_args": {"mode": "pr", "pr": 17},
    }), encoding="utf-8")
    monkeypatch.setenv("LU_PLACED_WORKTREE", str(tmp_path))
    monkeypatch.setattr(sys, "argv", [
        "closeout_cli", "--state-file", str(state), "resolve-reviewer", "--author-model", "codex",
        "--repository", "example/project",
    ])
    reply = {"selected": {"name": "authority-seat"}}
    original_handler = signal.getsignal(signal.SIGALRM)

    def slow_reply(verb, fields):
        # Deliver the local expiry event during the relay call without a wall-clock delay.
        if signal.getsignal(signal.SIGALRM) is not original_handler:
            signal.raise_signal(signal.SIGALRM)
        return 0, json.dumps(reply)

    monkeypatch.setattr(peer_relay, "review_call", slow_reply)
    assert closeout_cli.main() == 0
    assert json.loads(state.read_text(encoding="utf-8"))["resolved_reviewer"] == reply


def test_safety_refused_family_switches_to_another_family_and_refuses_in_one_line_when_none_free(monkeypatch):
    """Defect class (#3170 AC-02): after a provider safety filter refuses a PR, the resolver asks the same family
    again instead of switching families or refusing in one line when no other qualified family is free."""
    from lu_machinery.fleet.claude_account_lane import resolve_route_account

    account = resolve_route_account(None, strict=False)
    healthy = {
        "agents": {
            "codex": {"status": "healthy", "remaining_pct": 80, "health": {"formal_review_healthy": True}},
            "agy": {"status": "healthy", "remaining_pct": 80, "health": {"formal_review_healthy": True}},
            "gemini": {"status": "healthy", "remaining_pct": 80, "health": {"formal_review_healthy": True}},
            "claude": {"status": "healthy", "remaining_pct": 80, "health": {"formal_review_healthy": True}},
        }
    }
    monkeypatch.setattr(reviewer_resolver, "_agy_account_usable", lambda _candidate: True)
    # Anthropic authored the PR and OpenAI hit its safety filter -> Google is picked immediately.
    inputs = reviewer_resolver.ResolverInputs(
        author_model="claude-opus-5-6",
        review_profile="infra",
        risk="high",
        routing_snapshot=healthy,
        safety_refused_families=frozenset({"openai"}),
        claude_account=account,
        structural=True,
    )
    resolved = reviewer_resolver.resolve_reviewer(inputs, recent_review_counts={})
    assert resolved.selected is not None
    assert resolved.selected.family == "google"
    openai_rows = [row for row in resolved.trace if row.family == "openai"]
    assert openai_rows and all(
        row.status == "excluded" and "provider safety filter" in (row.reason or "") for row in openai_rows
    )

    # When Google is also unavailable, no other qualified family is free -> one-line refusal, never retries OpenAI.
    no_google = {
        "codex": "healthy",
        "agy": "unhealthy",
        "gemini": "unhealthy",
        "agy:gemini:b": "unhealthy",
        "claude": "healthy",
    }
    exhausted = reviewer_resolver.resolve_reviewer(
        reviewer_resolver.ResolverInputs(
            author_model="claude-opus-5-6",
            review_profile="infra",
            risk="high",
            routing_snapshot=no_google,
            safety_refused_families=frozenset({"openai"}),
            claude_account=account,
            structural=True,
        ),
        recent_review_counts={},
    )
    assert exhausted.selected is None
    assert exhausted.reason_code == reviewer_resolver.PROVIDER_SAFETY_REFUSAL_NO_ALTERNATE
    assert exhausted.fail_closed_reason is not None
    assert "\n" not in exhausted.fail_closed_reason
    assert "openai" in exhausted.fail_closed_reason


def test_packaged_review_selection_by_profile_risk_and_author(tmp_path, monkeypatch):
    """Catch seat or account drift, including a Google author getting Sol on code, or a critical language approval."""
    from itertools import product

    from lu_machinery.review.model_catalog import load_model_catalog
    from tests.claude_route_accounts import HOST_ACCOUNT

    monkeypatch.setenv("LU_CONFIG_DIR", str(tmp_path))
    defaults = load_model_catalog()["formal_cf_defaults"]
    # Structural outcomes (#4322), in author order Codex, Claude, AGY:
    # Neon reviews everyone except Google; Astra @ medium reviews Google code/infra; Opus 5.6 reviews Google Ukrainian.
    opus = defaults["claude"]["model_id"]
    neon = "gemini-4-neon-high"
    for profile, risk in product(("code", "infra", "ukrainian"), ("low", "medium", "high", "critical")):
        expected = (neon, neon, "openai_astra_reviewer")
        if profile == "ukrainian":
            expected = (None, None, None) if risk == "critical" else (neon, neon, opus)
        for author, name in zip(("codex", "claude", "agy"), expected, strict=True):
            result = reviewer_resolver.resolve_reviewer(reviewer_resolver.ResolverInputs(
                author_model=defaults[author]["model_id"], risk=risk, review_profile=profile,
                claude_account=HOST_ACCOUNT, structural=True,
            ), recent_review_counts={})
            assert result.resolved_risk == risk
            assert (result.selected.name if result.selected else None) == name, (profile, risk, author)


_EXAM_BASELINE = "scripts/quality/exam-version-literal-baseline.yaml"
_KUBEDOJO_REPO = "kube-dojo/kube-dojo.github.io"
_BASE_YAML = (
    "entries:\n"
    "  - src/content/docs/k8s/pods.md:12\n"
    "  - src/content/docs/k8s/services.md:18\n"
    "  - src/content/docs/k8s/ingress.md:24\n"
)


def _git(repo, *args: str) -> str:
    import subprocess

    proc = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, timeout=30)
    return proc.stdout.strip()


def _init_kubedojo_repo(tmp_path, name: str, *, base_yaml: bytes | None = None, repo_slug: str = _KUBEDOJO_REPO):
    root = tmp_path / name
    repo, origin, tasks = root / "repo", root / "origin.git", root / "tasks"
    repo.mkdir(parents=True)
    tasks.mkdir(parents=True)
    (tasks / "kd-writer-1.json").write_text(
        json.dumps({
            "task_id": "kd-writer-1",
            "agent": "agy",
            "model": "gemini-4-neon-high",
            "repository": repo_slug,
            "status": "done",
        }),
        encoding="utf-8",
    )
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test")
    lesson = repo / "src/content/docs/k8s/pods.md"
    lesson.parent.mkdir(parents=True, exist_ok=True)
    lesson.write_text("# Pods\nKubernetes 1.30\n", encoding="utf-8")
    if base_yaml is not None:
        baseline = repo / _EXAM_BASELINE
        baseline.parent.mkdir(parents=True, exist_ok=True)
        baseline.write_bytes(base_yaml)
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "clone", "-q", "--bare", str(repo), str(origin))
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "fetch", "-q", "origin")
    base_sha = _git(repo, "rev-parse", "HEAD")
    return repo, base_sha, tasks


def test_collect_branch_review_facts_verifies_exact_base_head_deletion_only_baseline(tmp_path, monkeypatch):
    """Defect class (#4300 follow-up): exact-base..head baseline proof accepting additions,
    replacements, net-shorter delete+add, reordering, duplication, line-ending mutations, file
    add/delete, mode/symlink changes, binary/non-UTF-8, ambiguous criss-cross merge-base,
    unavailable diff, reversed direction, standalone baseline, or non-KubeDojo repositories."""
    import os

    from lu_machinery.review import record_cf_verdict as recorder
    from tests.claude_route_accounts import HOST_ACCOUNT

    # 1. Positive: deletion-only baseline lines alongside a changed actual lesson page.
    repo, base_sha, tasks = _init_kubedojo_repo(tmp_path, "positive", base_yaml=_BASE_YAML.encode("utf-8"))
    (repo / "src/content/docs/k8s/pods.md").write_text("# Pods\nCurrent Kubernetes\n", encoding="utf-8")
    (repo / _EXAM_BASELINE).write_bytes(
        b"entries:\n  - src/content/docs/k8s/services.md:18\n  - src/content/docs/k8s/ingress.md:24\n"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "update lesson and prune baseline\n\nX-Agent: agy/kd-writer-1")
    head_sha = _git(repo, "rev-parse", "HEAD")

    facts = recorder.collect_branch_review_facts(
        repository=_KUBEDOJO_REPO, repo_root=repo, base_tip_sha=base_sha, head_sha=head_sha,
        task_root=tasks, authorship_exclude_sha=base_sha,
    )
    assert facts.exam_version_baseline_deletion_only is True
    inputs = facts.resolver_inputs(risk="medium", claude_account=HOST_ACCOUNT)
    assert reviewer_resolver.is_lesson_content_change(inputs, require_changed_paths=True) is True
    assert reviewer_resolver.same_model_lesson_red_team_allowed(inputs, require_changed_paths=True) is True

    # 1b. Positive: deleting trailing unterminated last line while keeping earlier LF lines intact.
    repo_nl, base_nl, tasks_nl = _init_kubedojo_repo(tmp_path, "pos-no-eol", base_yaml=b"entries:\n  - a\n  - b")
    (repo_nl / "src/content/docs/k8s/pods.md").write_text("# Pods\nUpdated\n", encoding="utf-8")
    (repo_nl / _EXAM_BASELINE).write_bytes(b"entries:\n  - a\n")
    _git(repo_nl, "add", ".")
    _git(repo_nl, "commit", "-q", "-m", "prune trailing line\n\nX-Agent: agy/kd-writer-1")
    facts_nl = recorder.collect_branch_review_facts(
        repository=_KUBEDOJO_REPO, repo_root=repo_nl, base_tip_sha=base_nl,
        head_sha=_git(repo_nl, "rev-parse", "HEAD"), task_root=tasks_nl, authorship_exclude_sha=base_nl,
    )
    assert facts_nl.exam_version_baseline_deletion_only is True

    # 2. Negative diff mutations (all paired with a real changed lesson page).
    mutations = {
        "addition": _BASE_YAML.encode("utf-8") + b"  - src/content/docs/k8s/new.md:9\n",
        "replacement": (
            b"entries:\n  - src/content/docs/k8s/pods.md:99\n"
            b"  - src/content/docs/k8s/services.md:18\n  - src/content/docs/k8s/ingress.md:24\n"
        ),
        "delete-two-add-one": b"entries:\n  - src/content/docs/k8s/injected.md:1\n",
        "delete-and-modify-ws": b"entries:\n  - src/content/docs/k8s/services.md:18 \n",
        "delete-and-reorder": (
            b"entries:\n  - src/content/docs/k8s/ingress.md:24\n  - src/content/docs/k8s/services.md:18\n"
        ),
        "delete-and-duplicate": (
            b"entries:\n  - src/content/docs/k8s/services.md:18\n  - src/content/docs/k8s/services.md:18\n"
        ),
        "crlf-mutation": b"entries:\r\n  - src/content/docs/k8s/services.md:18\r\n",
        "drop-trailing-lf": b"entries:\n  - src/content/docs/k8s/services.md:18",
        "binary-nul": b"entries:\n  - \x00src/content/docs/k8s/services.md:18\n",
        "invalid-utf8": b"entries:\n  - \xff\xfe\n",
    }
    for label, mutated_bytes in mutations.items():
        m_repo, m_base, m_tasks = _init_kubedojo_repo(tmp_path, f"mut-{label}", base_yaml=_BASE_YAML.encode("utf-8"))
        (m_repo / "src/content/docs/k8s/pods.md").write_text("# Pods\nUpdated\n", encoding="utf-8")
        (m_repo / _EXAM_BASELINE).write_bytes(mutated_bytes)
        _git(m_repo, "add", ".")
        _git(m_repo, "commit", "-q", "-m", f"{label}\n\nX-Agent: agy/kd-writer-1")
        m_facts = recorder.collect_branch_review_facts(
            repository=_KUBEDOJO_REPO, repo_root=m_repo, base_tip_sha=m_base,
            head_sha=_git(m_repo, "rev-parse", "HEAD"), task_root=m_tasks, authorship_exclude_sha=m_base,
        )
        assert m_facts.exam_version_baseline_deletion_only is False, label
        m_inputs = m_facts.resolver_inputs(risk="medium", claude_account=HOST_ACCOUNT)
        assert reviewer_resolver.same_model_lesson_red_team_allowed(m_inputs, require_changed_paths=True) is False, label
        assert reviewer_resolver.is_lesson_content_change(m_inputs, require_changed_paths=True) is False, label

    # 3. File added (not in base) and whole-file deleted (not in head).
    add_repo, add_base, add_tasks = _init_kubedojo_repo(tmp_path, "file-added", base_yaml=None)
    (add_repo / "src/content/docs/k8s/pods.md").write_text("# Pods\nUpdated\n", encoding="utf-8")
    (add_repo / _EXAM_BASELINE).parent.mkdir(parents=True, exist_ok=True)
    (add_repo / _EXAM_BASELINE).write_bytes(b"entries:\n")
    _git(add_repo, "add", ".")
    _git(add_repo, "commit", "-q", "-m", "add baseline\n\nX-Agent: agy/kd-writer-1")
    add_facts = recorder.collect_branch_review_facts(
        repository=_KUBEDOJO_REPO, repo_root=add_repo, base_tip_sha=add_base,
        head_sha=_git(add_repo, "rev-parse", "HEAD"), task_root=add_tasks, authorship_exclude_sha=add_base,
    )
    assert add_facts.exam_version_baseline_deletion_only is False

    del_repo, del_base, del_tasks = _init_kubedojo_repo(tmp_path, "file-deleted", base_yaml=_BASE_YAML.encode("utf-8"))
    (del_repo / "src/content/docs/k8s/pods.md").write_text("# Pods\nUpdated\n", encoding="utf-8")
    (del_repo / _EXAM_BASELINE).unlink()
    _git(del_repo, "add", "-A")
    _git(del_repo, "commit", "-q", "-m", "delete baseline\n\nX-Agent: agy/kd-writer-1")
    del_facts = recorder.collect_branch_review_facts(
        repository=_KUBEDOJO_REPO, repo_root=del_repo, base_tip_sha=del_base,
        head_sha=_git(del_repo, "rev-parse", "HEAD"), task_root=del_tasks, authorship_exclude_sha=del_base,
    )
    assert del_facts.exam_version_baseline_deletion_only is False

    # 4. Mode change (100644 -> 100755) and symlink typechange (100644 -> 120000).
    mode_repo, mode_base, mode_tasks = _init_kubedojo_repo(tmp_path, "mode-change", base_yaml=_BASE_YAML.encode("utf-8"))
    (mode_repo / "src/content/docs/k8s/pods.md").write_text("# Pods\nUpdated\n", encoding="utf-8")
    (mode_repo / _EXAM_BASELINE).write_bytes(b"entries:\n  - src/content/docs/k8s/services.md:18\n")
    _git(mode_repo, "add", ".")
    _git(mode_repo, "update-index", "--chmod=+x", _EXAM_BASELINE)
    _git(mode_repo, "commit", "-q", "-m", "chmod baseline\n\nX-Agent: agy/kd-writer-1")
    mode_facts = recorder.collect_branch_review_facts(
        repository=_KUBEDOJO_REPO, repo_root=mode_repo, base_tip_sha=mode_base,
        head_sha=_git(mode_repo, "rev-parse", "HEAD"), task_root=mode_tasks, authorship_exclude_sha=mode_base,
    )
    assert mode_facts.exam_version_baseline_deletion_only is False

    sym_repo, sym_base, sym_tasks = _init_kubedojo_repo(tmp_path, "symlink", base_yaml=_BASE_YAML.encode("utf-8"))
    (sym_repo / "src/content/docs/k8s/pods.md").write_text("# Pods\nUpdated\n", encoding="utf-8")
    (sym_repo / _EXAM_BASELINE).unlink()
    os.symlink("other.yaml", sym_repo / _EXAM_BASELINE)
    _git(sym_repo, "add", ".")
    _git(sym_repo, "commit", "-q", "-m", "symlink baseline\n\nX-Agent: agy/kd-writer-1")
    sym_facts = recorder.collect_branch_review_facts(
        repository=_KUBEDOJO_REPO, repo_root=sym_repo, base_tip_sha=sym_base,
        head_sha=_git(sym_repo, "rev-parse", "HEAD"), task_root=sym_tasks, authorship_exclude_sha=sym_base,
    )
    assert sym_facts.exam_version_baseline_deletion_only is False

    # 5. Criss-cross merge (two distinct merge-bases between authorship_exclude_sha and head_sha):
    # ambiguous diff fails closed even when one merge-base -> head looks deletion-only.
    cc_repo, cc_root, cc_tasks = _init_kubedojo_repo(tmp_path, "crisscross", base_yaml=_BASE_YAML.encode("utf-8"))
    _git(cc_repo, "checkout", "-q", "-b", "branch-a", cc_root)
    (cc_repo / "src/content/docs/k8s/a.md").write_text("# A\n", encoding="utf-8")
    _git(cc_repo, "add", ".")
    _git(cc_repo, "commit", "-q", "-m", "m1\n\nX-Agent: agy/kd-writer-1")
    m1 = _git(cc_repo, "rev-parse", "HEAD")

    _git(cc_repo, "checkout", "-q", "-b", "branch-b", cc_root)
    (cc_repo / "src/content/docs/k8s/b.md").write_text("# B\n", encoding="utf-8")
    _git(cc_repo, "add", ".")
    _git(cc_repo, "commit", "-q", "-m", "m2\n\nX-Agent: agy/kd-writer-1")
    m2 = _git(cc_repo, "rev-parse", "HEAD")

    _git(cc_repo, "checkout", "-q", "branch-a")
    _git(cc_repo, "merge", "-q", "--no-ff", m2, "-m", "merge m2 into a\n\nX-Agent: agy/kd-writer-1")
    main_tip = _git(cc_repo, "rev-parse", "HEAD")

    _git(cc_repo, "checkout", "-q", "branch-b")
    _git(cc_repo, "merge", "-q", "--no-ff", m1, "-m", "merge m1 into b\n\nX-Agent: agy/kd-writer-1")
    (cc_repo / "src/content/docs/k8s/pods.md").write_text("# Pods\nUpdated\n", encoding="utf-8")
    (cc_repo / _EXAM_BASELINE).write_bytes(b"entries:\n  - src/content/docs/k8s/services.md:18\n")
    _git(cc_repo, "add", ".")
    _git(cc_repo, "commit", "-q", "-m", "prune baseline\n\nX-Agent: agy/kd-writer-1")
    cc_head = _git(cc_repo, "rev-parse", "HEAD")
    assert len(_git(cc_repo, "merge-base", "--all", main_tip, cc_head).split()) == 2
    cc_facts = recorder.collect_branch_review_facts(
        repository=_KUBEDOJO_REPO, repo_root=cc_repo, base_tip_sha=m1, head_sha=cc_head,
        task_root=cc_tasks, authorship_exclude_sha=main_tip,
    )
    assert cc_facts.exam_version_baseline_deletion_only is False

    # 6. Unavailable diff (Git read failure during baseline verification) fails closed without crashing.
    real_facts_git = recorder._facts_git

    def fail_on_ls_tree(repo_root, args, **kwargs):
        if args and args[0] == "ls-tree":
            raise recorder.BranchFactsError(recorder.FACTS_SCOPE_UNKNOWN, "ls-tree unavailable")
        return real_facts_git(repo_root, args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(recorder, "_facts_git", fail_on_ls_tree)
        unavail_facts = recorder.collect_branch_review_facts(
            repository=_KUBEDOJO_REPO, repo_root=repo, base_tip_sha=base_sha, head_sha=head_sha,
            task_root=tasks, authorship_exclude_sha=base_sha,
        )
    assert unavail_facts.exam_version_baseline_deletion_only is False

    # 7. Reversed direction (base_tip_sha has addition, head_sha is ancestor) never qualifies.
    rev_repo, rev_base, rev_tasks = _init_kubedojo_repo(tmp_path, "reversed", base_yaml=_BASE_YAML.encode("utf-8"))
    (rev_repo / "src/content/docs/k8s/pods.md").write_text("# Pods\nUpdated\n", encoding="utf-8")
    (rev_repo / _EXAM_BASELINE).write_bytes(_BASE_YAML.encode("utf-8") + b"  - src/content/docs/k8s/added.md:1\n")
    _git(rev_repo, "add", ".")
    _git(rev_repo, "commit", "-q", "-m", "add line\n\nX-Agent: agy/kd-writer-1")
    added_tip = _git(rev_repo, "rev-parse", "HEAD")
    rev_facts = recorder.collect_branch_review_facts(
        repository=_KUBEDOJO_REPO, repo_root=rev_repo, base_tip_sha=added_tip, head_sha=rev_base, task_root=rev_tasks,
    )
    assert rev_facts.changed_paths == ()
    assert rev_facts.exam_version_baseline_deletion_only is False

    # 8. Standalone baseline (deletion-only, no lesson page) and non-KubeDojo repo fail closed.
    alone_repo, alone_base, alone_tasks = _init_kubedojo_repo(tmp_path, "standalone", base_yaml=_BASE_YAML.encode("utf-8"))
    (alone_repo / _EXAM_BASELINE).write_bytes(b"entries:\n  - src/content/docs/k8s/services.md:18\n")
    _git(alone_repo, "add", ".")
    _git(alone_repo, "commit", "-q", "-m", "baseline only\n\nX-Agent: agy/kd-writer-1")
    alone_facts = recorder.collect_branch_review_facts(
        repository=_KUBEDOJO_REPO, repo_root=alone_repo, base_tip_sha=alone_base,
        head_sha=_git(alone_repo, "rev-parse", "HEAD"), task_root=alone_tasks, authorship_exclude_sha=alone_base,
    )
    assert alone_facts.exam_version_baseline_deletion_only is True
    alone_inputs = alone_facts.resolver_inputs(risk="medium", claude_account=HOST_ACCOUNT)
    assert reviewer_resolver.is_lesson_content_change(alone_inputs, require_changed_paths=True) is False
    assert reviewer_resolver.same_model_lesson_red_team_allowed(alone_inputs, require_changed_paths=True) is False

    other_repo, other_base, other_tasks = _init_kubedojo_repo(
        tmp_path, "other-repo", base_yaml=_BASE_YAML.encode("utf-8"), repo_slug="agentic-machinery/machinery",
    )
    (other_repo / "src/content/docs/k8s/pods.md").write_text("# Pods\nUpdated\n", encoding="utf-8")
    (other_repo / _EXAM_BASELINE).write_bytes(b"entries:\n  - src/content/docs/k8s/services.md:18\n")
    _git(other_repo, "add", ".")
    _git(other_repo, "commit", "-q", "-m", "prune baseline in other repo\n\nX-Agent: agy/kd-writer-1")
    other_facts = recorder.collect_branch_review_facts(
        repository="agentic-machinery/machinery", repo_root=other_repo, base_tip_sha=other_base,
        head_sha=_git(other_repo, "rev-parse", "HEAD"), task_root=other_tasks, authorship_exclude_sha=other_base,
    )
    assert other_facts.exam_version_baseline_deletion_only is False


def test_dispatcher_checks_and_recorder_gate_exam_version_baseline_end_to_end(tmp_path, monkeypatch, synthetic_opsec):
    """Defect class (#4300 follow-up): dispatcher checks or verdict recorder admitting a non-qualifying
    exam-version-literal-baseline.yaml change (added/modified lines, baseline alone, self-reported
    owned_path, adjacent path), or refusing a qualifying deletion-only baseline with a changed lesson page."""
    import hashlib
    from types import SimpleNamespace

    from lu_machinery.dispatcher import checks, store
    from lu_machinery.dispatcher.store import RefusalError
    from lu_machinery.review import record_cf_verdict as recorder
    from tests.opsec_fixtures import synthetic_rules
    from tests.review.record_support import write_task

    (synthetic_opsec / "rules.json").write_text(json.dumps(synthetic_rules(
        rule="3-absolute-path", level=3, pattern=r"(?<![<\w:])/[A-Za-z][^\s`'\"<>),;\]}|*]*",
    )), encoding="utf-8")
    monkeypatch.setattr(recorder.GitHubAdapter, "identity", lambda self: "fleet")
    monkeypatch.setattr(recorder.GitHubAdapter, "comments", lambda self, _repo, _pr: [])
    monkeypatch.setattr(recorder.GitHubAdapter, "pr_file_rows", lambda self, _repo, _pr: [])

    def build_case(name: str, files: dict[str, bytes]):
        repo, base_sha, tasks = _init_kubedojo_repo(tmp_path, name, base_yaml=_BASE_YAML.encode("utf-8"))
        for rel, content in files.items():
            target = repo / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", f"{name}\n\nX-Agent: agy/kd-writer-1")
        head_sha = _git(repo, "rev-parse", "HEAD")
        return repo, base_sha, head_sha, tasks

    def make_args(*, agent="agy", model="gemini-4-neon-high", review_mode="red_team", owned_path=()):
        return SimpleNamespace(
            agent=agent,
            model=model,
            task_id="kd-reviewer-2",
            branch="agy/kd-lesson",
            pr=5208,
            risk="medium",
            review_profile="code",
            review_mode=review_mode,
            review_author_model="gemini-4-neon-high",
            require_review_verdict=True,
            language_lane=None,
            research_track=None,
            owned_path=list(owned_path),
            subject_seat=[],
            subject_family=[],
            required_capability=[],
            trial_role=None,
            review_attempt=None,
            claude_account=None,
        )

    def run_record(repo, base_sha, head_sha, tasks, sub: str):
        prompt = tmp_path / f"{sub}-prompt.md"
        prompt.write_text(f"Adversarial red-team review of {head_sha}\n", encoding="utf-8")
        reply = json.dumps({
            "schema_version": "code-review-findings.v1",
            "findings": [],
            "overall": {
                "correctness": "correct",
                "confidence": 0.9,
                "explanation": "Verified lesson and deletion-only baseline.",
                "review_complete": True,
            },
        })
        write_task(
            tasks,
            task_id="kd-reviewer-2",
            repository=_KUBEDOJO_REPO,
            agent="agy",
            model="gemini-4-neon-high",
            resolved_model="gemini-4-neon-high",
            status="done",
            review_mode="red_team",
            review_profile="code",
            review_risk="medium",
            review_author_model="gemini-4-neon-high",
            pinned_head=head_sha,
            worktree_base_sha=head_sha,
            review_branch="agy/kd-lesson",
            prompt_file=str(prompt),
            prompt_sha256=hashlib.sha256(prompt.read_bytes()).hexdigest(),
            reply=reply,
            claude_account="a",
            schema_version=2,
            pr=5208,
        )
        comments: list[dict] = []
        statuses: list[dict] = []
        with monkeypatch.context() as mp:
            mp.setattr(recorder, "default_branch_review_base", lambda _r, _h, fetch=True: (base_sha, base_sha))
            mp.setattr(recorder, "_review_repository_root", lambda _repo, _root: repo)
            mp.setattr(recorder, "_pr", lambda _r, _b, _n: {
                "number": 5208, "headRefOid": head_sha, "headRefName": "agy/kd-lesson",
                "createdAt": "2027-01-01T00:00:00Z", "state": "OPEN",
            })
            mp.setattr(recorder, "_run_json", lambda _cmd: {"headRefOid": head_sha})
            mp.setattr(recorder, "_pages", lambda _req: [{"sha": head_sha}])
            mp.setattr(recorder.GitHubAdapter, "comments", lambda self, _r, _n: list(comments))
            mp.setattr(recorder, "_post_verdict", lambda _r, _n, body, _login: (comments.append({"body": body}) or {"id": 1, "body": body}))
            mp.setattr(recorder, "post_commit_status", lambda **kw: statuses.append(kw))
            result = recorder.record(
                "kd-reviewer-2",
                pr_number=5208,
                task_root=tasks,
                lock_root=tmp_path / f"{sub}-locks",
                review_mode="red_team",
                red_team_prompt=prompt,
            )
        return result, comments, statuses

    kd_repo = {"key": "kube-dojo", "github": _KUBEDOJO_REPO}
    deleted_yaml = b"entries:\n  - src/content/docs/k8s/services.md:18\n"

    # Positive: changed actual lesson page + deletion-only baseline passes same-model red-team and Astra @ medium,
    # while #4322 AC-02 bars Sol on Google-authored English lessons.
    ok_repo, ok_base, ok_head, ok_tasks = build_case(
        "e2e-ok",
        {"src/content/docs/k8s/pods.md": b"# Pods\nUpdated\n", _EXAM_BASELINE: deleted_yaml},
    )
    monkeypatch.setattr(store, "tasks_dir", lambda: ok_tasks)
    monkeypatch.setattr(recorder, "default_branch_review_base", lambda _r, _h, fetch=True: (ok_base, ok_base))
    assert checks.check_branch_author_families(make_args(), ok_repo, kd_repo, ok_head, "gemini-4-neon-high") == "kd-writer-1"
    with pytest.raises(RefusalError, match="not a catalog review candidate"):
        checks.check_branch_author_families(
            make_args(agent="codex", model="gpt-6.2-sol", review_mode="cross_family"),
            ok_repo, kd_repo, ok_head, "gpt-6.2-sol",
        )
    astra_args = make_args(agent="codex", model="gpt-6.3-astra", review_mode="cross_family")
    astra_args.effort = "medium"
    assert checks.check_branch_author_families(
        astra_args, ok_repo, kd_repo, ok_head, "gpt-6.3-astra",
    ) == "kd-writer-1"
    result, comments, statuses = run_record(ok_repo, ok_base, ok_head, ok_tasks, "e2e-ok")
    assert result["verdict"] == "APPROVED"
    assert result["review_mode"] == "red_team"
    assert result["same_model"] is True
    assert len(comments) == 1 and len(statuses) == 1

    # Negative cases: addition, replacement, standalone baseline (even with self-reported owned_path), adjacent path.
    neg_cases = [
        ("e2e-add", {"src/content/docs/k8s/pods.md": b"# Pods\nUpdated\n", _EXAM_BASELINE: _BASE_YAML.encode("utf-8") + b"  - extra\n"}, ()),
        ("e2e-replace", {"src/content/docs/k8s/pods.md": b"# Pods\nUpdated\n", _EXAM_BASELINE: b"entries:\n  - modified\n"}, ()),
        ("e2e-standalone", {_EXAM_BASELINE: deleted_yaml}, ("src/content/docs/k8s/pods.md",)),
        ("e2e-adjacent", {"src/content/docs/k8s/pods.md": b"# Pods\nUpdated\n", "scripts/quality/exam-version-literal-baseline.yml": deleted_yaml}, ()),
    ]
    for label, files, owned in neg_cases:
        n_repo, n_base, n_head, n_tasks = build_case(label, files)
        monkeypatch.setattr(store, "tasks_dir", lambda _t=n_tasks: _t)
        monkeypatch.setattr(recorder, "default_branch_review_base", lambda _r, _h, fetch=True, _b=n_base: (_b, _b))
        with pytest.raises(RefusalError, match="reviewer model equals a branch author model"):
            checks.check_branch_author_families(
                make_args(owned_path=owned), n_repo, kd_repo, n_head, "gemini-4-neon-high",
            )
        # Sol is never a catalog review candidate (#4322); Opus cross-family stays admitted.
        with pytest.raises(RefusalError, match="not a catalog review candidate"):
            checks.check_branch_author_families(
                make_args(agent="codex", model="gpt-6.2-sol", review_mode="cross_family", owned_path=owned),
                n_repo, kd_repo, n_head, "gpt-6.2-sol",
            )
        assert checks.check_branch_author_families(
            make_args(agent="claude", model="claude-opus-5-6", review_mode="cross_family", owned_path=owned),
            n_repo, kd_repo, n_head, "claude-opus-5-6",
        ) == "kd-writer-1"
        with pytest.raises(recorder.RecordError, match="reviewer model equals a branch author model"):
            run_record(n_repo, n_base, n_head, n_tasks, label)

    # Sol is refused on a lesson-only PR too (#4322).
    lesson_only_repo, lo_base, lo_head, lo_tasks = build_case(
        "e2e-lesson-only", {"src/content/docs/k8s/pods.md": b"# Pods\nUpdated\n"},
    )
    monkeypatch.setattr(store, "tasks_dir", lambda: lo_tasks)
    monkeypatch.setattr(recorder, "default_branch_review_base", lambda _r, _h, fetch=True: (lo_base, lo_base))
    with pytest.raises(RefusalError, match="not a catalog review candidate"):
        checks.check_branch_author_families(
            make_args(agent="codex", model="gpt-6.2-sol", review_mode="cross_family", owned_path=(_EXAM_BASELINE,)),
            lesson_only_repo, kd_repo, lo_head, "gpt-6.2-sol",
        )

    # Regression (F1): caller-declared --owned-path under UKRAINIAN_CONTENT_PATHS must never
    # switch off C-10093 on a Google-authored code PR (with or without --require-review-verdict).
    for slug_label, repo_meta in (
        ("kd-code-uk-owned", kd_repo),
        ("mach-code-uk-owned", {"key": "machinery", "github": "agentic-machinery/machinery"}),
    ):
        c_repo, c_base, c_tasks = _init_kubedojo_repo(
            tmp_path, slug_label, base_yaml=_BASE_YAML.encode("utf-8"), repo_slug=repo_meta["github"],
        )
        code_file = c_repo / "scripts/tool.py"
        code_file.parent.mkdir(parents=True, exist_ok=True)
        code_file.write_text("print('hi')\n", encoding="utf-8")
        _git(c_repo, "add", ".")
        _git(c_repo, "commit", "-q", "-m", "code edit\n\nX-Agent: agy/kd-writer-1")
        c_head = _git(c_repo, "rev-parse", "HEAD")
        monkeypatch.setattr(store, "tasks_dir", lambda _t=c_tasks: _t)
        monkeypatch.setattr(recorder, "default_branch_review_base", lambda _r, _h, fetch=True, _b=c_base: (_b, _b))
        # Sol holds no review role anywhere, even if --owned-path names a Ukrainian file.
        with pytest.raises(ValueError, match="holds no review"):
            checks.check_model_admission(
                "codex", "gpt-6.2-sol", "read-only",
                {"review_profile": "code", "owned_path": ["curriculum/x.md"]}, b"",
            )
        uk_args = make_args(
            agent="codex", model="gpt-6.2-sol", review_mode="cross_family", owned_path=("curriculum/x.md",),
        )
        with pytest.raises(RefusalError, match="not a catalog review candidate"):
            checks.check_branch_author_families(uk_args, c_repo, repo_meta, c_head, "gpt-6.2-sol")


def test_astra_medium_selected_first_for_google_authors_and_falls_back_when_unavailable():
    """Defect class (#4322 AC-01/AC-02/AC-04): resolver fails to select GPT-6.3 Astra @ medium first for Google
    authors across risks/profiles/English lessons, fails to balance both Codex accounts or fall back to Opus when
    Astra has no capacity/health, offers Sol for Google outside Ukrainian, or alters non-Google selection."""
    from datetime import UTC, datetime

    from lu_machinery.review.model_catalog import load_model_catalog
    from tests.claude_route_accounts import HOST_ACCOUNT

    fresh = {"freshness": "fresh", "age_s": 10, "observed_at": datetime.now(UTC).isoformat()}
    both_accounts = {
        "diagnostics": {"stale": False},
        "agents": {
            "claude": {"status": "cool", "remaining_pct": 70, "health": {"healthy": True}, "codexbar": {**fresh, "weekly_remaining_pct": 70, "primary_remaining_pct": 70}},
            "codex": {"status": "cool", "remaining_pct": 70, "health": {"healthy": True}, "codexbar": {**fresh, "weekly_remaining_pct": 70}},
            "agy": {"status": "cool", "health": {"healthy": True}},
        },
        "codex_accounts": {
            "codex:b": {"status": "cool", "remaining_pct": 80, "health": {"healthy": True}, "codexbar": {**fresh, "weekly_remaining_pct": 80}},
            "codex:a": {"status": "cool", "remaining_pct": 70, "health": {"healthy": True}, "codexbar": {**fresh, "weekly_remaining_pct": 70}},
        },
    }
    # AC-01: Google author selects Astra @ medium first at every risk for code, infra, and English KubeDojo lessons,
    # even when Astra has far higher recent review counts than Opus.
    counts = {"gpt-6.3-astra": 99, "claude-opus-5-6": 0}
    for risk in ("low", "medium", "high", "critical"):
        for profile, repo, paths in (
            ("code", "agentic-machinery/machinery", ("lu_machinery/foo.py",)),
            ("infra", "agentic-machinery/machinery", (".github/workflows/ci-gate.yml",)),
            ("code", "kube-dojo/kube-dojo.github.io", ("src/content/docs/k8s/pods.md",)),
        ):
            res = reviewer_resolver.resolve_reviewer(
                reviewer_resolver.ResolverInputs(
                    author_model="gemini-4-neon-high",
                    review_profile=profile,
                    domain=profile,
                    risk=risk,
                    repository=repo,
                    changed_paths=paths,
                    routing_snapshot=both_accounts,
                    claude_account=HOST_ACCOUNT,
                ),
                recent_review_counts=counts,
            )
            assert res.selected is not None
            assert res.selected.name == "openai_astra_reviewer_b"
            assert res.selected.concrete_model == "gpt-6.3-astra"
            assert "--codex-account b-sub" in res.selected.invocation
            assert "--effort medium" in res.selected.invocation
            # AC-02: Sol is in no review ladder or candidate table at all.
            assert not any(row.concrete_model == "gpt-6.2-sol" for row in res.trace)

    # Second Codex account (native / codex:a) takes over when codex:b is unhealthy.
    b_down = {
        **both_accounts,
        "codex_accounts": {
            "codex:b": {"status": "unhealthy", "health": {"healthy": False}},
            "codex:a": both_accounts["codex_accounts"]["codex:a"],
        },
    }
    res_a = reviewer_resolver.resolve_reviewer(
        reviewer_resolver.ResolverInputs(
            author_model="gemini-4-neon-high", review_profile="code", risk="high",
            routing_snapshot=b_down, claude_account=HOST_ACCOUNT,
        ),
        recent_review_counts=counts,
    )
    assert res_a.selected is not None and res_a.selected.name == "openai_astra_reviewer"
    assert "--effort medium" in res_a.selected.invocation

    # Fallback to Opus when both Codex accounts are unhealthy or out of capacity.
    both_down = {
        **both_accounts,
        "agents": {**both_accounts["agents"], "codex": {"status": "unhealthy", "health": {"healthy": False}}},
        "codex_accounts": {
            "codex:b": {"status": "unhealthy", "health": {"healthy": False}},
            "codex:a": {"status": "unhealthy", "health": {"healthy": False}},
        },
    }
    res_fb = reviewer_resolver.resolve_reviewer(
        reviewer_resolver.ResolverInputs(
            author_model="gemini-4-neon-high", review_profile="code", risk="critical",
            routing_snapshot=both_down, claude_account=HOST_ACCOUNT,
        ),
        recent_review_counts={},
    )
    assert res_fb.selected is not None and res_fb.selected.concrete_model == "claude-opus-5-6"

    # AC-02: Ukrainian profile selects Claude Opus 5.6 for Google authors and excludes Astra and Sol.
    res_uk = reviewer_resolver.resolve_reviewer(
        reviewer_resolver.ResolverInputs(
            author_model="gemini-4-neon-high", review_profile="ukrainian", risk="medium",
            routing_snapshot=both_accounts, claude_account=HOST_ACCOUNT,
        ),
        recent_review_counts={},
    )
    assert res_uk.selected is not None and res_uk.selected.name == "claude-opus-5-6"
    assert not any(row.concrete_model == "gpt-6.2-sol" for row in res_uk.trace)
    assert all(
        row.status == "excluded"
        for row in res_uk.trace
        if row.name in {"openai_astra_reviewer", "openai_astra_reviewer_b"}
    )

    # Rule 2 & 3 (#4322): Non-Google authors get Gemini 4 Neon first; Claude falls back to Astra @ medium
    # when Neon is unavailable, OpenAI falls back to Opus 5.6 (never Astra), and advisor/council stay @ high.
    for author_model in ("claude-opus-5-6", "gpt-6.2-sol", "gpt-6.3-astra"):
        res_other = reviewer_resolver.resolve_reviewer(
            reviewer_resolver.ResolverInputs(
                author_model=author_model, review_profile="code", risk="high",
                routing_snapshot=both_accounts, claude_account=HOST_ACCOUNT,
            ),
            recent_review_counts={"gemini-4-neon": 99, "gpt-6.3-astra": 0, "claude-opus-5-6": 0},
        )
        assert res_other.selected is not None and res_other.selected.concrete_model == "gemini-4-neon"
    no_neon = {**both_accounts, "agents": {**both_accounts["agents"], "agy": {"status": "unhealthy"}, "gemini": {"status": "unhealthy"}}, "agy_accounts": {"agy:gemini:b": {"status": "unhealthy"}}}
    res_claude_fb = reviewer_resolver.resolve_reviewer(
        reviewer_resolver.ResolverInputs(
            author_model="claude-opus-5-6", review_profile="code", risk="high",
            routing_snapshot=no_neon, claude_account=HOST_ACCOUNT,
        ),
        recent_review_counts={},
    )
    assert res_claude_fb.selected is not None and res_claude_fb.selected.concrete_model == "gpt-6.3-astra"
    res_openai_fb = reviewer_resolver.resolve_reviewer(
        reviewer_resolver.ResolverInputs(
            author_model="gpt-6.2-sol", review_profile="code", risk="high",
            routing_snapshot=no_neon, claude_account=HOST_ACCOUNT,
        ),
        recent_review_counts={},
    )
    assert res_openai_fb.selected is not None and res_openai_fb.selected.concrete_model == "claude-opus-5-6"
    catalog = load_model_catalog()
    advisor_routes = catalog["seats"]["openai_advisor"]["routes"]
    assert advisor_routes["native"]["effort"] == "high" and advisor_routes["native_b"]["effort"] == "high"
    assert catalog["seats"]["openai_advisor"]["bindings"] == ["design_approval"]
    assert not any(c["model_id"] == "gpt-6.2-sol" for c in catalog["review_candidates"].values())


def test_astra_review_of_record_enforces_medium_effort_and_google_author_across_checks_and_recorder(
    tmp_path, monkeypatch, synthetic_opsec,
):
    """Defect class (#4322 AC-03): Astra's verdict recorded without medium effort or on an OpenAI/non-Google author,
    or Astra @ high advisory/write admission broken by the review effort gate."""
    import json

    from lu_machinery.dispatcher import checks
    from lu_machinery.dispatcher.store import RefusalError
    from lu_machinery.review import record_cf_verdict as recorder
    from tests.claude_route_accounts import HOST_ACCOUNT
    from tests.opsec_fixtures import synthetic_rules
    from tests.review.record_support import SHA, facts_for, setup_record, write_task

    rules = synthetic_rules(rule="3-absolute-path", level=3, pattern=r"(?<![<\w:])/[A-Za-z][^\s`'\"<>),;\]}|*]*")
    (synthetic_opsec / "rules.json").write_text(json.dumps(rules), encoding="utf-8")

    # 1. check_model_admission admits Astra @ medium for review, refuses other/missing efforts and Ukrainian,
    # and keeps Astra @ high admitted for advisory/council read-only and workspace-write authoring.
    checks.check_model_admission("codex", "gpt-6.3-astra", "read-only", {"effort": "medium", "risk": "critical"}, b"")
    for bad_effort in ("low", "high", "xhigh", "max", None):
        with pytest.raises(RefusalError, match="review_effort_refused"):
            checks.check_model_admission("codex", "gpt-6.3-astra", "read-only", {"effort": bad_effort, "risk": "medium"}, b"")
    with pytest.raises(ValueError, match="UKRAINIAN_REVIEW_SEAT_REFUSED"):
        checks.check_model_admission("codex", "gpt-6.3-astra", "read-only", {"effort": "medium", "review_profile": "ukrainian"}, b"")
    checks.check_model_admission("codex", "gpt-6.3-astra", "read-only", {"effort": "high"}, b"")
    checks.check_model_admission("codex", "gpt-6.3-astra", "read-only", {"effort": "high", "research_role": "advisory"}, b"")
    checks.check_model_admission("codex", "gpt-6.3-astra", "workspace-write", {"effort": "high"}, b"")

    # 2. record_cf_verdict records Astra @ medium on Google-authored work with model, effort and exact head,
    # and refuses Astra at other/missing efforts or on OpenAI/Anthropic/mixed authors (including Low tier).
    head = SHA
    tasks, comments, _ = setup_record(monkeypatch, tmp_path, head=head)
    monkeypatch.setattr(recorder, "pr_review_facts", lambda *_a, **_k: facts_for({"google"}, changed_paths=("lu_machinery/x.py",)))
    write_task(
        tasks, task_id="astra-review-ok", agent="codex", model="gpt-6.3-astra", effort="medium",
        resolved_model="gpt-6.3-astra", resolved_model_known=True,
        worktree_base_sha=head, review_profile="code", review_risk="high",
    )
    receipt = recorder.record("astra-review-ok", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert receipt["verdict"] == "APPROVED"
    assert "Reviewer model: gpt-6.3-astra" in comments[0]["body"]
    assert "Reviewer effort: medium" in comments[0]["body"]
    assert "effort=medium" in comments[0]["body"]
    assert f"sha={head}" in comments[0]["body"]

    # Low-tier Google review by Astra @ medium is also admitted.
    low_task = {"agent": "codex", "model": "gpt-6.3-astra", "effort": "medium", "review_risk": "low", "claude_account": HOST_ACCOUNT}
    recorder._require_qualified_reviewer(
        facts_for({"google"}, changed_paths=("tests/example.py",)), task=low_task,
        model="gpt-6.3-astra", family="openai", low_tier=True,
    )

    # Wrong/missing efforts are refused (at both standard and Low tier).
    for bad_effort in ("low", "high", "xhigh", "max", None):
        bad_task = {"agent": "codex", "model": "gpt-6.3-astra", "review_risk": "medium", "claude_account": HOST_ACCOUNT}
        if bad_effort is not None:
            bad_task["effort"] = bad_effort
        with pytest.raises(recorder.RecordError, match="requires effort medium"):
            recorder._require_qualified_reviewer(
                facts_for({"google"}, changed_paths=("lu_machinery/x.py",)), task=bad_task,
                model="gpt-6.3-astra", family="openai",
            )

    # OpenAI authors are refused by Astra (same family), while Anthropic and Anthropic+Google are admitted as fallback/outsider.
    with pytest.raises(recorder.RecordError, match="same family"):
        recorder._require_qualified_reviewer(
            facts_for({"openai"}, changed_paths=("tests/example.py",)), task=low_task,
            model="gpt-6.3-astra", family="openai", low_tier=False,
        )
    for families in ({"anthropic"}, {"anthropic", "google"}):
        recorder._require_qualified_reviewer(
            facts_for(families, changed_paths=("tests/example.py",)), task=low_task,
            model="gpt-6.3-astra", family="openai", low_tier=False,
        )
    # Sol is refused as a new reviewer of record (no review candidate), while historical published Sol verdicts replay cleanly.
    sol_task = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "high", "review_risk": "high", "claude_account": HOST_ACCOUNT}
    with pytest.raises(recorder.RecordError, match="not a catalog review candidate"):
        recorder._require_qualified_reviewer(
            facts_for({"anthropic"}, changed_paths=("lu_machinery/x.py",)), task=sol_task,
            model="gpt-6.2-sol", family="openai", published=False,
        )
    recorder._require_qualified_reviewer(
        facts_for({"anthropic"}, changed_paths=("lu_machinery/x.py",)), task=sol_task,
        model="gpt-6.2-sol", family="openai", published=True,
    )

    # Explicit Ukrainian profile is refused directly by the recorder too (F3 defense in depth).
    uk_task = {
        "agent": "codex", "model": "gpt-6.3-astra", "effort": "medium",
        "review_profile": "ukrainian", "review_risk": "medium", "claude_account": HOST_ACCOUNT,
    }
    for families in ({"google"}, {"anthropic"}):
        with pytest.raises(recorder.RecordError, match="Ukrainian review needs an eligible Sources-enabled seat"):
            recorder._require_qualified_reviewer(
                facts_for(families, changed_paths=("curriculum/l2-uk-en/a1/test.md",)), task=uk_task,
                model="gpt-6.3-astra", family="openai",
            )


def test_grok5_one_line_observed_name_takes_astras_place_never_ukrainian(tmp_path, monkeypatch, synthetic_opsec):
    """Defect class (#4322 rule 5): entering models.xai-grok5.observed_name fails to put Grok 5 in Astra's place
    for Google code/infra reviews, leaks Grok 5 into Ukrainian review, or accidentally reopens closed grok-4.7."""
    from tests.claude_route_accounts import HOST_ACCOUNT
    from tests.opsec_fixtures import synthetic_rules

    (synthetic_opsec / "rules.json").write_text(
        json.dumps(synthetic_rules(rule="3-absolute-path", level=3, pattern=r"(?<![<\w:])/[A-Za-z][^\s`'\"<>),;\]}|*]*")),
        encoding="utf-8",
    )

    override = tmp_path / "model_catalog.yaml"
    override.write_text(
        "models:\n  xai-grok5:\n    observed_name: {selector: grok-5-live, reported: grok-5-live}\n",
        encoding="utf-8",
    )
    override.chmod(0o600)
    monkeypatch.setenv("LU_CONFIG_DIR", str(tmp_path))

    for profile in ("code", "infra"):
        for risk in ("low", "medium", "high", "critical"):
            res = reviewer_resolver.resolve_reviewer(
                reviewer_resolver.ResolverInputs(
                    author_model="gemini-4-neon-high", review_profile=profile, risk=risk,
                    claude_account=HOST_ACCOUNT, structural=True,
                ),
                recent_review_counts={"xai-grok5": 99, "gpt-6.3-astra": 0, "claude-opus-5-6": 0},
            )
            assert res.selected is not None and res.selected.name == "xai-grok5-native"
            assert res.selected.concrete_model == "xai-grok5"

    # Grok 5 never judges Ukrainian: Google Ukrainian still goes to Claude Opus 5.6.
    uk = reviewer_resolver.resolve_reviewer(
        reviewer_resolver.ResolverInputs(
            author_model="gemini-4-neon-high", review_profile="ukrainian", risk="high",
            claude_account=HOST_ACCOUNT, structural=True,
        ),
        recent_review_counts={},
    )
    assert uk.selected is not None and uk.selected.name == "claude-opus-5-6"

    # Everybody else still goes to Gemini 4 Neon first.
    for author in ("gpt-6.2-sol", "claude-opus-5-6", "xai-grok5"):
        res_other = reviewer_resolver.resolve_reviewer(
            reviewer_resolver.ResolverInputs(
                author_model=author, review_profile="code", risk="high",
                claude_account=HOST_ACCOUNT, structural=True,
            ),
            recent_review_counts={"gemini-4-neon": 99, "xai-grok5": 0},
        )
        assert res_other.selected is not None and res_other.selected.concrete_model == "gemini-4-neon"

    # Closed grok-4.7 stays refused even while Grok 5 is open.
    from lu_machinery.dispatcher.checks import check_model_admission
    from lu_machinery.review import record_cf_verdict as recorder
    from tests.review.record_support import APPROVAL_REPLY, setup_record, write_task

    grok5_record = {
        "agent": "grok",
        "model": "xai-grok5",
        "resolved_model": "grok-5-live",
        "resolved_model_known": True,
        "resolved_model_source": "grok-model-usage",
        "review_profile": "infra",
        "review_mode": "cross_family",
    }
    check_model_admission("grok", "xai-grok5", "read-only", {"review_profile": "infra", "effort": "high"}, b"Review")
    assert recorder.reviewer_identity(grok5_record) == ("xai-grok5", "xai")
    with pytest.raises(recorder.RecordError, match="not a formal reviewer"):
        recorder.reviewer_identity({**grok5_record, "model": "grok-4.7", "resolved_model": "grok-4.7-build"})

    # End-to-end record() succeeds for an open Grok 5 review of Google-authored work.
    tasks, comments, calls = setup_record(monkeypatch, tmp_path / "rec", families={"google"})
    write_task(
        tasks,
        task_id="review-grok5",
        agent="grok",
        model="xai-grok5",
        effort="high",
        resolved_model="grok-5-live",
        resolved_model_known=True,
        resolved_model_source="grok-model-usage",
        review_profile="code",
        reply=APPROVAL_REPLY,
    )
    recorded = recorder.record("review-grok5", pr_number=42, task_root=tasks, lock_root=tmp_path / "rec-locks")
    assert recorded["verdict"] == "APPROVED" and len(comments) == 1 and calls["posts"] == 1
    assert "model=xai-grok5 family=xai" in comments[0]["body"]
    pinned = reviewer_resolver.resolve_reviewer(
        reviewer_resolver.ResolverInputs(
            author_model="gemini-4-neon-high", review_profile="code", risk="high",
            pinned_candidate="grok-4.7-native", pressure_override_reason="closed-model probe",
            claude_account=HOST_ACCOUNT, structural=True,
        ),
    )
    assert pinned.selected is None
    assert any(row.name == "grok-4.7-native" and "is closed" in (row.reason or "") for row in pinned.trace)
