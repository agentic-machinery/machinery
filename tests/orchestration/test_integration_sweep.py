"""Existing exact-head verdict cases ported from the product's same path."""

import pytest

from lu_machinery.orchestration import integration_sweep as sweep
from lu_machinery.review.record_cf_verdict import build_comment

SHA = "a" * 40
START = "2026-09-23T12:00:00.000001+00:00"


def comment(
    *,
    sha=SHA,
    task="review-one",
    started=START,
    verdict="APPROVED",
    login="fleet",
    association="MEMBER",
    edited=False,
    review_mode="cross_family",
    family="openai",
):
    body = build_comment(
        sha=sha,
        task_id=task,
        started=started,
        verdict=verdict,
        model="gpt-6.1-sol",
        family=family,
        reply="VERDICT: APPROVE",
        review_mode=review_mode,
    )
    return {
        "id": task,
        "body": body,
        "user": {"login": login},
        "author_association": association,
        "created_at": "2026-09-23T13:00:00Z",
        "updated_at": "2026-09-23T13:01:00Z" if edited else "2026-09-23T13:00:00Z",
    }


@pytest.mark.parametrize("mode", ["cross_family", "red_team"])
def test_review_mode_round_trip_and_legacy_marker(mode):
    item = comment(review_mode=mode)
    marker = sweep.parse_marker(item["body"])
    assert marker is not None
    assert marker.get("review_mode", "cross_family") == mode
    verdict = sweep.lookup_verdict([item], SHA, "fleet")
    assert verdict.state == "APPROVED"
    assert verdict.review_mode == mode


@pytest.mark.parametrize("mode", ["cross_family", "red_team"])
def test_unknown_reviewer_marker_never_approves(mode):
    assert sweep.lookup_verdict([comment(review_mode=mode, family="unknown")], SHA, "fleet").state == "unknown"


def test_latest_started_rejects_approval_then_rejection():
    rows = [
        comment(),
        comment(task="review-two", started="2026-09-23T12:00:01.000001+00:00", verdict="CHANGES_REQUESTED"),
    ]
    assert sweep.lookup_verdict(rows, SHA, "fleet").state == "CHANGES_REQUESTED"


@pytest.mark.parametrize("bad", ["edited", "malformed"])
def test_edited_or_unparseable_marker_makes_sha_unknown(bad):
    item = comment(edited=bad == "edited")
    if bad == "malformed":
        item["body"] = item["body"].replace("verdict=APPROVED", "verdict=MAYBE")
    assert sweep.lookup_verdict([item], SHA, "fleet").state == "unknown"


# Binding second review: Carbon, Sol, Opus after Muse retirement (C-5241/C-5245).
CARBON = "gemini-4-carbon-medium"
MUSE = "muse-wonder-full-1.0"


def record(*, task, model="gpt-6.1-sol", family="openai", verdict="APPROVED", second=False,
           authors=("claude-opus-5-5",), started=START, reply="VERDICT: APPROVE", **extra):
    body = build_comment(
        sha=SHA, task_id=task, started=started, verdict=verdict, model=model, family=family,
        reply=reply, author_models=authors, second_review=second, **extra,
    )
    return {
        "id": task, "body": body, "user": {"login": "fleet"}, "author_association": "MEMBER",
        "created_at": "2026-09-23T13:00:00Z", "updated_at": "2026-09-23T13:00:00Z",
    }


def carbon(verdict="APPROVED", **kwargs):
    return record(task="review-carbon", model=CARBON, family="google", verdict=verdict, second=True, **kwargs)


def opus(verdict="APPROVED", **kwargs):
    return record(task="review-opus", model="claude-opus-5-5", family="anthropic", verdict=verdict, second=True, **kwargs)


def test_one_review_of_record_approves_without_a_second_seat():
    """Defect class: a recorded exact-head review is held for a seat that no longer exists."""
    assert sweep.lookup_verdict([record(task="review-sol")], SHA, "fleet", second_review=True).state == "APPROVED"


