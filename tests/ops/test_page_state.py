"""The lesson repository's own record forms count, and a malformed field never does.

The values come from the records of lessons corrected in December 2026.
"""

import json

import pytest

from lu_machinery.ops import page_state

PAGE = "hist/sofia-walls"
CHECK = {
    "page": PAGE, "date": "2026-12-27", "checker": "gemini-4-neon", "wrote": ["gpt-6-3-astra", "claude-opus-5-6"],
    "read": 3, "of": 577, "text": "409cbb71", "ids": "8c188403 84598091 e6d1caf9", "faults": [],
}
MUST = {
    "place": "24", "issue": "The term has no explanation.", "status": "repaired",
    "proof": "The lesson now explains the term.", "excerpt_counts": [[1, 1], [1, 1]],
}


def test_dictionary_ignores_initial_spacing_marks_and_unread_fields():
    """Defect class: a reader sees the same words but the check expires on typography or metadata."""
    prior = {"html": "М.І. час, «слово»", "en": "час", "published": False}
    current = {"html": "М. І. час! «інше»", "en": "інше", "published": True}
    assert page_state.same_words(json.dumps(prior).encode(), json.dumps(current).encode(), max_depth=10)


@pytest.mark.parametrize("edited", [
    "певний час час", "певний", "певнийчас", "пев ний час", "певний рік", "час певний",
])
def test_dictionary_rejects_changes_to_ordered_words(edited):
    """Defect class: comparing a set or concatenating tokens hides duplicate, reordered or resegmented words."""
    prior = json.dumps({"html": "певний час"}).encode()
    current = json.dumps({"html": edited}).encode()
    assert not page_state.same_words(prior, current, max_depth=10)


def test_dictionary_rejects_moved_stress_on_a_word_card():
    """Defect class: stripping accents from card words reuses a check for a different stress."""
    prior = json.dumps({"word": "ігу́мен", "meaning": "час"}).encode()
    current = json.dumps({"word": "і́гумен", "meaning": "час"}).encode()
    assert not page_state.same_words(prior, current, max_depth=10)


def source(**change):
    page_state.record("source_check", {"page": PAGE, "sentences": {"1": CHECK["ids"]}, "checks": [{**CHECK, **change}]}, PAGE, {})


def finding(**change):
    page_state.record("teacher_read", {"page": PAGE, "must": [{**MUST, **change}]}, PAGE, {})


@pytest.mark.parametrize("change", [{}, {"ids": "f0366494"}, {"ids": "8c188403 8c188403"}])
def test_source_check_that_names_its_page_and_sentences_is_read(change):
    """Fault: a good comparison was refused because it lists what it compared. A repeated sentence has one id."""
    source(**change)


def test_source_check_from_before_the_sentences_were_kept_is_read():
    """Fault: requiring the new fields would refuse every public page with an older comparison."""
    old = {k: v for k, v in CHECK.items() if k not in {"page", "ids"}}
    page_state.record("source_check", {"page": PAGE, "checks": [old]}, PAGE, {})


@pytest.mark.parametrize("change", [
    {"page": "hist/kyiv-1240"}, {"page": None}, {"ids": ""}, {"ids": None}, {"ids": ["8c188403"]},
    {"ids": "8c188403,84598091"}, {"ids": "8c18840"}, {"ids": "8c188403\n"}, {"id": "8c188403"},
])
def test_source_check_for_another_page_or_with_malformed_sentences_is_refused(change):
    """Fault: a comparison of another page, broken sentence ids or an unknown field counts as evidence."""
    with pytest.raises(page_state.Invalid):
        source(**change)


@pytest.mark.parametrize("counts", [[[1, 1], [1, 1]], [[0, 1], [1, 1]]])
def test_finding_that_quotes_several_pieces_is_read(counts):
    """Fault: a repaired finding was refused because its quote has one count for each piece."""
    finding(excerpt_counts=counts)


@pytest.mark.parametrize("change", [
    {"excerpt_counts": counts} for counts in (
        None, [], {}, [[1, 1]], [[1, 1], 1], [[1, 1], [1]], [[1, 1], [0, 0]], [[1, 1], [1, -1]], [[1, 1], [1, True]], [[1, 1], [1, "1"]],
    )
] + [{"excerpts": [[1, 1], [1, 1]]}])
def test_finding_with_malformed_counts_or_an_unknown_field_is_refused(change):
    """Fault: counts that the lesson repository cannot have written, or an unknown field, count as evidence."""
    with pytest.raises(page_state.Invalid):
        finding(**change)


