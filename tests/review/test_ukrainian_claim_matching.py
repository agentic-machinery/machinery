"""Regression tests for machinery#3003: Ukrainian claim normalization, non-language prose exclusion and pending count."""

from __future__ import annotations

import hashlib
import json

import pytest

from lu_machinery.orchestration import integration_sweep as sweep
from lu_machinery.review import record_cf_verdict as recorder
from lu_machinery.review.review_contract import (
    captured_sources_events,
    validate_ukrainian_reply_claims,
)
from lu_machinery.review.review_lineage import LineageRefused, ReviewRun, check_lineage
from tests.agent_runtime.product_roots import agent_runtime_roots as agent_runtime_roots
from tests.helpers.codex_exec_stream import jsonl
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.review.record_support import SHA, setup_record, task, write_task
from tests.review.record_support import recorder_matcher as recorder_matcher

_FIVE_WORDS = ("мова", "слово", "читання", "сторінка", "історія")


def _rev5e_relay_capture_bytes() -> tuple[bytes, int]:
    """Reproduce the 12-event retained Claude Sources relay capture from c0c81-pr1-rev5e (#3003)."""
    verify_words_text = (
        "13 analyses (5 distinct lemmas)\n\n"
        "Batch verification: 5 words\n\n"
        "Found: 5/5\n\n"
        "- **мова** — FOUND (1 analysis (1 distinct lemma)): мова(noun)\n"
        "- **слово** — FOUND (3 analyses (1 distinct lemma)): слово(noun), слово(noun), слово(noun)\n"
        "- **читання** — FOUND (7 analyses (1 distinct lemma)): читання(noun), читання(noun), читання(noun)\n"
        "- **сторінка** — FOUND (1 analysis (1 distinct lemma)): сторінка(noun)\n"
        "- **історія** — FOUND (1 analysis (1 distinct lemma)): історія(noun)"
    )
    shadow_clean = json.dumps(
        {
            "matches_russian": False,
            "russian_lemma": None,
            "ukrainian_alternative": None,
            "confidence": 0.0,
        },
        indent=2,
    )
    events = [
        {
            "tool": "verify_words",
            "arguments": {"words": list(_FIVE_WORDS)},
            "result": {
                "content": [{"type": "text", "text": verify_words_text}],
                "isError": False,
            },
        },
        *(
            {
                "tool": "check_russian_shadow",
                "arguments": {"word": word},
                "result": {
                    "content": [{"type": "text", "text": shadow_clean}],
                    "isError": False,
                },
            }
            for word in _FIVE_WORDS
        ),
        {
            "tool": "verify_stress",
            "arguments": {"word": "читання"},
            "result": {
                "content": [{"type": "text", "text": "читання — ok: чита\u0301ння"}],
                "isError": False,
            },
        },
        {
            "tool": "verify_stress",
            "arguments": {"word": "сторінка"},
            "result": {
                "content": [{"type": "text", "text": "сторінка — ok: сторі\u0301нка"}],
                "isError": False,
            },
        },
        {
            "tool": "query_cefr_level",
            "arguments": {"word": "сторінка"},
            "result": {
                "content": [{"type": "text", "text": "сторінка (A1, іменник)"}],
                "isError": False,
            },
        },
        {
            "tool": "query_ulif_records",
            "arguments": {"words": ["читання"], "detail": "compact"},
            "result": {
                "content": [
                    {
                        "type": "text",
                        # Deliberately ASCII-escaped JSON (\uXXXX) as default json.dumps emits.
                        "text": json.dumps(
                            {
                                "word": "читання",
                                "canonical_headword": "чита\u0301ння",
                                "grammatical_label": "іменник середнього роду",
                            },
                            ensure_ascii=True,
                        ),
                    }
                ],
                "isError": False,
            },
        },
        {
            "tool": "verify_words",
            "arguments": {"words": ["біографії", "фольклор"]},
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "6 analyses (2 distinct lemmas)\n\n"
                            "Batch verification: 2 words\n\n"
                            "Found: 2/2\n\n"
                            "- **біографії** — FOUND (4 analyses (1 distinct lemma)): біографія(noun)\n"
                            "- **фольклор** — FOUND (2 analyses (1 distinct lemma)): фольклор(noun)"
                        ),
                    }
                ],
                "isError": False,
            },
        },
        {
            "tool": "check_russian_shadow",
            "arguments": {"word": "фольклор"},
            "result": {
                "content": [{"type": "text", "text": shadow_clean}],
                "isError": False,
            },
        },
    ]
    assert len(events) == 12
    return jsonl(*events).encode("utf-8"), len(events)