def test_historical_second_review_approval_does_not_replace_the_reviewer_of_record():
    """Defect class: a historical Carbon approval is required, or stands in for the reviewer of record."""
    rows = [record(task="review-sol"), carbon()]
    assert sweep.lookup_verdict(rows, SHA, "fleet", second_review=True).state == "APPROVED"
    assert sweep.lookup_verdict([carbon()], SHA, "fleet").state == "needs-CF"


def test_second_review_alone_never_approves():
    """Defect class: Carbon's approval stands in for the missing reviewer of record."""
    for required in (True, False):
        verdict = sweep.lookup_verdict([carbon()], SHA, "fleet", second_review=required)
        assert verdict.state == "needs-CF"


@pytest.mark.parametrize("model", [CARBON, "gemini-4-hydrogen-medium", "gemini-4-hydrogen-xhigh"])
def test_untokened_carbon_approval_is_not_a_reviewer_of_record(model):
    """Defect class: an untokened record from a model with no catalog review role (Carbon, which
    has a historical second-review token, or Hydrogen, which has none) counts as the reviewer of
    record."""
    untokened = record(task="review-carbon", model=model, family="google")
    assert sweep.lookup_verdict([untokened], SHA, "fleet").state == "needs-CF"
    rows = [record(task="review-sol"), untokened]
    assert sweep.lookup_verdict(rows, SHA, "fleet", second_review=True).state == "APPROVED"
    # A prior Opus approval stays readable, but a new review cannot use the old seat.
    assert not sweep.reviews_of_record("claude-opus-5-5")
    assert sweep.reviews_of_record("claude-opus-5-6")
    ordinary = record(task="review-opus", model="claude-opus-5-5", family="anthropic")
    assert sweep.lookup_verdict([ordinary], SHA, "fleet").state == "APPROVED"
    assert sweep.lookup_verdict([record(task="review-sol"), ordinary], SHA, "fleet").state == "APPROVED"


def test_second_review_token_on_another_model_poisons_instead_of_approving():
    """Defect class: a forged token on a non-historical model parses as a second review."""
    forged = record(task="review-sol-2", model=CARBON, family="google", second=True)
    forged["body"] = forged["body"].replace(CARBON, "gemini-4-argon-medium")
    assert sweep.parse_marker(forged["body"]) is None
    rows = [record(task="review-sol"), forged]
    assert sweep.lookup_verdict(rows, SHA, "fleet", second_review=True).state == "unknown"


def test_second_review_rejection_stands_over_an_approval():
    """Defect class: a historical Carbon CHANGES_REQUESTED (or a timeout's BLOCKED) is outvoted."""
    for rejection in ("CHANGES_REQUESTED", "BLOCKED"):
        rows = [record(task="review-sol"), carbon(verdict=rejection)]
        assert sweep.lookup_verdict(rows, SHA, "fleet", second_review=True).state == rejection


def test_coverage_path_does_not_grow_a_second_seat():
    """Defect class: an item-denominator head is held for a second review."""
    def seat(task, model, family):
        return record(
            task=task, model=model, family=family, review_profile="ukrainian", sources_mcp_call_count=3,
            denominator=("i1",), coverage=("i1",),
        )

    rows = [seat("review-uk-g", "gemini-3.8-flash-high", "google"), seat("review-uk-o", "gpt-6.1-sol", "openai")]
    assert sweep.lookup_verdict(rows, SHA, "fleet").state == "APPROVED"
    assert sweep.lookup_verdict(rows, SHA, "fleet", second_review=True).state == "APPROVED"
    assert sweep.lookup_verdict([*rows, carbon()], SHA, "fleet").state == "APPROVED"
    assert sweep.lookup_verdict([*rows, record(task="review-sol-second", second=True)], SHA, "fleet").state == "APPROVED"


