"""The mixed-family review pair sets: one definition, and every family on a critical seat."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace

import pytest

import lu_machinery
from lu_machinery.agent_runtime.target_admission import ReviewAdmissionRefused, resolve_and_admit
from lu_machinery.dispatcher import checks as dispatch_checks
from lu_machinery.identity import resolve_author_family
from lu_machinery.orchestration.integration_sweep import NEEDS_COVERAGE, NEEDS_SEAT, _mixed_pair_pending, lookup_verdict
from lu_machinery.publish import github as publish_github
from lu_machinery.review import record_cf_verdict as recorder
from lu_machinery.review.app_bot_authorship import VERIFIED_APP_BOT
from lu_machinery.review.model_catalog import load_model_catalog
from lu_machinery.review.record_cf_verdict import build_comment
from lu_machinery.review.reviewer_resolver import (
    MIXED_REVIEW_SETS,
    is_mixed_family_set,
    mixed_family_review,
    resolve_reviewer,
)
from tests.claude_route_accounts import HOST_ACCOUNT
from tests.helpers import current_sol
from tests.review.record_support import APPROVAL_REPLY, REPOSITORY, recorder_matcher, setup_record, write_task  # noqa: F401

AT = datetime(2026, 11, 21, tzinfo=UTC)
# Adds one pair set before any reader imports the definition, then records and reads back a
# scoped marker for every pair set through the recorder and the sweep's parser, from the same
# package this test imported.
_PAIR_TOKEN_PROBE = r"""
import json, sys
sys.path.insert(0, sys.argv[3])
from lu_machinery.review import mixed_review_sets
models = json.loads(sys.argv[1])
mixed_review_sets.MIXED_REVIEW_SETS = mixed_review_sets.MIXED_REVIEW_SETS | {frozenset(sys.argv[2].split(","))}
from lu_machinery.orchestration.integration_sweep import parse_marker
from lu_machinery.review.record_cf_verdict import build_comment
accepted = {}
for pair in mixed_review_sets.MIXED_REVIEW_SETS:
    family = min(pair)
    body = build_comment(sha="a" * 40, task_id="pair-token-probe", started="2026-11-21T00:00:00.000000+00:00",
                         verdict="APPROVED", model=models[family], family=family, reply="ok",
                         author_models=[models[member] for member in sorted(pair)], scope_commits=["b" * 40])
    marker = parse_marker(body)
    accepted["_".join(sorted(pair))] = marker is not None and marker.get("scope_commits") == ("b" * 40,)
print(json.dumps(accepted, sort_keys=True))
"""


def test_sweep_pair_membership_drift_from_resolver_is_caught() -> None:
    """Defect: the sweep's marker reader and the resolver disagree on which author sets take the pair.

    Every subset of the catalog's attestable families goes through the sweep's real membership
    check (an unscoped trusted marker is pending only for a pair set) and the resolver's.
    """
    catalog = load_model_catalog()
    model_for: dict[str, str] = {}
    for model_id, model in catalog["models"].items():
        if resolve_author_family(model_id) == model["family"]:
            model_for.setdefault(model["family"], model_id)
    assert frozenset().union(*MIXED_REVIEW_SETS) <= model_for.keys()
    families = sorted(model_for)
    for size in range(1, len(families) + 1):
        for subset in combinations(families, size):
            marker = {
                "author_models": [model_for[family] for family in subset], "verdict": "APPROVED",
                "model": model_for[subset[0]], "family": subset[0], "review_mode": "cross_family",
            }
            assert _mixed_pair_pending([(AT, (AT, 0), marker)]) is is_mixed_family_set(subset), subset


def _shared_head_comment(task, model, family, *, started=0, verdict="APPROVED", scope=None, shared=False, **fields):
    timestamp = f"2026-11-21T00:00:0{started}.000000+00:00"
    body = build_comment(
        sha="a" * 40, task_id=task, started=timestamp, verdict=verdict,
        model=model, family=family, reply="Checked.", author_models=["claude-opus-5-5", current_sol()],
        scope_commits=scope, **fields,
    )
    if shared:
        # Exercise the versioned wire form independently of the recorder.
        prefix, marker = body.rsplit("<!-- cf-verdict", 1)
        body = prefix.replace("Task id: " + task + "\n", f"Task id: {task}\nShared commit: yes\n")
        body += "<!-- cf-verdict" + marker.replace(" -->", " shared_commit=yes -->")
    return {"body": body, "user": {"login": "fleet"}, "author_association": "MEMBER",
            "created_at": timestamp, "updated_at": timestamp}


def test_shared_head_outside_approval_satisfies_gate():
    """Defect class: the landing gate leaves an independent approval waiting on a pair."""
    partial = _shared_head_comment("inside", current_sol(), "openai", started=2, scope=["b" * 40])
    outside = _shared_head_comment("outside", "gemini-4-neon-high", "google", started=1, shared=True)
    head = "a" * 40
    legacy = _shared_head_comment("legacy", "gemini-4-neon-high", "google", started=1)
    assert lookup_verdict([partial], head, "fleet", low_tier=False).state == NEEDS_SEAT
    # Under outsider-first, an unscoped whole-head approval outside all author families satisfies the gate too.
    assert (lookup_verdict([partial, legacy], head, "fleet", low_tier=False).state,
            lookup_verdict([partial, legacy], head, "fleet", low_tier=False).task) == ("APPROVED", "legacy")
    for comments in ([outside], [outside, partial]):
        verdict = lookup_verdict(comments, head, "fleet", low_tier=False)
        assert (verdict.state, verdict.task, verdict.family) == ("APPROVED", "outside", "google")
    edited = {**outside, "updated_at": partial["updated_at"]}
    assert lookup_verdict([edited], head, "fleet", low_tier=False).state == "unknown"
    assert lookup_verdict([outside], "c" * 40, "fleet", low_tier=False).state == "CF-stale"
    incomplete = _shared_head_comment(
        "coverage", "gemini-4-neon-high", "google", denominator=("A1", "A2"), coverage=("A1",),
    )
    assert lookup_verdict([outside, partial, incomplete], head, "fleet", low_tier=False).state == NEEDS_COVERAGE
    retired = _shared_head_comment("retired", "gemini-3.8-flash-high", "google", shared=True)
    assert lookup_verdict([partial, retired], head, "fleet", low_tier=False).state == NEEDS_SEAT
    mismatched = _shared_head_comment("mismatched", current_sol(), "google", shared=True)
    assert lookup_verdict([partial, mismatched], head, "fleet", low_tier=False).state == "unknown"


def test_shared_head_same_head_rejection_still_blocks():
    """Defect class: a newer outside approval clears a standing same-head rejection."""
    rejection = _shared_head_comment(
        "rejected", current_sol(), "openai", verdict="CHANGES_REQUESTED", scope=["b" * 40],
    )
    outside = _shared_head_comment("outside", "gemini-4-neon-high", "google", started=2, shared=True)
    legacy = _shared_head_comment("outside", "gemini-4-neon-high", "google", started=2)
    verdict = lookup_verdict([rejection, legacy], "a" * 40, "fleet", low_tier=False)
    assert (verdict.state, verdict.task) == ("CHANGES_REQUESTED", "rejected")
    assert lookup_verdict([rejection, outside], "a" * 40, "fleet", low_tier=False).state != "APPROVED"


def test_marker_parser_accepts_the_token_of_every_pair_set() -> None:
    """Defect: parse_marker rejects the token of a pair set in MIXED_REVIEW_SETS.

    The sweep's marker pattern spelled the pair tokens by hand, a copy of the sets: a pair set
    added to the one definition had its recorded markers refused. A synthetic two-family set
    stands in for that addition.
    """
    catalog = load_model_catalog()
    model_for: dict[str, str] = {}
    for model_id, model in catalog["models"].items():
        if resolve_author_family(model_id) == model["family"]:
            model_for.setdefault(model["family"], model_id)
    added = next(
        frozenset(pair) for pair in combinations(sorted(model_for), 2) if frozenset(pair) not in MIXED_REVIEW_SETS
    )
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            _PAIR_TOKEN_PROBE,
            json.dumps(model_for),
            ",".join(sorted(added)),
            str(Path(lu_machinery.__file__).parent.parent),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    tokens = {"_".join(sorted(pair)) for pair in (*MIXED_REVIEW_SETS, added)}
    assert json.loads(result.stdout) == dict.fromkeys(sorted(tokens), True)


def test_pair_set_family_without_critical_seat_is_caught() -> None:
    """Defect: a pair set names a family that the catalog's critical review tier does not seat."""
    catalog = load_model_catalog()
    candidates = catalog["review_candidates"]
    seated = {
        catalog["models"][candidates[name]["model_id"]]["family"]
        for rung in catalog["review_ladders"]["critical"]
        for name in rung
    }
    for pair in MIXED_REVIEW_SETS:
        assert pair <= seated, sorted(pair - seated)


