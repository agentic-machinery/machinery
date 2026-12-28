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