def test_author_family_does_not_add_a_second_seat():
    """Defect class: author families hold a head for a second reviewer that is no longer required."""
    rows = [record(task="review-sol", authors=("gemini-4-carbon-medium",))]
    assert sweep.lookup_verdict(rows, SHA, "fleet", second_review=True).state == "APPROVED"
    assert sweep.lookup_verdict([*rows, opus(authors=("gemini-4-carbon-medium",))], SHA, "fleet").state == "APPROVED"
    sol = record(task="review-sol-second", authors=("gemini-4-carbon-medium",), second=True)
    assert sweep.lookup_verdict([*rows, sol], SHA, "fleet").state == "APPROVED"
    reused = record(task="review-sol", authors=("gemini-4-carbon-medium",), second=True,
                    started="2026-09-23T12:00:00.000002+00:00")
    assert sweep.lookup_verdict([*rows, reused], SHA, "fleet").state == "APPROVED"
    every = (MUSE, "gemini-4-carbon-medium", "grok-4.7", "claude-opus-5-5", "gpt-6.1-sol")
    assert sweep.lookup_verdict([record(task="review-sol", authors=every)], SHA, "fleet").state == "APPROVED"


def test_unattested_authors_do_not_add_a_second_seat():
    """Defect class: a record with no author attestation is held for a second review."""
    rows = [record(task="review-sol", authors=())]
    assert sweep.lookup_verdict(rows, SHA, "fleet", second_review=True).state == "APPROVED"


def test_head_that_needs_no_second_review_is_unchanged():
    """Defect class: reading a historical second-review approval changes an ordinary PR."""
    assert sweep.lookup_verdict([record(task="review-sol")], SHA, "fleet").state == "APPROVED"
    rows = [record(task="review-sol"), carbon()]
    assert sweep.lookup_verdict(rows, SHA, "fleet").state == "APPROVED"


@pytest.mark.parametrize("repository", ["unit/public", "learn-ukrainian/machinery"])
def test_readiness_report_does_not_hold_a_security_pr_for_carbon(monkeypatch, repository):
    """Defect class: the read-only landing report holds a reviewed head for a second seat."""
    seen = []
    real = sweep.lookup_verdict

    def spy(*args, **kwargs):
        seen.append(real(*args, **kwargs))
        return seen[-1]

    class Adapter:
        def list_open_prs(self, _repository):
            return [{"number": 1, "headRefOid": SHA}]

        def identity(self):
            return "fleet"

        def comments(self, _repository, _number):
            return [record(task="review-sol")]

        def pr_file_rows(self, _repository, _number):
            return [{"filename": "lu_machinery/publish/github.py", "status": "modified"}]

        def queue_membership(self, _repository, _pr):
            return False

    monkeypatch.setattr(sweep, "lookup_verdict", spy)
    monkeypatch.setattr(sweep, "changes_learner_content", lambda _paths, *_a, **_kw: False)
    monkeypatch.setattr(sweep, "classify_pr", lambda pr, verdict, **_: verdict)
    sweep.run(Adapter(), repository)
    assert [verdict.state for verdict in seen] == ["APPROVED"]


@pytest.mark.parametrize("repository", ["learn-ukrainian/machinery", "learn-ukrainian/learn-ukrainian.github.io"])
@pytest.mark.parametrize("tokened", [True, False])
def test_carbon_rejection_blocks_even_with_p3_only_findings(repository, tokened):
    """A historical Carbon rejection still blocks, including when the reply lists only P3 findings."""
    import json

    reply = json.dumps({
        "schema_version": "code-review-findings.v1",
        "overall": {"correctness": "incorrect", "explanation": "Minor finding remains.", "confidence": 0.9},
        "findings": [{
            "id": "F1", "title": "Minor finding", "body": "A minor finding remains.",
            "priority": "P3", "confidence": 0.9, "category": "correctness",
            "location": {"path": "lu_machinery/publish/github.py", "start_line": 1, "end_line": 1, "claim_type": "present"},
            "verbatim": "unit", "why_wrong": "Minor defect.", "smallest_fix": "Correct it.", "sources": ["none"],
        }],
    })
    rejection = record(task="review-carbon", model=CARBON, family="google", verdict="CHANGES_REQUESTED",
                       reply=reply, second=tokened)
    assert sweep.lookup_verdict(
        [record(task="review-sol"), rejection], SHA, "fleet", second_review=True, repository=repository,
    ).state == "CHANGES_REQUESTED"