def _code_review_approval_reply(explanation: str) -> str:
    return json.dumps(
        {
            "schema_version": "code-review-findings.v1",
            "overall": {
                "correctness": "correct",
                "confidence": 0.96,
                "review_complete": True,
                "explanation": explanation,
            },
            "findings": [],
        },
        ensure_ascii=False,
    )


@pytest.mark.usefixtures("configured_roots", "agent_runtime_roots", "recorder_matcher")
def test_rev5e_tool_backed_explanation_and_relay_capture_recorded(monkeypatch, tmp_path):
    """Defect class (machinery#3003 AC-01): a Ukrainian-profile approval whose explanation only
    restates its own captured verify_words and check_russian_shadow relay results is falsely
    refused with UKRAINIAN_CLAIMS_UNSUPPORTED / claim_not_in_captured_output.
    """
    tasks, comments, calls = setup_record(monkeypatch, tmp_path, families={"google"})
    statuses: list[dict] = []
    monkeypatch.setattr(recorder, "post_commit_status", lambda **kwargs: statuses.append(kwargs))

    task_id = "c0c81-pr1-rev5e"
    nonce = "e" * 32
    capture_bytes, event_count = _rev5e_relay_capture_bytes()
    log_dir = tasks / "logs"
    log_dir.mkdir(exist_ok=True)
    (log_dir / f"{task_id}.{nonce}.sources.jsonl").write_bytes(capture_bytes)

    explanation = (
        f"APPROVE at exact head {SHA}. No blocking findings.\n\n"
        "Language check: verify_words found five common words "
        "(мова, слово, читання, сторінка, історія); "
        "check_russian_shadow returned no match (matches_russian: false, confidence 0.0) for each."
    )
    write_task(
        tasks,
        task_id=task_id,
        reply=_code_review_approval_reply(explanation),
        review_profile="ukrainian",
        sources_mcp_call_count=event_count,
        run_nonce=nonce,
        agent="claude",
        model="claude-opus-5-5",
        write_boundary={
            "status": "ran",
            "canary_passed": True,
            "sources": {
                "completed": event_count,
                "capture_sha256": hashlib.sha256(capture_bytes).hexdigest(),
            },
        },
    )

    published = recorder.record(task_id, pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert published["verdict"] == "APPROVED"
    assert calls["posts"] == 1
    assert len(comments) == 1
    assert statuses[-1]["state"] == "success"
    assert sweep.lookup_verdict(comments, SHA, "fleet", learner_content=True).state == "APPROVED"


@pytest.mark.usefixtures("configured_roots", "agent_runtime_roots")
def test_claim_matcher_normalizes_cyrillic_nfc_nfd_stress_whitespace_and_json_escapes():
    """Defect class (machinery#3003 AC-01): valid captured Sources claims fail matching on Unicode
    NFC/NFD Cyrillic differences, combining stress marks, whitespace runs or \\uXXXX JSON escapes,
    while wrong stress, unstressed-backing-stressed, detached marks or escaped quotes must still fail closed.
    """
    nfd_output = "і\u0308сторія — FOUND; мо\u0301и\u0306 — FOUND"
    relay_trace = jsonl(
        {
            "tool": "query_ulif_records",
            "arguments": {"words": ["читання"]},
            "result": {
                "content": [
                    {
                        "type": "text",
                        # ASCII-escaped JSON with combining acute accent U+0301 and Cyrillic.
                        "text": json.dumps(
                            {
                                "word": "читання",
                                "canonical_headword": "чита\u0301ння",
                                "label": "іменник  середнього\u00a0роду",
                            },
                            ensure_ascii=True,
                        ),
                    }
                ],
                "isError": False,
            },
        },
        {
            "tool": "verify_stress",
            "arguments": {"word": "замок"},
            "result": {
                "content": [{"type": "text", "text": "замок — ok: замо\u0301к"}],
                "isError": False,
            },
        },
        {
            "tool": "verify_words",
            "arguments": {"words": ["їсторія", "читання"]},
            "result": {
                "content": [{"type": "text", "text": nfd_output + "\n- **читання** — FOUND"}],
                "isError": False,
            },
        },
        {
            "tool": "verify_word",
            "arguments": {"word": "замок"},
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": 'VESUM: за \u0301мок; {"note": "\\"pos\\": \\"noun\\"", "raw": "\\\\u0447"}',
                    }
                ],
                "isError": False,
            },
        },
    )
    events = captured_sources_events(relay_trace, trusted_relay=True)

    # Positive normalization cases: JSON \uXXXX decoding, unstressed claim matching stressed ULIF,
    # stress tone U+0341 -> U+0301, NFC vs NFD Cyrillic, collapsed whitespace/NBSP.
    valid_sources = "; ".join(
        [
            '"canonical_headword": "чита\u0301ння"',
            '"canonical_headword": "читання"',
            '"canonical_headword": "чита\u0341ння"',
            '"label": "іменник середнього роду"',
            "їсторія — FOUND",
            "мо\u0301й — FOUND",
            "замок — ok: замо\u0301к",
            "замок — ok: замок",
        ]
    )
    valid_reply = "VERDICT: APPROVE\n```json\n" + json.dumps(
        {"summary": "All checked forms match captured output.", "sources": valid_sources},
        ensure_ascii=False,
    ) + "\n```\n"
    _, valid_result = validate_ukrainian_reply_claims(valid_reply, tool_events=events)
    assert valid_result.claims_unsupported == 0, valid_result.dropped_claims

    # Negative fail-closed controls: wrong stress, detached stress mark, escaped backslash, escaped quote.
    for bad_source in (
        "замок — ok: за\u0301мок",  # wrong stress position (castle vs lock)
        "VESUM: за\u0301мок",  # detached mark 'за \u0301мок' must not match attached 'за\u0301мок'
        '"raw": "ч"',  # double-escaped \\u0447 must not decode to Cyrillic 'ч'
        '"pos": "noun"',  # escaped JSON quotes inside string must not unescape
        "- **чита\u0301ння** — FOUND",  # stressed claim must not match unstressed verify_words bullet
    ):
        bad_reply = "VERDICT: APPROVE\n```json\n" + json.dumps(
            {"summary": "Checked.", "sources": bad_source},
            ensure_ascii=False,
        ) + "\n```\n"
        _, bad_result = validate_ukrainian_reply_claims(bad_reply, tool_events=events)
        assert bad_result.claims_unsupported == 1, bad_source
        assert bad_result.dropped_claims[0]["reason"] == "claim_not_in_captured_output"


