"""The mixed-family review pair sets: one definition, and every family on a critical seat."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime
from itertools import combinations
from pathlib import Path

import lu_machinery
from lu_machinery.identity import resolve_author_family
from lu_machinery.orchestration.integration_sweep import NEEDS_COVERAGE, NEEDS_SEAT, _mixed_pair_pending, lookup_verdict
from lu_machinery.review.model_catalog import load_model_catalog
from lu_machinery.review.record_cf_verdict import build_comment
from lu_machinery.review.reviewer_resolver import MIXED_REVIEW_SETS, is_mixed_family_set
from tests.helpers import current_sol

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
    assert lookup_verdict([partial, legacy], head, "fleet", low_tier=False).state == NEEDS_SEAT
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