def test_parse_marker_accepts_effort_and_rejects_mismatched_effort_header():
    """Defect class: parse_marker rejects valid effort=<level> / Reviewer effort header, accepts a
    mismatched or spoofed Reviewer effort header, or breaks legacy verdicts without effort."""
    # Legacy comment without effort still parses cleanly.
    legacy = record(task="review-legacy")
    legacy_marker = sweep.parse_marker(legacy["body"])
    assert legacy_marker is not None and "effort" not in legacy_marker

    # New comments with valid effort levels parse and expose marker["effort"].
    for level in ("high", "medium", "low", "xhigh", "thinking-high", "unknown"):
        item = record(task=f"review-{level}", effort=level)
        parsed = sweep.parse_marker(item["body"])
        assert parsed is not None and parsed["effort"] == level
        assert sweep.lookup_verdict([item], SHA, "fleet").state == "APPROVED"

    # Mismatched header vs marker, missing header, duplicate header, or spoofed header on legacy comment are rejected.
    with_effort = record(task="review-mismatch", effort="high")["body"]
    assert sweep.parse_marker(with_effort.replace("Reviewer effort: high\n", "Reviewer effort: low\n")) is None
    assert sweep.parse_marker(with_effort.replace("Reviewer effort: high\n", "")) is None
    assert sweep.parse_marker(
        with_effort.replace("Reviewer effort: high\n", "Reviewer effort: high\nReviewer effort: high\n")
    ) is None
    spoofed_legacy = legacy["body"].replace("Review score: absent\n", "Reviewer effort: high\nReview score: absent\n")
    assert sweep.parse_marker(spoofed_legacy) is None


def test_english_fleet_repo_content_skips_ukrainian_quorum(monkeypatch):
    """Defect class: Ukrainian quorum demanded for a non-Ukrainian repository (#2100)."""
    from lu_machinery.ci.deploy_paths import DeployPaths
    from lu_machinery.orchestration import fleet_repos

    policy = DeployPaths(
        content_path_prefixes=("curriculum/", "data/", "registry/", "site/src/content/", "site/src/data/"),
        site_code_path_exceptions=frozenset(),
        site_code_path_prefixes=("site/",),
    )
    # Non-Ukrainian repositories must return False without touching product_root or deploy_paths.
    monkeypatch.setattr(
        sweep,
        "load_deploy_paths",
        lambda **_kw: (_ for _ in ()).throw(sweep.DeployPathsError("product policy absent")),
    )
    kube_dojo_paths = [
        "src/content/docs/prerequisites/philosophy-design/module-1.1-why-kubernetes-won.md",
        "docs/citation-seeds/prerequisites-philosophy-design-module-1.1-why-kubernetes-won.json",
        "curriculum/l2-uk-en/a1/01.md",
        "data/foo.json",
    ]
    catalog = fleet_repos.load_fleet_repos()
    non_ukrainian = [repo for repo in catalog.values() if repo.admission_policy is None and repo.role != "public-monorepo"]
    assert non_ukrainian
    for repo in non_ukrainian:
        for identifier in (repo.key, *repo.slugs):
            assert sweep.changes_learner_content(kube_dojo_paths, repository=identifier) is False
            assert sweep.requires_ukrainian_behavior_receipt(kube_dojo_paths, repository=identifier) is False

    # End-to-end: an English kube-dojo PR with one outside-family APPROVE is APPROVED, not NEEDS_SEAT.
    approve = comment(family="anthropic")
    learner = sweep.changes_learner_content(kube_dojo_paths[:2], repository="kube-dojo/kube-dojo.github.io")
    assert learner is False
    assert sweep.lookup_verdict([approve], SHA, "fleet", learner_content=learner, low_tier=False).state == "APPROVED"

    # Learn Ukrainian keeps its existing content prefixes and metadata-only exemptions.
    monkeypatch.setattr(sweep, "product_root", lambda: sweep.Path("/product-fixture"))
    monkeypatch.setattr(sweep, "load_deploy_paths", lambda **_kw: policy)
    for product_id in ("public", "learn-ukrainian/learn-ukrainian.github.io"):
        assert sweep.changes_learner_content(["curriculum/l2-uk-en/a1/01.md"], repository=product_id) is True
        assert sweep.changes_learner_content(["registry/lexicon/atlas-runtime-release.json"], repository=product_id) is False
        assert sweep.changes_learner_content(["scripts/example.py"], repository=product_id) is False