_OPUS_TRAILER = "claude/claude-opus-5-6"
_NEON_TRAILER = "agy/gemini-4-neon-high"


def _sol_trailer() -> str:
    return f"codex/{current_sol()}"


def _make_branch_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *commit_specs: tuple[str, str]):
    """Build a real Git repo with attributed commits and return (repo, shas, facts, tasks)."""
    from tests.agent_runtime.test_authoring_review_feasibility import mini_repo

    tmp_path.mkdir(parents=True, exist_ok=True)
    repo = mini_repo(tmp_path, monkeypatch)
    shas: list[str] = []
    for index, (trailer, relpath) in enumerate(commit_specs):
        shas.append(repo.commit(trailer, path=relpath, text=f"v = {index}\n", message=f"change {index}"))
    tasks = tmp_path / "tasks"
    facts = recorder.collect_branch_review_facts(
        repository=REPOSITORY,
        repo_root=repo.root,
        base_tip_sha=repo.sha("origin/main"),
        head_sha=shas[-1],
        task_root=tasks,
    )
    return repo, shas, facts, tasks


def _bind_record_and_gate(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    facts: recorder.BranchReviewFacts,
    pr_files: list[dict[str, str]] | None = None,
):
    """Wire recorder.record and publish.github._refuse_incomplete_seats to one comment stream."""
    tasks, comments, _calls = setup_record(monkeypatch, tmp_path, head=facts.head_sha)
    files = pr_files if pr_files is not None else [{"filename": "lu_machinery/example.py", "status": "modified"}]
    monkeypatch.setattr(recorder, "pr_review_facts", lambda *_a, **_k: facts)
    monkeypatch.setattr(recorder.GitHubAdapter, "pr_file_rows", lambda *_a, **_k: list(files))
    monkeypatch.setattr(recorder, "_learner_content", lambda *_a, **_k: False)
    statuses: list[str] = []
    monkeypatch.setattr(recorder, "post_commit_status", lambda **fields: statuses.append(fields["state"]))
    monkeypatch.setattr(
        publish_github.gate,
        "catalog",
        lambda: {"machinery": {"github": REPOSITORY, "default": True, "verdict_recorder": True}},
    )

    def fake_read(operation, **_kwargs):
        value = {"comments": [comments], "pr-files": [files], "identity": {"login": "fleet"}}
        return subprocess.CompletedProcess([], 0, stdout=json.dumps(value[operation]), stderr="")

    monkeypatch.setattr(publish_github, "read", fake_read)
    return tasks, comments, statuses


def _check_dispatch(
    monkeypatch: pytest.MonkeyPatch,
    repo_root: Path,
    tasks_dir: Path,
    head_sha: str,
    *,
    agent: str,
    model: str,
    task_id: str,
    review_profile: str = "code",
    risk: str = "medium",
    low_tier: bool = False,
    pr: int | None = 42,
    language_lane: bool = False,
    subject_families: tuple[str, ...] = (),
    required_capabilities: tuple[str, ...] = (),
    require_review_verdict: bool = True,
    effort: str | None = None,
):
    from lu_machinery.dispatcher import store as dispatch_store

    monkeypatch.setattr(dispatch_store, "tasks_dir", lambda: tasks_dir)
    extra = {"required_capability": list(required_capabilities)} if required_capabilities else {}
    if effort is not None:
        extra["effort"] = effort
    args = SimpleNamespace(
        agent=agent,
        task_id=task_id,
        review_attempt=None,
        branch="feature",
        pr=pr,
        review_mode="cross_family",
        review_profile=review_profile,
        trial_role=None,
        risk=risk,
        review_author_model=None,
        language_lane=language_lane,
        owned_path=[],
        subject_seat=[],
        subject_family=list(subject_families),
        require_review_verdict=require_review_verdict,
        claude_account=None,
        **extra,
    )
    return dispatch_checks.check_branch_author_families(
        args, repo_root, {"key": "unit", "github": REPOSITORY}, head_sha, model, low_tier=low_tier,
    )