@pytest.mark.usefixtures("configured_roots", "agent_runtime_roots")
@pytest.mark.parametrize(
    "bad_explanation",
    [
        "verify_words found вигаданеслово in VESUM.",
        "verify_words found неіснуюче (Found: 1/1).",
        "verify_words found 6 common words.",
        "verify_words found мова as verb.",
        "verify_words confirmed stress on читання.",
        "verify_words found чита\u0301ння.",
        "verify_words confirmed everything is fine.",
        "verify_words found мова ('language').",
        "check_russian_shadow returned no match for неперевірене.",
        "check_russian_shadow returned no match (confidence 0.85).",
        "check_russian_shadow returned no match for 9 words.",
        "check_russian_shadow did not return false.",
        "VESUM confirms мова is a verb.",
        "PULS lists слово at C1.",
        "СУМ-20 подає читання як прислівник.",
        "verify_stress confirmed за\u0301мок.",
    ],
)
def test_uncited_and_fabricated_ukrainian_language_claims_still_fail_closed(bad_explanation):
    """Defect class (machinery#3003 non-goal): claim-matching normalization or tool-result
    verification weakens the source-backed rule and admits fabricated Ukrainian language claims.
    """
    capture_bytes, _ = _rev5e_relay_capture_bytes()
    extra_not_found = jsonl(
        {
            "tool": "verify_words",
            "arguments": {"words": ["неіснуюче"]},
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": "0 analyses (0 distinct lemmas)\n\nBatch verification: 1 words\n\nFound: 0/1\n\n- **неіснуюче** — NOT FOUND",
                    }
                ],
                "isError": False,
            },
        },
        {
            "tool": "verify_stress",
            "arguments": {"word": "замок"},
            "result": {
                "content": [{"type": "text", "text": "замок — ok: замо\u0301к"}],
                "isError": False,
            },
        },
    ).encode("utf-8")
    events = captured_sources_events((capture_bytes + extra_not_found).decode("utf-8"), trusted_relay=True)

    _, result = validate_ukrainian_reply_claims(_code_review_approval_reply(bad_explanation), tool_events=events)
    assert result.claims_unsupported >= 1, bad_explanation
    assert result.dropped_claims[0]["reason"] == "claim_not_in_captured_output"