def test_unknown_repo_fails_closed_to_ukrainian_quorum(monkeypatch, tmp_path):
    """Control class: silent quorum bypass for an unresolved repository (#2100)."""
    import json
    import subprocess

    from lu_machinery.opsec import prepublish as gate
    from lu_machinery.orchestration import fleet_repos
    from lu_machinery.orchestration import merge_queue_keeper as keeper
    from lu_machinery.publish import github as publisher

    paths = ["src/content/docs/prerequisites/philosophy-design/module-1.1-why-kubernetes-won.md"]
    for bad_repo in (
        None,
        "",
        "   ",
        "unknown/repo",
        "github.com/kube-dojo/kube-dojo.github.io",
        "ghe.example/kube-dojo/kube-dojo.github.io",
        "kube-dojo\u200b",
    ):
        assert sweep.changes_learner_content(paths, repository=bad_repo) is True
        assert sweep.changes_learner_content(["README.md"], repository=bad_repo) is True
        assert sweep.requires_ukrainian_behavior_receipt(paths, repository=bad_repo) is True

    # F1: non-github.com host destinations must not strip the host and match a registered public slug.
    assert keeper._classifier_repository("ghe.example/kube-dojo/kube-dojo.github.io") is None
    assert keeper._classifier_repository("github.com/kube-dojo/kube-dojo.github.io") == "kube-dojo/kube-dojo.github.io"
    readme_row = {"filename": "README.md", "status": "modified"}

    def ghe_runner(argv, **_kw):
        endpoint = argv[4]
        payload = {"files": [readme_row]} if "/compare/" in endpoint else [[readme_row]]
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

    ghe_dest = "ghe.example/kube-dojo/kube-dojo.github.io"
    assert publisher._pr_create_tier(
        ghe_runner, ghe_dest, "kube-dojo/kube-dojo.github.io", "main", "feat/readme", tmp_path, {},
    ) == "ukrainian-content"
    assert publisher._pr_edit_tier(
        ghe_runner, ghe_dest, "kube-dojo/kube-dojo.github.io", 1, tmp_path, {},
    ) == "ukrainian-content"

    # An unreadable fleet catalog also fails closed even for a registered key.
    monkeypatch.setattr(
        fleet_repos,
        "load_fleet_repos",
        lambda *_a, **_kw: (_ for _ in ()).throw(fleet_repos.FleetRepoError("catalog unreadable")),
    )
    assert sweep.changes_learner_content(paths, repository="kube-dojo") is True

    # F2: when strict fleet resolution fails closed on a recorder-disabled repo with no verdict
    # markers (lookup_verdict -> needs-CF), pr-merge must refuse rather than fall through.
    monkeypatch.setattr(
        gate,
        "catalog",
        lambda: {
            "public": {"github": "unit/public", "default": True, "verdict_recorder": True},
            "hramatka": {"github": "learn-ukrainian/hramatka", "default": False, "verdict_recorder": False},
        },
    )

    def hramatka_runner(argv, **_kw):
        endpoint = argv[4]
        if endpoint.startswith("user"):
            payload: object = {"login": "fleet"}
        elif "/comments" in endpoint:
            payload = [[]]
        else:
            payload = [[{"filename": "lu_machinery/common/example.py", "status": "modified"}]]
        return subprocess.CompletedProcess(argv, 0, json.dumps(payload), "")

    with pytest.raises(gate.PublishBlocked, match="no cross-family APPROVE"):
        publisher._refuse_incomplete_seats(
            "github.com/learn-ukrainian/hramatka", 1, SHA, hramatka_runner, tmp_path, {},
        )

    # End-to-end: an unresolved repository requires Ukrainian seats and cannot pass on one code APPROVE.
    approve = comment(family="anthropic")
    learner = sweep.changes_learner_content(paths, repository="unknown/repo")
    assert sweep.lookup_verdict([approve], SHA, "fleet", learner_content=learner, low_tier=False).state == sweep.NEEDS_SEAT