def test_new_acoustic_measurements_do_not_invalidate_or_replace_clip_evidence():
    """A new numeric measurement such as fall_ms must not require a publisher release."""
    clip = {"word": "intro", "fall_ms": 40, "peak_db": -1.5}
    for kind in ("a1_receipt", "a1_sound"):
        page_state.record(kind, {"sound": {"intro.mp3": clip}}, "a1/lesson-02", {})
        for bad in ({"fall_ms": True}, {"fall_ms": "40"}, {"peak_db": float("inf")}, {"wrod": "intro"}):
            with pytest.raises(page_state.Invalid):
                page_state.record(kind, {"sound": {"intro.mp3": clip | bad}}, "a1/lesson-02", {})


def _cut_proofs():
    # Lesson 04 at 326743fbf261 and the lesson 10 trial sound run.
    return {
        "raw_pauses": {
            "raw_sha256": "08c266898071aaa0cd84ab5f2d0e470de1c97ab94b1c74c1afc1b836e92ee19f",
            "trim_ms": 0,
            "pauses": [
                {"start_ms": 900, "length_ms": 75, "cut_ms": 900},
                {"start_ms": 8655, "length_ms": 70, "cut_ms": 8690},
            ],
        },
        "raw_end": {
            "raw_sha256": "0d29dbb91d2cf5dd2d6872ce5276b233ce5bdd7bd495ec1ca6772df450a18322",
            "start_ms": 2520, "cut_ms": 2720, "end_ms": 3670,
        },
    }


@pytest.mark.parametrize("kind", ["a1_receipt", "a1_sound"])
@pytest.mark.parametrize("field", ["raw_pauses", "raw_end"])
def test_recording_with_cut_proof_counts_for_both_checks(kind, field):
    """A shortened pause or cut end used to invalidate the whole lesson receipt."""
    clip = {"word": "intro", "gap_ms": 75, field: _cut_proofs()[field]}
    page_state.record(kind, {"sound": {"intro.mp3": clip}}, "a1/lesson-04", {})


@pytest.mark.parametrize("kind", ["a1_receipt", "a1_sound"])
def test_malformed_cut_proof_cannot_count_as_recording_evidence(kind):
    """Allowing the two names alone would accept incomplete or unrecognised evidence."""
    proofs = _cut_proofs()
    pauses = proofs["raw_pauses"]
    end = proofs["raw_end"]
    pause = pauses["pauses"][0]
    invalid = [
        {"raw_pauses": None}, {"raw_end": 1},
        {"raw_pauses": dict(pauses, pauses={})}, {"raw_pauses": dict(pauses, pauses=[None])},
        {"raw_pauses": dict(pauses, pauses=[pause, dict(pause, extra=0)])},
        {"raw_pauses": dict(pauses, pauses=[pause, dict(pause, cut_ms=-1)])},
        {"raw_pauses": dict(pauses, pauses=[{"start_ms": 0, "length_ms": 1}])},
        {"raw_pauses": dict(pauses, trim_ms=True)}, {"raw_end": dict(end, end_ms=1.5)},
        {"raw_end": dict(end, start_ms=-1)}, {"raw_end": dict(end, extra=0)},
        {"raw_pauses": dict(pauses, extra=0)}, {"other": {}},
    ]
    for field, proof in proofs.items():
        invalid.append({field: dict(proof, raw_sha256="g" * 64)})
        invalid.extend({field: {k: v for k, v in proof.items() if k != missing}} for missing in proof)
    for change in invalid:
        with pytest.raises(page_state.Invalid):
            page_state.record(kind, {"sound": {"intro.mp3": proofs | change}}, "a1/lesson-04", {})


@pytest.mark.parametrize("kind", ["a1_receipt", "a1_sound"])
def test_print_only_entries_require_a_sentence_and_a_reason(kind):
    """A malformed exemption or unrelated new field must not count as an A1 receipt."""
    page = "a1/lesson-07"
    sentence = "Це ви́хід."
    valid = {"in_print": {sentence: "joined"}}
    page_state.record(kind, {}, page, {})
    page_state.record(kind, valid, page, {})
    for bad in (None, [], sentence, {"": "joined"}, {" ": "joined"}, {1: "joined"},
                {sentence: ""}, {sentence: " "}, {sentence: None}, {sentence: True}, {sentence: ["joined"]}):
        with pytest.raises(page_state.Invalid):
            page_state.record(kind, {"in_print": bad}, page, {})
    with pytest.raises(page_state.Invalid):
        page_state.record(kind, {**valid, "other": {}}, page, {})