@pytest.mark.usefixtures("configured_roots", "agent_runtime_roots")
def test_check_russian_shadow_positive_match_refuses_no_match_claim():
    """Defect class (machinery#3003 non-goal): a check_russian_shadow call returning matches_russian=true
    is falsely accepted by a summary claiming 'returned no match'.
    """
    trace = jsonl(
        {
            "tool": "check_russian_shadow",
            "arguments": {"word": "читання"},
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps({"matches_russian": False, "confidence": 0.0}),
                    }
                ],
                "isError": False,
            },
        },
        {
            "tool": "check_russian_shadow",
            "arguments": {"word": "русизм"},
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps({"matches_russian": True, "confidence": 0.92}),
                    }
                ],
                "isError": False,
            },
        },
    )
    events = captured_sources_events(trace, trusted_relay=True)
    reply = _code_review_approval_reply("check_russian_shadow returned no match for checked words.")
    _, result = validate_ukrainian_reply_claims(reply, tool_events=events)
    assert result.claims_unsupported == 1
    assert result.dropped_claims[0]["reason"] == "claim_not_in_captured_output"


@pytest.mark.usefixtures("configured_roots", "agent_runtime_roots")
def test_rev5d_non_language_code_ci_delta_prose_excluded_from_language_claim_matching():
    """Defect class (machinery#3003 AC-02): non-language code/CI/count prose in a Ukrainian-profile
    reply (reproducing c0c81-pr1-rev5d) triggers false claim_not_in_captured_output refusals.
    """
    capture_bytes, _ = _rev5e_relay_capture_bytes()
    events = captured_sources_events(capture_bytes.decode("utf-8"), trusted_relay=True)

    rev5d_code_only_explanation = (
        f"APPROVE at exact head {SHA} (delta round 5). No findings.\n\n"
        "(1) Real source: site/src/lib/public-tracks.mjs re-exports PUBLIC_TRACK_IDS and getTrackFamily. "
        "The probe exits 1 with \"SyntaxError: Unexpected token ';'\" on the old head "
        "(merge-group job 155563158433).\n\n"
        "(2) No assertion weakened or removed: all 14 assert statements in "
        "tests/build/test_lesson_assembler.py are identical, and scripts/check_text.py passed 12 assertions.\n\n"
        "(3) Exactly 1 commit since 2f388ca92511 touching only tests/build/test_lesson_assembler.py (+15/-5). "
        "Reference: commit a2f2e3df1f26, PR #14081 (sources=0 for code probe).\n\n"
        "(4) CI run 50434889367 succeeded with CI Gate green, checking 40 redirected pages "
        "(page 1 to page 40) in astro.config.mjs."
    )
    _, code_only_result = validate_ukrainian_reply_claims(
        _code_review_approval_reply(rev5d_code_only_explanation),
        tool_events=events,
    )
    assert code_only_result.claims_unsupported == 0, code_only_result.dropped_claims

    mixed_explanation = (
        rev5d_code_only_explanation
        + "\nverify_words (VESUM) found all 5 words "
        "(мова, слово, читання, сторінка, історія) and check_russian_shadow returned no match."
    )
    _, mixed_result = validate_ukrainian_reply_claims(
        _code_review_approval_reply(mixed_explanation),
        tool_events=events,
    )
    assert mixed_result.claims_unsupported == 0, mixed_result.dropped_claims


@pytest.mark.usefixtures("configured_roots", "agent_runtime_roots")
@pytest.mark.parametrize(
    "smuggled_explanation",
    [
        "1 commit changed tests/build/test_lesson_assembler.py (+15/-5). VESUM confirms мова is a verb.",
        "CI run 50434889367 passed and мова ('speech') fits the lesson.",
        "CI run 50434889367 passed. Example Reference page 7.",
        "Example Reference page 7 (1/2).",
        "Code check ok; source: VESUM confirms вигадане.",
        "14 assert statements unchanged; reference: Pravopys § 12.",
    ],
)
def test_code_prose_cannot_smuggle_uncited_ukrainian_language_claim(smuggled_explanation):
    """Defect class (machinery#3003 AC-02 non-goal): excluding non-language code prose allows an
    uncited Ukrainian language claim or authority citation to slip through alongside CI/code metrics.
    """
    capture_bytes, _ = _rev5e_relay_capture_bytes()
    events = captured_sources_events(capture_bytes.decode("utf-8"), trusted_relay=True)

    _, result = validate_ukrainian_reply_claims(
        _code_review_approval_reply(smuggled_explanation),
        tool_events=events,
    )
    assert result.claims_unsupported >= 1, smuggled_explanation
    assert result.dropped_claims[0]["reason"] == "claim_not_in_captured_output"