def test_parse_marker_accepts_withheld_approved_residuals_and_refuses_misplaced_ones():
    """Defect class: integration_sweep.parse_marker either rejects valid Residuals: lines on withheld APPROVED
    comments (breaking critical approvals with carried P2s) or admits Residuals: lines injected into rejections,
    non-withheld header prefixes, duplicate lines, or malformed text (#2540 F5)."""
    withheld_approved = record(
        task="review-withheld-ok",
        verdict="APPROVED",
        withheld_findings=2,
        residuals=(("F1", "P2"), ("F2", "P1")),
    )
    assert "Residuals: F1 (P2), F2 (P1)\n" in withheld_approved["body"]
    assert sweep.parse_marker(withheld_approved["body"]) is not None
    assert sweep.lookup_verdict([withheld_approved], SHA, "fleet").state == "APPROVED"

    # Negative controls: Residuals: is never accepted on a withheld rejection, in a non-withheld header prefix,
    # repeated twice, or carrying arbitrary prose / invalid priorities.
    withheld_rejected = record(
        task="review-withheld-rej",
        verdict="CHANGES_REQUESTED",
        withheld_findings=1,
    )
    injected_rejected = {
        **withheld_rejected,
        "body": withheld_rejected["body"].replace(
            "Findings are held privately.\n\n",
            "Findings are held privately.\n\nResiduals: F1 (P2)\n\n",
        ),
    }
    assert sweep.parse_marker(injected_rejected["body"]) is None
    assert sweep.lookup_verdict([injected_rejected], SHA, "fleet").state == "unknown"

    non_withheld = record(task="review-full", verdict="APPROVED")
    injected_prefix = {
        **non_withheld,
        "body": non_withheld["body"].replace(
            "Task id: review-full\n\n",
            "Task id: review-full\nResiduals: F1 (P2)\n\n",
        ),
    }
    assert sweep.parse_marker(injected_prefix["body"]) is None

    duplicate_residuals = {
        **withheld_approved,
        "body": withheld_approved["body"].replace(
            "Residuals: F1 (P2), F2 (P1)\n\n",
            "Residuals: F1 (P2), F2 (P1)\nResiduals: F3 (P3)\n\n",
        ),
    }
    assert sweep.parse_marker(duplicate_residuals["body"]) is None

    malformed_residuals = {
        **withheld_approved,
        "body": withheld_approved["body"].replace(
            "Residuals: F1 (P2), F2 (P1)\n\n",
            "Residuals: F1 (P9)\n\n",
        ),
    }
    assert sweep.parse_marker(malformed_residuals["body"]) is None

    for bad_line in (
        "residuals: F1 (P2)",
        "Residuals:F1 (P2)",
        "Residuals: ",
        "Residuals: Authorship: verified_app_bot",
        f"Residuals: {'a' * 65} (P2)",
    ):
        tampered = {
            **withheld_approved,
            "body": withheld_approved["body"].replace("Residuals: F1 (P2), F2 (P1)", bad_line),
        }
        assert sweep.parse_marker(tampered["body"]) is None, f"should reject tampered line {bad_line!r}"

    # Misplaced Residuals: inside a withheld comment (before Withheld findings, missing count/privacy notice,
    # or missing blank-line footer delimiters) must fail closed.
    misplaced_cases = (
        (
            "before_withheld_block",
            withheld_approved["body"]
            .replace("\nResiduals: F1 (P2), F2 (P1)\n", "\n")
            .replace("Task id: review-withheld-ok\n", "Task id: review-withheld-ok\nResiduals: F1 (P2), F2 (P1)\n"),
        ),
        (
            "missing_withheld_count",
            withheld_approved["body"].replace("Withheld findings: 2\n", ""),
        ),
        (
            "missing_privacy_notice",
            withheld_approved["body"].replace("Findings are held privately.\n", ""),
        ),
        (
            "missing_blank_after_privacy",
            withheld_approved["body"].replace(
                "Findings are held privately.\n\nResiduals: F1 (P2), F2 (P1)\n",
                "Findings are held privately.\nResiduals: F1 (P2), F2 (P1)\n",
            ),
        ),
        (
            "missing_blank_before_marker",
            withheld_approved["body"].replace(
                "Residuals: F1 (P2), F2 (P1)\n\n<!-- cf-verdict",
                "Residuals: F1 (P2), F2 (P1)\n<!-- cf-verdict",
            ),
        ),
        (
            "missing_blank_before_withheld_count",
            withheld_approved["body"].replace("\n\nWithheld findings: 2\n", "\nWithheld findings: 2\n"),
        ),
    )
    for label, bad_body in misplaced_cases:
        assert sweep.parse_marker(bad_body) is None, f"should reject misplaced residuals ({label})"