def test_added_gloss_requires_new_words_absent_from_both_original_texts():
    """Keeping a quotation and adding an explanation is a repair only when both prior counts are zero."""
    finding(added="new gloss", added_before=[0, 0])
    for change in ({"added": "..."}, {"added": 1}, {"added_before": [0, 1]}, {"added_before": [False, 0]},
                   {"added_before": None}, {"status": "declined"}):
        with pytest.raises(page_state.Invalid):
            finding(**({"added": "new gloss", "added_before": [0, 0]} | change))


def _v2_fp(page: str, lines: list[str]) -> str:
    import base64
    import hashlib

    payload = json.dumps({"page": page, "lines": lines}, ensure_ascii=False, separators=(",", ":")).encode()
    return "sha256-v2-b64:" + base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).decode("ascii").rstrip("=")


def test_reading_change_recognises_clean_unchanged_reading_and_refuses_tampered_or_mismatched_answers():
    """Defect class: a clean reading on an unchanged digest is missed across digest forms, or a changed letter/stress, another page's answer, tampered response hash, or unrepaired finding still qualifies as unchanged."""
    import base64
    import hashlib

    page = "a1/lesson-05"
    clean_lines = ["Урок 5", "ма́ма", "вода́"]
    fp_clean = _v2_fp(page, clean_lines)
    fp_changed_letter = _v2_fp(page, ["Урок 5", "ма́мо", "вода́"])
    fp_changed_stress = _v2_fp(page, ["Урок 5", "ма́ма", "во́да"])
    fp_other_page = _v2_fp("a1/lesson-04", clean_lines)

    def rec(response: str, **extra):
        data = {
            "page": page,
            "fingerprint": fp_clean,
            "must": [],
            "must_count": 0,
            "response": response,
            "response_sha256": hashlib.sha256(response.encode()).hexdigest(),
        }
        data.update(extra)
        return data

    clean_reply = json.dumps({"fingerprint": fp_clean, "must": []})
    assert page_state.reading_change(rec(clean_reply), max_depth=16) == "unchanged"

    # Legacy 64-char hex and sha256-b64 represent the same v1 digest; v1 and v2 stay distinct.
    hex_fp = "a" * 64
    b64_fp = "sha256-b64:" + base64.urlsafe_b64encode(bytes.fromhex(hex_fp)).decode("ascii").rstrip("=")
    hex_reply = json.dumps({"fingerprint": b64_fp, "must": []})
    assert page_state.reading_change(rec(hex_reply, fingerprint=hex_fp), max_depth=16) == "unchanged"
    v2_same_bytes = "sha256-v2-b64:" + b64_fp.removeprefix("sha256-b64:")
    assert page_state.reading_change(rec(hex_reply, fingerprint=v2_same_bytes), max_depth=16) is None

    # Repaired text (before_fingerprint -> fingerprint) returns "repaired", never "unchanged".
    repaired_resp = f"{json.dumps({'fingerprint': fp_changed_letter, 'must': [{'place': '1', 'issue': 'typo', 'quote': 'ма́мо'}]})}\n{clean_reply}"
    assert page_state.reading_change(rec(repaired_resp, before_fingerprint=fp_changed_letter), max_depth=16) == "repaired"

    # Planted faults must never qualify as "unchanged".
    bad_cases = [
        rec(clean_reply, fingerprint=fp_changed_letter),  # changed letter after reading
        rec(clean_reply, fingerprint=fp_changed_stress),  # changed stress after reading
        rec(json.dumps({"page": "a1/lesson-04", "fingerprint": fp_clean, "must": []})),  # other page in reply
        rec(json.dumps({"fingerprint": fp_other_page, "must": []})),  # other page's digest
        rec(clean_reply, must=[{"place": "1", "issue": "open", "status": "open"}]),  # finding not repaired
        rec(json.dumps({"fingerprint": fp_clean, "must": [{"place": "1", "issue": "open", "quote": "вода́"}]})),  # reply MUST
        rec(clean_reply, must_count=1),  # non-zero must_count
        rec(clean_reply, response_sha256="0" * 64),  # tampered response digest
        rec(json.dumps({"fingerprint": "not-a-digest", "must": []}), fingerprint="not-a-digest"),  # malformed digest
    ]
    for bad in bad_cases:
        assert page_state.reading_change(bad, max_depth=16) is None, bad