@pytest.mark.usefixtures("neon_code_review_on")
def test_anthropic_google_falls_back_to_pair_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Real case 1 (#4257): Anthropic+Google with OpenAI barred resolves, admits, records, and gates the pair."""
    repo, (anthropic_sha, google_sha), facts, _tasks = _make_branch_repo(
        tmp_path, monkeypatch, (_OPUS_TRAILER, "lu_machinery/a.py"), (_NEON_TRAILER, "lu_machinery/b.py"),
    )
    # 1. Resolver: OpenAI barred as subject family; Anthropic+Google pair resolves.
    plain_facts = facts
    facts = replace(facts, subject_families=frozenset({"openai"}))
    inputs = facts.resolver_inputs(
        risk="high", review_profile="infra", claude_account=HOST_ACCOUNT, structural=True,
    )
    resolution = resolve_reviewer(inputs)
    assert resolution.selected is None and resolution.fail_closed_reason is None
    assert {seat.family for seat in resolution.quorum} == {"anthropic", "google"}
    scopes = {scope.reviewer_family: scope for scope in resolution.review_scopes}
    assert scopes["anthropic"].commits == (google_sha,)
    assert scopes["google"].commits == (anthropic_sha,)

    # 2. Admission (target_admission and dispatcher checks): admits both pair seats, refuses OpenAI.
    (admitted_claude,) = resolve_and_admit(
        ("claude",), model="claude-opus-5-6", mode="read-only", review_dispatch=True,
        review_profile="code", review_risk="high", review_facts=facts,
        review_subject_families=frozenset({"openai"}), claude_account=HOST_ACCOUNT,
    )
    (admitted_agy,) = resolve_and_admit(
        ("agy",), model="gemini-4-neon-high", mode="read-only", review_dispatch=True,
        review_profile="code", review_risk="high", review_facts=facts,
        review_subject_families=frozenset({"openai"}), claude_account=HOST_ACCOUNT,
    )
    assert (admitted_claude.recipient, admitted_agy.recipient) == ("claude", "agy")
    with pytest.raises(ReviewAdmissionRefused):
        resolve_and_admit(
            ("codex",), model="gpt-6.3-astra", mode="read-only", review_dispatch=True, review_attempt=True,
            review_profile="code", review_risk="high", review_facts=facts,
            review_subject_families=frozenset({"openai"}), claude_account=HOST_ACCOUNT,
        )

    tasks, comments, statuses = _bind_record_and_gate(monkeypatch, tmp_path, facts=facts)
    _check_dispatch(
        monkeypatch, repo.root, tasks, google_sha,
        agent="claude", model="claude-opus-5-6", task_id="r-claude", review_profile="infra", risk="high",
        subject_families=("openai",),
    )
    _check_dispatch(
        monkeypatch, repo.root, tasks, google_sha,
        agent="agy", model="gemini-4-neon-high", task_id="r-agy", review_profile="infra", risk="high",
        subject_families=("openai",),
    )
    with pytest.raises(dispatch_checks.RefusalError):
        _check_dispatch(
            monkeypatch, repo.root, tasks, google_sha,
            agent="codex", model="gpt-6.3-astra", effort="medium", task_id="r-astra",
            review_profile="infra", risk="high", subject_families=("openai",),
        )

    # 3. Recorder + landing gate (approved path): 1 approval stays NEEDS_SEAT; both approve -> APPROVED.
    write_task(
        tasks, task_id="r-claude", agent="claude", model="claude-opus-5-6",
        worktree_base_sha=google_sha, review_profile="infra", review_risk="high", reply=APPROVAL_REPLY,
    )
    recorder.record("r-claude", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert statuses == ["pending"]
    assert lookup_verdict(comments, google_sha, "fleet", low_tier=False).state == NEEDS_SEAT
    with pytest.raises(publish_github.gate.PublishBlocked):
        publish_github._refuse_incomplete_seats(REPOSITORY, 42, google_sha, None, tmp_path, {})

    write_task(
        tasks, task_id="r-agy", agent="agy", model="gemini-4-neon-high",
        worktree_base_sha=google_sha, review_profile="infra", review_risk="high", reply=APPROVAL_REPLY,
    )
    recorder.record("r-agy", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert statuses == ["pending", "success"]
    assert lookup_verdict(comments, google_sha, "fleet", low_tier=False).state == "APPROVED"
    publish_github._refuse_incomplete_seats(REPOSITORY, 42, google_sha, None, tmp_path, {})
    publish_github._verify_open_pr_cross_family_approval(comments, google_sha, "fleet")

    # 4. Rejected path (either family rejecting blocks landing, even with the other's approval).
    approved = list(comments)
    for reject_task, agent, model in (
        ("r-rej-claude", "claude", "claude-opus-5-6"),
        ("r-rej-agy", "agy", "gemini-4-neon-high"),
    ):
        comments[:] = approved
        write_task(
            tasks, task_id=reject_task, agent=agent, model=model, worktree_base_sha=google_sha,
            review_profile="infra", review_risk="high",
            reply="VERDICT: REQUEST_CHANGES\nBlocking defect in opposing commit.",
        )
        recorder.record(reject_task, pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
        assert statuses[-1] == "failure"
        assert lookup_verdict(comments, google_sha, "fleet", low_tier=False).state == "CHANGES_REQUESTED"
        with pytest.raises(publish_github.gate.PublishBlocked):
            publish_github._refuse_incomplete_seats(REPOSITORY, 42, google_sha, None, tmp_path, {})

    # 5. With OpenAI eligible as an outsider for Anthropic+Google (Astra @ medium), a recorded OpenAI
    # provider safety refusal on the PR triggers the Anthropic+Google pair across resolver,
    # dispatch checks, and recorder.
    plain = plain_facts.resolver_inputs(risk="high", review_profile="infra", claude_account=HOST_ACCOUNT, structural=True)
    # Without safety refusal, OpenAI (Astra @ medium) is an eligible outsider -> Rule A selects OpenAI.
    assert resolve_reviewer(plain).selected.family == "openai"
    # With OpenAI safety-refused on this PR, Rule B falls back to Anthropic+Google pair everywhere.
    refusal_record = {
        "schema_version": 2, "task_id": "r-astra-refused", "repository": REPOSITORY, "pr": 42,
        "review_branch": "feature", "worktree_base_sha": google_sha, "pinned_head": google_sha,
        "run_nonce": "a" * 32, "mode": "read-only", "agent": "codex", "model": "gpt-6.3-astra",
        "require_review_verdict": True, "review_profile": "infra",
        "started_at": "2026-12-28T22:00:00+00:00", "finished_at": "2026-12-28T22:01:00+00:00",
        "status": "failed", "returncode": 1, "result_sha256": None,
        "error": "codex: provider_policy_refusal",
        "provider_safety_refusal": {"cause": "provider_policy_refusal", "provider": "openai"},
    }
    (tasks / "r-astra-refused.json").write_text(json.dumps(refusal_record), encoding="utf-8")
    assert {
        seat.family for seat in resolve_reviewer(replace(plain, safety_refused_families=frozenset({"openai"}))).quorum
    } == {"anthropic", "google"}
    (admitted_c_sr,) = resolve_and_admit(
        ("claude",), model="claude-opus-5-6", mode="read-only", review_dispatch=True,
        review_profile="code", review_risk="high", review_facts=facts,
        review_safety_refused_families=frozenset({"openai"}), claude_account=HOST_ACCOUNT,
    )
    (admitted_g_sr,) = resolve_and_admit(
        ("agy",), model="gemini-4-neon-high", mode="read-only", review_dispatch=True,
        review_profile="code", review_risk="high", review_facts=facts,
        review_safety_refused_families=frozenset({"openai"}), claude_account=HOST_ACCOUNT,
    )
    assert (admitted_c_sr.recipient, admitted_g_sr.recipient) == ("claude", "agy")
    _check_dispatch(
        monkeypatch, repo.root, tasks, google_sha,
        agent="claude", model="claude-opus-5-6", task_id="r-claude-sr", review_profile="infra", risk="high",
    )
    comments.clear()
    statuses.clear()
    write_task(
        tasks, task_id="r-claude-sr", agent="claude", model="claude-opus-5-6",
        worktree_base_sha=google_sha, review_profile="infra", review_risk="high", reply=APPROVAL_REPLY,
    )
    recorder.record("r-claude-sr", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert statuses == ["pending"] and lookup_verdict(comments, google_sha, "fleet", low_tier=False).state == NEEDS_SEAT


@pytest.mark.usefixtures("neon_code_review_on")
def test_anthropic_openai_medium_uses_google_outsider_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real case 2 (kube-dojo #5223): Claude+GPT at medium risk accepts Google outsider and refuses GPT."""
    repo, (_anthropic_sha, openai_sha), facts, _tasks = _make_branch_repo(
        tmp_path, monkeypatch, (_OPUS_TRAILER, "lu_machinery/a.py"), (_sol_trailer(), "lu_machinery/b.py"),
    )
    # 1. Resolver: selects single whole-head Google outsider; explicit pin to Google succeeds.
    inputs = facts.resolver_inputs(risk="medium", review_profile="code", claude_account=HOST_ACCOUNT, structural=True)
    resolution = resolve_reviewer(inputs)
    assert resolution.selected is not None and resolution.selected.family == "google"
    assert not resolution.quorum and not resolution.review_scopes
    pinned = resolve_reviewer(
        replace(inputs, pinned_candidate="gemini-4-neon-high", pressure_override_reason="explicit outside seat")
    )
    assert pinned.selected is not None and pinned.selected.family == "google"
    pinned_inside = resolve_reviewer(
        replace(inputs, pinned_candidate="openai_astra_reviewer", pressure_override_reason="author family pin")
    )
    assert pinned_inside.selected is None and pinned_inside.fail_closed_reason is not None

    # 2. Admission: Google (kd-l49-5223-r3) is admitted; GPT (kd-l49-5223-r3-sol) is refused as author family.
    (admitted_google,) = resolve_and_admit(
        ("agy",), model="gemini-4-neon-high", mode="read-only", review_dispatch=True,
        review_profile="code", review_risk="medium", review_facts=facts, claude_account=HOST_ACCOUNT,
    )
    assert admitted_google.recipient == "agy"
    with pytest.raises(ReviewAdmissionRefused):
        resolve_and_admit(
            ("codex",), model=current_sol(), mode="read-only", review_dispatch=True, review_attempt=True,
            review_profile="code", review_risk="medium", review_facts=facts, claude_account=HOST_ACCOUNT,
        )

    tasks, comments, statuses = _bind_record_and_gate(monkeypatch, tmp_path, facts=facts)
    _check_dispatch(
        monkeypatch, repo.root, tasks, openai_sha,
        agent="agy", model="gemini-4-neon-high", task_id="kd-l49-5223-r3", review_profile="code", risk="medium",
    )
    with pytest.raises(dispatch_checks.RefusalError, match=r"not outside the branch's author families|same family"):
        _check_dispatch(
            monkeypatch, repo.root, tasks, openai_sha,
            agent="codex", model="gpt-6.3-astra", effort="medium", task_id="kd-l49-5223-r3-astra",
            review_profile="code", risk="medium",
        )

    # 3. Recorder + landing gate (approved path): one Google whole-head approval lands the PR.
    write_task(
        tasks, task_id="kd-l49-5223-r3", agent="agy", model="gemini-4-neon-high",
        worktree_base_sha=openai_sha, review_profile="code", review_risk="medium", reply=APPROVAL_REPLY,
    )
    recorder.record("kd-l49-5223-r3", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert statuses == ["success"]
    verdict = lookup_verdict(comments, openai_sha, "fleet", low_tier=False)
    assert (verdict.state, verdict.family) == ("APPROVED", "google")
    publish_github._refuse_incomplete_seats(REPOSITORY, 42, openai_sha, None, tmp_path, {})
    publish_github._verify_open_pr_cross_family_approval(comments, openai_sha, "fleet")
    # GPT cannot record a verdict while Google is eligible.
    write_task(
        tasks, task_id="kd-l49-5223-r3-astra", agent="codex", model="gpt-6.3-astra", effort="medium",
        worktree_base_sha=openai_sha, review_profile="code", review_risk="medium", reply=APPROVAL_REPLY,
    )
    with pytest.raises(recorder.RecordError, match="reviewer family equals an author family"):
        recorder.record("kd-l49-5223-r3-astra", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")

    # 4. Rejected path: Google rejection blocks landing.
    comments.clear()
    statuses.clear()
    write_task(
        tasks, task_id="kd-l49-5223-r3-rej", agent="agy", model="gemini-4-neon-high",
        worktree_base_sha=openai_sha, review_profile="code", review_risk="medium",
        reply="VERDICT: REQUEST_CHANGES\nDefect on whole head.",
    )
    recorder.record("kd-l49-5223-r3-rej", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert statuses == ["failure"]
    assert lookup_verdict(comments, openai_sha, "fleet", low_tier=False).state == "CHANGES_REQUESTED"
    with pytest.raises(publish_github.gate.PublishBlocked):
        publish_github._refuse_incomplete_seats(REPOSITORY, 42, openai_sha, None, tmp_path, {})


@pytest.mark.usefixtures("neon_code_review_on", "grok_review_on")
def test_outsider_is_taken_before_pair_and_pair_is_fallback_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Rule A before Rule B: any eligible outside family displaces the pair; excluding outsiders restores the pair."""
    _repo, _shas, ag_facts, _tasks = _make_branch_repo(
        tmp_path / "ag", monkeypatch, (_OPUS_TRAILER, "lu_machinery/a.py"), (_NEON_TRAILER, "lu_machinery/b.py"),
    )
    ag_inputs = ag_facts.resolver_inputs(
        risk="high", review_profile="infra", claude_account=HOST_ACCOUNT, structural=True,
    )
    # With Grok enabled, xai is an eligible outside reader for Anthropic+Google -> single seat, no pair.
    outsider = resolve_reviewer(ag_inputs)
    assert outsider.selected is not None and outsider.selected.family == "xai" and not outsider.quorum
    # Excluding both outside families (xai and openai) falls back to Anthropic+Google pair.
    fallback_ag = resolve_reviewer(replace(ag_inputs, subject_families=frozenset({"xai", "openai"})))
    assert fallback_ag.selected is None and {seat.family for seat in fallback_ag.quorum} == {"anthropic", "google"}

    _repo2, _shas2, ao_facts, _tasks2 = _make_branch_repo(
        tmp_path / "ao", monkeypatch, (_OPUS_TRAILER, "lu_machinery/a.py"), (_sol_trailer(), "lu_machinery/b.py"),
    )
    ao_inputs = ao_facts.resolver_inputs(
        risk="medium", review_profile="code", claude_account=HOST_ACCOUNT, structural=True,
    )
    # Google/xai outsider displaces Anthropic+OpenAI pair.
    ao_outsider = resolve_reviewer(ao_inputs)
    assert ao_outsider.selected is not None and ao_outsider.selected.family not in {"anthropic", "openai"}
    assert not ao_outsider.quorum
    # Excluding both outside families falls back to the Anthropic+OpenAI pair.
    fallback_ao = resolve_reviewer(replace(ao_inputs, subject_families=frozenset({"google", "xai"})))
    assert fallback_ao.selected is None and {seat.family for seat in fallback_ao.quorum} == {"anthropic", "openai"}


@pytest.mark.usefixtures("neon_code_review_on")
def test_low_tier_unchanged_on_anthropic_google_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Low tier keeps single unscoped non-author approval, while medium tier on the same commits uses the pair."""
    tasks = tmp_path / "tasks"
    write_task(tasks, task_id="author-0", agent="claude", model="claude-opus-5-6")
    write_task(tasks, task_id="author-1", agent="agy", model="gemini-4-neon-high")
    repo, (_anthropic_sha, google_sha), facts, _tasks = _make_branch_repo(
        tmp_path, monkeypatch,
        ("claude/author-0", "docs/a.md"),
        ("agy/author-1", "docs/b.md"),
    )
    tasks, comments, statuses = _bind_record_and_gate(
        monkeypatch, tmp_path, facts=facts, pr_files=[{"filename": "docs/a.md", "status": "modified"}],
    )
    # Low tier: single non-author Anthropic task is admitted, recorded unscoped, and approved.
    _check_dispatch(
        monkeypatch, repo.root, tasks, google_sha,
        agent="claude", model="claude-opus-5-6", task_id="low-reviewer", review_profile="code", risk="low",
        low_tier=True,
    )
    write_task(
        tasks, task_id="low-reviewer", agent="claude", model="claude-opus-5-6",
        worktree_base_sha=google_sha, review_profile="code", review_risk="low", reply=APPROVAL_REPLY,
    )
    recorder.record("low-reviewer", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert statuses == ["success"]
    assert lookup_verdict(comments, google_sha, "fleet", low_tier=True).state == "APPROVED"
    # Medium tier on the exact same Anthropic+Google branch takes the pair when OpenAI is excluded.
    med_inputs = facts.resolver_inputs(
        risk="medium", review_profile="code", claude_account=HOST_ACCOUNT, structural=True,
        safety_refused_families=frozenset({"openai"}),
    )
    assert mixed_family_review(med_inputs)
    assert {seat.family for seat in resolve_reviewer(med_inputs).quorum} == {"anthropic", "google"}


@pytest.mark.usefixtures("neon_code_review_on")
def test_ukrainian_profile_gets_no_new_pair_or_reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ukrainian profile and language lane never take the Anthropic+Google pair and fail closed without an eligible seat."""
    _repo, (_anthropic_sha, google_sha), facts, _tasks = _make_branch_repo(
        tmp_path, monkeypatch, (_OPUS_TRAILER, "lu_machinery/a.py"), (_NEON_TRAILER, "lu_machinery/b.py"),
    )
    # Plain code profile takes the Anthropic+Google pair when OpenAI is excluded.
    code_inputs = facts.resolver_inputs(
        risk="medium", review_profile="code", claude_account=HOST_ACCOUNT, structural=True,
        safety_refused_families=frozenset({"openai"}),
    )
    assert mixed_family_review(code_inputs)
    assert {seat.family for seat in resolve_reviewer(code_inputs).quorum} == {"anthropic", "google"}

    # Language-lane flag disables the pair even when review_profile="code": with Sol out and Astra/Grok
    # excluded from Ukrainian, Anthropic+Google has no independent Ukrainian seat -> fail closed.
    lane_inputs = facts.resolver_inputs(
        risk="medium", review_profile="code", claude_account=HOST_ACCOUNT, structural=True, language_lane=True,
    )
    assert not mixed_family_review(lane_inputs)
    lane_res = resolve_reviewer(lane_inputs)
    assert lane_res.selected is None and not lane_res.quorum

    # Ukrainian profile also rejects the pair and fails closed (no independent Ukrainian seat for Anthropic+Google).
    uk_inputs = facts.resolver_inputs(
        risk="medium", review_profile="ukrainian", claude_account=HOST_ACCOUNT, structural=True,
    )
    assert not mixed_family_review(uk_inputs)
    assert resolve_reviewer(uk_inputs).selected is None

    # Landing gate: code-profile Anthropic+Google pair approvals still cannot satisfy learner_content=True.
    t1 = "2026-11-21T00:00:01.000000+00:00"
    t2 = "2026-11-21T00:00:02.000000+00:00"
    c1 = {
        "body": build_comment(
            sha=google_sha, task_id="pair-a", started=t1, verdict="APPROVED", model="claude-opus-5-6",
            family="anthropic", reply="ok", author_models=["claude-opus-5-6", "gemini-4-neon-high"],
            scope_commits=[google_sha],
        ),
        "user": {"login": "fleet"}, "author_association": "MEMBER", "created_at": t1, "updated_at": t1,
    }
    c2 = {
        "body": build_comment(
            sha=google_sha, task_id="pair-g", started=t2, verdict="APPROVED", model="gemini-4-neon-high",
            family="google", reply="ok", author_models=["claude-opus-5-6", "gemini-4-neon-high"],
            scope_commits=[_anthropic_sha],
        ),
        "user": {"login": "fleet"}, "author_association": "MEMBER", "created_at": t2, "updated_at": t2,
    }
    assert lookup_verdict([c1, c2], google_sha, "fleet", low_tier=False, learner_content=False).state == "APPROVED"
    assert lookup_verdict([c1, c2], google_sha, "fleet", low_tier=False, learner_content=True).state == NEEDS_SEAT


@pytest.mark.usefixtures("neon_code_review_on")
def test_shared_commit_on_anthropic_google_still_requires_outsider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A commit co-authored by Anthropic and Google never splits into a pair and requires an outsider."""
    _repo, (_shared_sha,), facts, _tasks = _make_branch_repo(
        tmp_path, monkeypatch, (f"{_OPUS_TRAILER}\nX-Agent: {_NEON_TRAILER}", "lu_machinery/shared.py"),
    )
    assert facts.shared_commit
    facts = replace(facts, subject_families=frozenset({"openai"}))
    inputs = facts.resolver_inputs(
        risk="high", review_profile="infra", claude_account=HOST_ACCOUNT, structural=True,
    )
    # With OpenAI barred as subject family and Grok off, no outsider exists -> fail closed, never pair.
    res = resolve_reviewer(inputs)
    assert res.selected is None and not res.quorum
    assert "SHARED_COMMIT_NO_ELIGIBLE_OUTSIDER" in (res.fail_closed_reason or "")
    for agent, model in (("claude", "claude-opus-5-6"), ("agy", "gemini-4-neon-high")):
        with pytest.raises(ReviewAdmissionRefused, match="cannot partition"):
            resolve_and_admit(
                (agent,), model=model, mode="read-only", review_dispatch=True,
                review_profile="code", review_risk="high", review_facts=facts,
                review_subject_families=frozenset({"openai"}), claude_account=HOST_ACCOUNT,
            )


@pytest.mark.usefixtures("neon_code_review_on")
def test_verified_bot_commit_works_with_outsider_and_anthropic_google_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verified app-bot commits stay whole-head context for both the new Anthropic+Google pair and outsiders."""
    _repo, (anthropic_sha, google_sha), ag_facts, _tasks = _make_branch_repo(
        tmp_path / "ag", monkeypatch, (_OPUS_TRAILER, "lu_machinery/a.py"), (_NEON_TRAILER, "lu_machinery/b.py"),
    )
    bot_commit = recorder.CommitAttribution("f" * 40, VERIFIED_APP_BOT, VERIFIED_APP_BOT, authorship=VERIFIED_APP_BOT)
    ag_with_bot = replace(ag_facts, commits=(*ag_facts.commits, bot_commit))
    ag_res = resolve_reviewer(
        ag_with_bot.resolver_inputs(
            risk="high", review_profile="infra", claude_account=HOST_ACCOUNT, structural=True,
            safety_refused_families=frozenset({"openai"}),
        )
    )
    assert ag_res.selected is None and {seat.family for seat in ag_res.quorum} == {"anthropic", "google"}
    assert {scope.reviewer_family: scope.commits for scope in ag_res.review_scopes} == {
        "anthropic": (google_sha,), "google": (anthropic_sha,),
    }

    _repo2, _shas2, ao_facts, _tasks2 = _make_branch_repo(
        tmp_path / "ao", monkeypatch, (_OPUS_TRAILER, "lu_machinery/a.py"), (_sol_trailer(), "lu_machinery/b.py"),
    )
    ao_with_bot = replace(ao_facts, commits=(*ao_facts.commits, bot_commit))
    ao_res = resolve_reviewer(
        ao_with_bot.resolver_inputs(risk="medium", review_profile="code", claude_account=HOST_ACCOUNT, structural=True)
    )
    assert ao_res.selected is not None and ao_res.selected.family == "google" and not ao_res.quorum


def test_old_recorded_approvals_still_count_on_mixed_family_heads() -> None:
    """Existing whole-head outside approvals and recorded pair approvals continue to satisfy the landing gate."""
    head, c_a, c_o = "a" * 40, "b" * 40, "c" * 40
    t1 = "2026-11-21T00:00:01.000000+00:00"
    t2 = "2026-11-21T00:00:02.000000+00:00"

    def comment(body: str, stamp: str) -> dict[str, object]:
        return {
            "body": body, "user": {"login": "fleet"}, "author_association": "MEMBER",
            "created_at": stamp, "updated_at": stamp,
        }

    # 1. Whole-head Google approval on an Anthropic+OpenAI head (without shared_commit=yes) satisfies the gate.
    unscoped_google = comment(
        build_comment(
            sha=head, task_id="old-google", started=t1, verdict="APPROVED", model="gemini-4-neon-high",
            family="google", reply="ok", author_models=["claude-opus-5-6", current_sol()],
        ),
        t1,
    )
    verdict = lookup_verdict([unscoped_google], head, "fleet", low_tier=False)
    assert (verdict.state, verdict.task, verdict.family) == ("APPROVED", "old-google", "google")

    # 2. Old whole-head Sol approval on an Anthropic+Google head still counts.
    old_sol = comment(
        build_comment(
            sha=head, task_id="old-sol", started=t1, verdict="APPROVED", model=current_sol(),
            family="openai", reply="ok", author_models=["claude-opus-5-6", "gemini-4-neon-high"],
        ),
        t1,
    )
    verdict_sol = lookup_verdict([old_sol], head, "fleet", low_tier=False)
    assert (verdict_sol.state, verdict_sol.task, verdict_sol.family) == ("APPROVED", "old-sol", "openai")

    # 3. Old complete Anthropic+OpenAI pair approvals still count even though Google is eligible today.
    pair_a = comment(
        build_comment(
            sha=head, task_id="old-pair-a", started=t1, verdict="APPROVED", model="claude-opus-5-6",
            family="anthropic", reply="ok", author_models=["claude-opus-5-6", current_sol()], scope_commits=[c_o],
        ),
        t1,
    )
    pair_o = comment(
        build_comment(
            sha=head, task_id="old-pair-o", started=t2, verdict="APPROVED", model=current_sol(),
            family="openai", reply="ok", author_models=["claude-opus-5-6", current_sol()], scope_commits=[c_a],
        ),
        t2,
    )
    assert lookup_verdict([pair_a, pair_o], head, "fleet", low_tier=False).state == "APPROVED"
    # A single half of the pair without an outsider still stays NEEDS_SEAT.
    assert lookup_verdict([pair_a], head, "fleet", low_tier=False).state == NEEDS_SEAT


@pytest.mark.usefixtures("neon_code_review_on")
def test_browser_required_keeps_anthropic_openai_pair_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F1 (#4282): browser requirement excludes browserless Google across resolver, admission, checks, and recorder."""
    repo, (anthropic_sha, openai_sha), facts, _tasks = _make_branch_repo(
        tmp_path, monkeypatch, (_OPUS_TRAILER, "lu_machinery/a.py"), (_sol_trailer(), "lu_machinery/b.py"),
    )
    browser = frozenset({"browser"})
    google_cap = frozenset({"code_review"})
    bogus_cap = frozenset({"made-up-capability"})
    base_inputs = facts.resolver_inputs(risk="medium", review_profile="code", claude_account=HOST_ACCOUNT, structural=True)

    # 1. With browser required: resolver plans the Anthropic+OpenAI pair (Google lacks browser).
    browser_res = resolve_reviewer(replace(base_inputs, required_capabilities=browser))
    assert browser_res.selected is None and browser_res.fail_closed_reason is None
    assert {seat.family for seat in browser_res.quorum} == {"anthropic", "openai"}
    assert {scope.reviewer_family: scope.commits for scope in browser_res.review_scopes} == {
        "anthropic": (openai_sha,), "openai": (anthropic_sha,),
    }

    # Target admission admits both planned pair seats and refuses browserless Google.
    (admitted_claude,) = resolve_and_admit(
        ("claude",), model="claude-opus-5-6", mode="read-only", review_dispatch=True,
        review_profile="code", review_risk="medium", review_facts=facts,
        review_required_capabilities=browser, claude_account=HOST_ACCOUNT,
    )
    (admitted_astra,) = resolve_and_admit(
        ("codex",), model="gpt-6.3-astra", mode="read-only", review_dispatch=True,
        review_profile="code", review_risk="medium", review_facts=facts,
        review_required_capabilities=browser, claude_account=HOST_ACCOUNT,
    )
    assert (admitted_claude.recipient, admitted_astra.recipient) == ("claude", "codex")
    with pytest.raises(ReviewAdmissionRefused):
        resolve_and_admit(
            ("agy",), model="gemini-4-neon-high", mode="read-only", review_dispatch=True, review_attempt=True,
            review_profile="code", review_risk="medium", review_facts=facts,
            review_required_capabilities=browser, claude_account=HOST_ACCOUNT,
        )

    # Dispatch checks admit both pair seats and refuse browserless Google.
    tasks, comments, statuses = _bind_record_and_gate(monkeypatch, tmp_path, facts=facts)
    _check_dispatch(
        monkeypatch, repo.root, tasks, openai_sha,
        agent="claude", model="claude-opus-5-6", task_id="r-browser-claude",
        review_profile="code", risk="medium", required_capabilities=("browser",),
    )
    _check_dispatch(
        monkeypatch, repo.root, tasks, openai_sha,
        agent="codex", model="gpt-6.3-astra", effort="medium", task_id="r-browser-astra",
        review_profile="code", risk="medium", required_capabilities=("browser",),
    )
    with pytest.raises(dispatch_checks.RefusalError) as agy_refused:
        _check_dispatch(
            monkeypatch, repo.root, tasks, openai_sha,
            agent="agy", model="gemini-4-neon-high", task_id="r-browser-agy",
            review_profile="code", risk="medium", required_capabilities=("browser",),
        )
    assert agy_refused.value.refusal_reason == dispatch_checks.RefusalReason.REVIEW_REVIEWER_INELIGIBLE

    # Recording both pair verdicts approves the head.
    write_task(
        tasks, task_id="r-browser-claude", agent="claude", model="claude-opus-5-6",
        worktree_base_sha=openai_sha, review_profile="code", review_risk="medium",
        reply=APPROVAL_REPLY, review_required_capabilities=["browser"],
    )
    recorder.record("r-browser-claude", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert statuses == ["pending"]
    assert lookup_verdict(comments, openai_sha, "fleet", low_tier=False).state == NEEDS_SEAT

    write_task(
        tasks, task_id="r-browser-astra", agent="codex", model="gpt-6.3-astra", effort="medium",
        worktree_base_sha=openai_sha, review_profile="code", review_risk="medium",
        reply=APPROVAL_REPLY, review_required_capabilities=["browser"],
    )
    recorder.record("r-browser-astra", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert statuses == ["pending", "success"]
    verdict = lookup_verdict(comments, openai_sha, "fleet", low_tier=False)
    assert verdict.state == "APPROVED"
    publish_github._refuse_incomplete_seats(REPOSITORY, 42, openai_sha, None, tmp_path, {})
    publish_github._verify_open_pr_cross_family_approval(comments, openai_sha, "fleet")

    # 2. Opposite: without required capabilities, the same branch selects Google outsider and refuses the pair.
    plain_res = resolve_reviewer(base_inputs)
    assert plain_res.selected is not None and plain_res.selected.family == "google" and not plain_res.quorum
    for agent, model, effort in (("claude", "claude-opus-5-6", "high"), ("codex", "gpt-6.3-astra", "medium")):
        with pytest.raises(ReviewAdmissionRefused):
            resolve_and_admit(
                (agent,), model=model, mode="read-only", review_dispatch=True, review_attempt=True,
                review_profile="code", review_risk="medium", review_facts=facts, claude_account=HOST_ACCOUNT,
            )
        with pytest.raises(dispatch_checks.RefusalError, match=r"not outside the branch's author families|same family"):
            _check_dispatch(
                monkeypatch, repo.root, tasks, openai_sha,
                agent=agent, model=model, effort=effort, task_id=f"r-plain-{agent}",
                review_profile="code", risk="medium",
            )
        write_task(
            tasks, task_id=f"r-plain-{agent}", agent=agent, model=model, effort=effort,
            worktree_base_sha=openai_sha, review_profile="code", review_risk="medium", reply=APPROVAL_REPLY,
        )
        with pytest.raises(recorder.RecordError, match="reviewer family equals an author family"):
            recorder.record(f"r-plain-{agent}", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")

    # 3. A capability Google DOES have (code_review) does not open the pair anywhere.
    cap_res = resolve_reviewer(replace(base_inputs, required_capabilities=google_cap))
    assert cap_res.selected is not None and cap_res.selected.family == "google" and not cap_res.quorum
    (admitted_google_cap,) = resolve_and_admit(
        ("agy",), model="gemini-4-neon-high", mode="read-only", review_dispatch=True,
        review_profile="code", review_risk="medium", review_facts=facts,
        review_required_capabilities=google_cap, claude_account=HOST_ACCOUNT,
    )
    assert admitted_google_cap.recipient == "agy"
    _check_dispatch(
        monkeypatch, repo.root, tasks, openai_sha,
        agent="agy", model="gemini-4-neon-high", task_id="r-cap-agy",
        review_profile="code", risk="medium", required_capabilities=("code_review",),
    )
    for agent, model, effort in (("claude", "claude-opus-5-6", "high"), ("codex", "gpt-6.3-astra", "medium")):
        with pytest.raises(ReviewAdmissionRefused):
            resolve_and_admit(
                (agent,), model=model, mode="read-only", review_dispatch=True, review_attempt=True,
                review_profile="code", review_risk="medium", review_facts=facts,
                review_required_capabilities=google_cap, claude_account=HOST_ACCOUNT,
            )
        with pytest.raises(dispatch_checks.RefusalError, match=r"not outside the branch's author families|same family"):
            _check_dispatch(
                monkeypatch, repo.root, tasks, openai_sha,
                agent=agent, model=model, effort=effort, task_id=f"r-cap-{agent}",
                review_profile="code", risk="medium", required_capabilities=("code_review",),
            )
        write_task(
            tasks, task_id=f"r-cap-{agent}", agent=agent, model=model, effort=effort,
            worktree_base_sha=openai_sha, review_profile="code", review_risk="medium",
            reply=APPROVAL_REPLY, review_required_capabilities=["code_review"],
        )
        with pytest.raises(recorder.RecordError, match="reviewer family equals an author family"):
            recorder.record(f"r-cap-{agent}", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")

    # 4. Claiming a capability no seat advertises cannot sneak an author-family seat through.
    bogus_res = resolve_reviewer(replace(base_inputs, required_capabilities=bogus_cap))
    assert bogus_res.selected is None and not bogus_res.quorum
    for agent, model, effort in (("claude", "claude-opus-5-6", "high"), ("codex", "gpt-6.3-astra", "medium")):
        with pytest.raises(ReviewAdmissionRefused):
            resolve_and_admit(
                (agent,), model=model, mode="read-only", review_dispatch=True, review_attempt=True,
                review_profile="code", review_risk="medium", review_facts=facts,
                review_required_capabilities=bogus_cap, claude_account=HOST_ACCOUNT,
            )
        with pytest.raises(dispatch_checks.RefusalError, match="missing required capabilities"):
            _check_dispatch(
                monkeypatch, repo.root, tasks, openai_sha,
                agent=agent, model=model, effort=effort, task_id=f"r-bogus-{agent}",
                review_profile="code", risk="medium", required_capabilities=("made-up-capability",),
                require_review_verdict=False,
            )
        write_task(
            tasks, task_id=f"r-bogus-{agent}", agent=agent, model=model, effort=effort,
            worktree_base_sha=openai_sha, review_profile="code", review_risk="medium",
            reply=APPROVAL_REPLY, review_required_capabilities=["made-up-capability"],
        )
        with pytest.raises(recorder.RecordError, match="missing required capabilities"):
            recorder.record(f"r-bogus-{agent}", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