def test_parse_marker_withheld_approved_residuals_with_header_keywords_and_colons_roundtrip():
    """Defect class: integration_sweep.parse_marker header keyword and statement scans misclassify valid
    colon-bearing or keyword-bearing finding IDs on a withheld APPROVED comment's Residuals: line,
    breaking parse_marker and lookup_verdict (#2540 F5)."""
    import random

    from lu_machinery.review.record_cf_verdict import _RESIDUAL_ID

    keywords = (
        "Authorship",
        "Historical",
        "Unknown",
        "author",
        "Review",
        "VERDICT",
        "Sources",
        "Withheld",
        "Authored",
        "Author",
        "Reviewer",
        "Residuals",
        "head",
        "Task",
        "Denominator",
        "Coverage",
        "Chunk",
        "Second",
        "Shared",
        "SECURITY_VERDICT",
    )
    priorities = ("P0", "P1", "P2", "P3")
    generated_ids: list[str] = []
    for kw in keywords:
        for variant in (kw, kw.lower(), kw.upper(), kw.swapcase()):
            generated_ids.extend((
                f"{variant}:docs",
                f"ns.{variant}:1",
                f"{variant}:",
            ))

    rng = random.Random(2540)
    first_chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    body_chars = first_chars + "._:-"
    for idx in range(40):
        kw = rng.choice(keywords)
        kw_cased = "".join(ch.upper() if rng.random() < 0.5 else ch.lower() for ch in kw)
        prefix = rng.choice(["", f"{rng.choice(first_chars)}."])
        tail_len = rng.randint(0, max(0, 64 - len(prefix) - len(kw_cased) - 1))
        tail = "".join(rng.choice(body_chars) for _ in range(tail_len))
        candidate = f"{prefix}{kw_cased}:{tail}"[:64]
        assert _RESIDUAL_ID.fullmatch(candidate) is not None, f"generated invalid id {candidate!r}"
        generated_ids.append(candidate)
        if idx == 0:
            generated_ids.append("a")
            generated_ids.append("A" + ":b" * 31 + "x")

    # Single-ID round-trip across every generated keyword/colon shape and priority.
    for index, finding_id in enumerate(generated_ids):
        assert _RESIDUAL_ID.fullmatch(finding_id) is not None
        priority = priorities[index % len(priorities)]
        item = record(
            task=f"review-kw-{index}",
            verdict="APPROVED",
            withheld_findings=1,
            residuals=((finding_id, priority),),
        )
        assert f"Residuals: {finding_id} ({priority})\n" in item["body"]
        assert sweep.parse_marker(item["body"]) is not None, f"parse_marker rejected {finding_id!r}"
        assert sweep.lookup_verdict([item], SHA, "fleet").state == "APPROVED", f"lookup_verdict failed for {finding_id!r}"

    # Multi-ID round-trip across header statement variants (app_bot, red_team + unknown_history, effort).
    combo_residuals = (
        ("Authorship:docs", "P2"),
        ("Review:mode", "P2"),
        ("VERDICT:APPROVED", "P1"),
        ("Sources:mcp", "P3"),
        ("Residuals:nested", "P0"),
    )
    for label, extra in (
        ("cross_family", {"effort": "high"}),
        ("app_bot", {"app_bot": True}),
        ("red_team_unknown_history", {"review_mode": "red_team", "unknown_history": ("b" * 40,)}),
    ):
        item = record(
            task=f"review-combo-{label}",
            verdict="APPROVED",
            withheld_findings=len(combo_residuals),
            residuals=combo_residuals,
            **extra,
        )
        assert sweep.parse_marker(item["body"]) is not None, f"parse_marker rejected {label}"
        assert sweep.lookup_verdict([item], SHA, "fleet").state == "APPROVED", f"lookup_verdict failed for {label}"