def test_predecessors_allows_ukrainian_check_before_clean_reading_and_keeps_final_read_after_all():
    """Defect class: a clean unchanged A1 reading still requires ukrainian_check after teacher_read or lets final_read precede teacher_read, or a repaired/unproved reading drops ukrainian_check's teacher_read prerequisite."""
    steps = {
        "write": {"id": "write", "needs": ["plan"]},
        "edit": {"id": "edit", "needs": ["write"]},
        "auto_checks": {"id": "auto_checks", "needs": ["edit"]},
        "sound": {"id": "sound", "needs": ["auto_checks"], "redo": {
            "invalidates": ["teacher_read", "ukrainian_check", "teacher_repairs", "teacher_reread", "final_read"],
        }},
        "teacher_read": {"id": "teacher_read", "needs": ["sound"]},
        "ukrainian_check": {"id": "ukrainian_check", "needs": ["teacher_read"]},
        "teacher_repairs": {"id": "teacher_repairs", "needs": ["ukrainian_check"]},
        "teacher_reread": {"id": "teacher_reread", "needs": ["teacher_repairs"]},
        "final_read": {"id": "final_read", "needs": ["teacher_reread"]},
    }
    uk_unchanged = page_state.predecessors("ukrainian_check", ["teacher_read"], "unchanged", steps, a1=True)
    assert "teacher_read" not in uk_unchanged
    assert "write" in uk_unchanged

    reread_unchanged = page_state.predecessors("teacher_reread", ["teacher_repairs"], "unchanged", steps, a1=True)
    assert "teacher_repairs" not in reread_unchanged
    assert {"teacher_read", "edit"} <= reread_unchanged

    # With no repairs and an unlinked approval, Monitor expands teacher_repairs to ukrainian_check.
    # A later approval must not make the clean A1 reading outdated.
    expanded = ["ukrainian_check"]
    assert page_state.predecessors("teacher_reread", expanded, "unchanged", steps, a1=True) == reread_unchanged
    assert "ukrainian_check" in page_state.predecessors("teacher_reread", expanded, "repaired", steps, a1=True)

    final_unchanged = page_state.predecessors("final_read", ["teacher_reread"], "unchanged", steps, a1=True)
    assert {"teacher_read", "teacher_repairs", "teacher_reread", "ukrainian_check", "sound"} <= final_unchanged

    for other_change in ("repaired", None):
        uk_other = page_state.predecessors("ukrainian_check", ["teacher_read"], other_change, steps, a1=True)
        assert "teacher_read" in uk_other
        reread_other = page_state.predecessors("teacher_reread", ["teacher_repairs"], other_change, steps, a1=True)
        assert "teacher_repairs" in reread_other


def test_edition_record_strips_reader_prose_and_refuses_bad_digest_or_foreign_page():
    """Defect class: reader texts leak out of the edition reader, or tampered/foreign blobs are accepted."""
    import hashlib

    raw_obj = {
        "page": "a1/lesson-01",
        "writer": "claude-opus-5-6",
        "editor": "gpt-6.3-astra",
        "reviewer": "gemini-4-neon",
        "recorded_at": "2026-12-26T20:58:14Z",
        "step_timestamps": {"write": "2026-12-26T17:25:35Z", "final_read": "2026-12-26T22:45:57Z"},
        "verdicts": {"final_read": "https://github.com/org/repo/pull/1#issuecomment-1"},
        "response": "PRIVATE_RESPONSE_TEXT",
        "must": [{"place": "1", "issue": "PRIVATE_MUST_TEXT", "status": "repaired", "proof": "fixed"}],
        "about_plan": ["PRIVATE_PLAN_NOTE"],
    }
    raw = json.dumps(raw_obj).encode()
    digest = hashlib.sha256(raw).hexdigest()
    parsed = page_state.edition_record(raw, "a1/lesson-01", expected_sha256=digest, max_depth=16)
    assert parsed["writer"] == "claude-opus-5-6"
    assert parsed["editor"] == "gpt-6.3-astra"
    assert parsed["reviewer"] == "gemini-4-neon"
    assert parsed["steps"] == [
        {"id": "write", "when": "2026-12-26T17:25:35Z"},
        {"id": "final_read", "when": "2026-12-26T22:45:57Z", "url": "https://github.com/org/repo/pull/1#issuecomment-1"},
        {"id": "teacher_read", "when": "2026-12-26T20:58:14Z"},
    ]
    serialized = json.dumps(parsed)
    for forbidden in ("PRIVATE_RESPONSE_TEXT", "PRIVATE_MUST_TEXT", "PRIVATE_PLAN_NOTE", "response", "must", "about_plan"):
        assert forbidden not in serialized

    with pytest.raises(page_state.Invalid):
        page_state.edition_record(raw, "a1/lesson-01", expected_sha256="0" * 64, max_depth=16)
    with pytest.raises(page_state.Invalid):
        page_state.edition_record(raw, "a1/lesson-02", expected_sha256=digest, max_depth=16)
    bad_verdict = json.dumps({**raw_obj, "verdicts": {"final_read": "javascript:alert(1)"}}).encode()
    with pytest.raises(page_state.Invalid):
        page_state.edition_record(bad_verdict, "a1/lesson-01", max_depth=16)
    for bad_recorded_at in ("not-a-timestamp", 123, None):
        with pytest.raises(page_state.Invalid):
            page_state.edition_record(json.dumps({**raw_obj, "recorded_at": bad_recorded_at}).encode(), "a1/lesson-01", max_depth=16)