@pytest.mark.usefixtures("configured_roots", "agent_runtime_roots", "recorder_matcher")
@pytest.mark.parametrize(
    ("author_families", "reviewer_agent", "reviewer_model", "expected_missing"),
    [
        ({"google"}, "claude", "claude-opus-5-5", 1),
        ({"openai"}, "claude", "claude-opus-5-5", 1),
        ({"anthropic"}, "codex", "gpt-6.2-sol", 2),
        ({"google", "openai"}, "claude", "claude-opus-5-5", 1),
    ],
)
def test_pending_status_reports_exact_missing_ukrainian_approval_count(
    monkeypatch,
    tmp_path,
    author_families,
    reviewer_agent,
    reviewer_model,
    expected_missing,
):
    """Defect class (machinery#3003 AC-03): recording a code-profile APPROVE on a learner-content PR
    with a google-only author posts 'awaiting 2 independent Ukrainian approval(s)' instead of 1
    because no Ukrainian-profile marker exists yet and attested_author_families([]) collapses to unknown.
    """
    tasks, comments, _calls = setup_record(monkeypatch, tmp_path, families=author_families)
    statuses: list[dict] = []
    monkeypatch.setattr(recorder, "post_commit_status", lambda **kwargs: statuses.append(kwargs))
    monkeypatch.setattr(
        recorder,
        "_pr_files_and_tier",
        lambda _adapter, _repo, _number: (
            [{"filename": "curriculum/l2-uk-en/lesson-plans/a1/who-am-i.yaml", "status": "modified"}],
            "ukrainian-content",
        ),
    )

    write_task(
        tasks,
        task_id="c0c81-pr1-rev5b",
        reply=_code_review_approval_reply("SECURITY_VERDICT: PASS\nCode delta clean."),
        review_profile="code",
        sources_mcp_call_count=0,
        agent=reviewer_agent,
        model=reviewer_model,
    )
    published = recorder.record("c0c81-pr1-rev5b", pr_number=42, task_root=tasks, lock_root=tmp_path / "locks")
    assert published["verdict"] == "APPROVED"
    assert len(comments) == 1
    assert statuses[-1]["state"] == "pending"
    assert statuses[-1]["description"].endswith(
        f"; awaiting {expected_missing} independent Ukrainian approval(s)"
    ), statuses[-1]["description"]


@pytest.mark.usefixtures("configured_roots", "agent_runtime_roots", "recorder_matcher")
def test_review_lineage_reports_exact_missing_ukrainian_count_for_google_only_author(tmp_path):
    """Defect class (machinery#3003 AC-03): review_lineage.check_lineage reports missing 2
    independent Ukrainian approvals for a google-only author when only a code-profile approval is
    published on the head and a Ukrainian-profile run exists in lineage.
    """
    code_started = "2026-09-23T12:00:00.000001+00:00"
    uk_started = "2026-09-23T12:05:00.000001+00:00"
    code_reply = _code_review_approval_reply("Code clean.")
    code_run = ReviewRun(
        task_id="rev-code",
        record=task(
            review_profile="code",
            agent="claude",
            model="claude-opus-5-5",
            started_at=code_started,
        ),
        reply=code_reply,
    )
    # A failed Ukrainian run (provider never ran, no reply) marks the head as requiring Ukrainian quorum
    # without publishing a Ukrainian marker yet.
    uk_run = ReviewRun(
        task_id="rev-uk-failed",
        record=task(
            review_profile="ukrainian",
            agent="claude",
            model="claude-opus-5-5",
            started_at=uk_started,
            status="failed",
            write_boundary={"status": "refused", "canary_passed": False},
        ),
        reply=None,
    )

    stamp = "2026-09-23T13:00:00Z"
    code_comment = {
        "id": 1,
        "body": recorder.build_comment(
            sha=SHA,
            task_id="rev-code",
            started=code_started,
            verdict="APPROVED",
            model="claude-opus-5-5",
            family="anthropic",
            reply=code_reply,
            review_profile="code",
            author_models=("gemini-4-neon-high",),
        ),
        "user": {"login": "fleet"},
        "author_association": "MEMBER",
        "created_at": stamp,
        "updated_at": stamp,
    }
    with pytest.raises(LineageRefused, match=r"missing 1 independent approval\(s\)"):
        check_lineage(
            runs=[code_run, uk_run],
            comments=[code_comment],
            login="fleet",
            approved=SHA,
        )