def test_edition_manifest_record_sha_distinguishes_absent_record_from_damaged_manifest():
    """Defect class: a manifest without a teacher-read record looks damaged, or a bad bundle_sha256/schema is accepted."""
    import hashlib

    page, ed_sha, blob_sha = "a1/lesson-01", "a" * 64, "b" * 64
    base = {"schema": "page-bundle.v1", "page": page, "sha256": ed_sha, "files": {}, "shared": {}, "baseline": None}
    no_rec = json.dumps(base).encode()
    assert page_state.edition_manifest_record_sha(no_rec, page, ed_sha, max_depth=16) is None

    with_rec = json.dumps({**base, "files": {f"plans/teacher-reads/{page}.json": blob_sha}}).encode()
    bundle_sha = hashlib.sha256(with_rec).hexdigest()
    assert page_state.edition_manifest_record_sha(with_rec, page, ed_sha, bundle_sha256=bundle_sha, max_depth=16) == blob_sha

    with pytest.raises(page_state.Invalid):
        page_state.edition_manifest_record_sha(with_rec, page, ed_sha, bundle_sha256="0" * 64, max_depth=16)
    with pytest.raises(page_state.Invalid):
        page_state.edition_manifest_record_sha(with_rec, "a1/lesson-02", ed_sha, max_depth=16)
    bad_ref = json.dumps({**base, "files": {f"plans/teacher-reads/{page}.json": "not-a-sha"}}).encode()
    with pytest.raises(page_state.Invalid):
        page_state.edition_manifest_record_sha(bad_ref, page, ed_sha, max_depth=16)


def test_parse_prompt_languages_accepts_en_uk_and_rejects_ambiguous_or_unknown():
    """Defect class: leading # comments hide the header, unknown/duplicate values count, or an unreadable table looks empty."""
    tsv = (
        b"# From which prompt each text was written: en = an English prompt, uk = a Ukrainian prompt.\n"
        b"# For our own comparison only: no page reads this file and no learner sees it.\n"
        b"# A new text adds its own line, sorted by kind and slug, in the pull request that brings it.\n"
        b"kind\tslug\tprompt_language\twritten\tnote\n"
        b"a1\tlesson-01\ten\t2026-12-25\ten by the owner's word\n"
        b"bio\tivan-bohun\tuk\t2026-12-30\t\n"
        b"a1\tlesson-02\tfr\t\t\n"
        b"a1\tlesson-03\ten\t\t\n"
        b"a1\tlesson-03\tuk\t\t\n"
    )
    parsed = page_state.parse_prompt_languages(tsv)
    assert parsed == {
        ("a1", "lesson-01"): "en",
        ("bio", "ivan-bohun"): "uk",
        ("a1", "lesson-02"): None,
        ("a1", "lesson-03"): None,
    }
    assert page_state.parse_prompt_languages(None) == {}
    for unreadable in (b"", b"# only comments\n", b"wrong\theader\n", b"\xff\xfe", b"kind\tslug\tprompt_language\na1\tlesson-01\n"):
        with pytest.raises(page_state.Invalid):
            page_state.parse_prompt_languages(unreadable)
