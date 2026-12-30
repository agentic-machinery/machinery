"""Record and verify blind edition-2.0 comparisons from clean-start writer folders and dispatcher judge runs."""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import unicodedata
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any, TypeGuard

from lu_machinery.api import page_history, page_life
from lu_machinery.api.page_life import _sha256_bytes as digest
from lu_machinery.ops import page_proof as proof
from lu_machinery.ops import page_state
from lu_machinery.orchestration import task_record_store as store
from lu_machinery.review.model_catalog import canonical_model_id
from lu_machinery.review.second_seat import IdentityError, concrete_family
from lu_machinery.state_paths import batch_state_dir

_OPEN_BLOCK_RE = re.compile(r"^=== TEXT ([0-9a-f]{64}) ===$")
_CLOSE_BLOCK_RE = re.compile(r"^=== END TEXT ([0-9a-f]{64}) ===[ \t]*$")
_WINNER_LINE_RE = re.compile(r"^WINNER: ([0-9a-f]{64})$")
_ANY_WINNER_RE = re.compile(r"(?m)^WINNER:[ \t]*\S+")
_RUN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_URL_RE = re.compile(r"https?://\S+")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
# Escaped Unicode ranges keep Semgrep's regex-dos scanner happy on Cyrillic classes.
_CYR_RE = re.compile(
    r"[\u0410-\u042f\u0430-\u044f\u0404\u0454\u0406\u0456\u0407\u0457\u0490\u0491]"
    r"[\u0410-\u042f\u0430-\u044f\u0404\u0454\u0406\u0456\u0407\u0457\u0490\u0491'\u2019\u02bc-]*"
)
_LAT_RE = re.compile(r"[A-Za-z][A-Za-z'\u2019-]*")
_WORD_RE = re.compile(r"[0-9a-z\u0430-\u044f\u0454\u0456\u0457\u0491][0-9a-z\u0430-\u044f\u0454\u0456\u0457\u0491']*")
_SENTENCE_RE = re.compile(r"[.!?\u2026\n]+")
_MIN_SENTENCE_WORDS = 3  # not-a-parameter: minimum word tokens for a sentence identity match
_FIND_REASONS = {
    "result hash differs": "judge result hash differs",
    "no matching run": "judge run not found",
    "model differs": "unknown judge model",
}


class ComparisonError(ValueError):
    """Fixed, public-safe reason why a comparison cannot be recorded or cannot prove edition 2.0."""


def _is_sha(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and bool(page_state.DIGEST.fullmatch(value))


def _script_counts(text: str) -> tuple[int, int]:
    cleaned = _URL_RE.sub(" ", unicodedata.normalize("NFC", text).replace("\u0301", ""))
    return len(_CYR_RE.findall(cleaned)), len(_LAT_RE.findall(cleaned))


def _classify_order_language(prompt_text: str, instructions_text: str = "") -> tuple[str, dict[str, int]]:
    p_cyr, p_lat = _script_counts(prompt_text)
    i_cyr, i_lat = _script_counts(instructions_text) if instructions_text else (0, 0)
    words = {"cyrillic": p_cyr + i_cyr, "latin": p_lat + i_lat}
    if p_cyr == 0 and p_lat == 0:
        return "unknown", words
    return ("uk" if p_cyr > p_lat and ((i_cyr == 0 and i_lat == 0) or i_cyr > i_lat) else "en"), words


def _clean_prose(text: str) -> str:
    unquoted = text.replace("\\'", "'").replace('\\"', '"').replace("\\n", "\n")
    plain = html.unescape(_HTML_TAG_RE.sub(" ", unicodedata.normalize("NFC", unquoted)))
    return plain.replace("\u0301", "").replace("’", "'").replace("ʼ", "'")


def winner_matches_page(winner_text: str, page_text: str) -> bool:
    """True only when at least half of the winner's sentences stand on the page."""
    def tokens(chunk: str) -> list[str]:
        return [tok for raw in _WORD_RE.findall(chunk.lower()) if (tok := raw.strip("'"))]

    sentences = [
        " ".join(words)
        for chunk in _SENTENCE_RE.split(_clean_prose(winner_text))
        if len(words := tokens(chunk)) >= _MIN_SENTENCE_WORDS
    ]
    if not sentences:
        return False
    target = " " + " ".join(tokens(_clean_prose(page_text))) + " "
    return sum(1 for sentence in sentences if f" {sentence} " in target) * 2 >= len(sentences)


def _extract_order_texts(raw: bytes, texts: dict[str, str]) -> None:
    """Parse ``=== TEXT <sha256> === ... === END TEXT <sha256> ===`` blocks into ``texts``."""
    current: str | None = None
    buf: list[str] = []
    for line in raw.decode("utf-8", errors="replace").splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if current is None:
            if match := _OPEN_BLOCK_RE.fullmatch(stripped):
                current, buf = match[1], []
        elif (match := _CLOSE_BLOCK_RE.fullmatch(stripped)) and match[1] == current:
            body = "".join(buf)
            trimmed = body.removesuffix("\n")
            if current not in {digest(body.encode("utf-8")), digest(trimmed.encode("utf-8"))}:
                raise ComparisonError("comparison text hash does not match block header")
            if current in texts:
                raise ComparisonError("duplicate text block in judge order")
            texts[current], current = trimmed, None
        else:
            buf.append(line)


def _parse_judge_choice(result_bytes: bytes, allowed: set[str]) -> str:
    text = result_bytes.decode("utf-8", errors="replace")
    if len(_ANY_WINNER_RE.findall(text)) != 1:
        raise ComparisonError("judge answer must contain exactly one WINNER line")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    match = _WINNER_LINE_RE.fullmatch(lines[-1]) if lines else None
    if match is None:
        raise ComparisonError("judge answer must end with 'WINNER: <sha256>'")
    if match[1] not in allowed:
        raise ComparisonError("judge choice does not name either compared text")
    return match[1]


def _read_checked(folder: Path, filename: str, expected_sha: object, label: str) -> bytes:
    try:
        data = store.read_regular_bytes(folder / filename)
    except FileNotFoundError as exc:
        raise ComparisonError(f"{label} not found") from exc
    if expected_sha is not None and (not _is_sha(expected_sha) or digest(data) != expected_sha):
        raise ComparisonError(f"{label} hash differs")
    return data


def _model_and_family(raw: object, what: str) -> tuple[str, str]:
    canon = canonical_model_id(raw) if isinstance(raw, str) else None
    try:
        return canon or "", concrete_family(canon or "", what=what)
    except IdentityError as exc:
        raise ComparisonError(f"unknown {what} model") from exc


def _read_writer_run(writer_dir: Path) -> tuple[dict[str, Any], set[str]]:
    """Read and verify one finished ``clean_start`` writer folder."""
    run_label = writer_dir.name
    if not _RUN_NAME.fullmatch(run_label) or ".." in run_label:
        raise ComparisonError("invalid writer run name")
    meta = page_state.strict_json(
        _read_checked(writer_dir, "clean_start_meta.json", None, "writer metadata"),
        max_depth=page_life._MAX_JSON_DEPTH,
    )
    if (
        not isinstance(meta, dict) or meta.get("role") != "writer" or meta.get("returncode") != 0
        or meta.get("turn_status") != "completed" or meta.get("turn_error")
    ):
        raise ComparisonError("writer run did not finish successfully")
    canon_model, _ = _model_and_family(meta.get("model"), "writer")
    start, end = page_life._parse_utc_ts(meta.get("started_at")), page_life._parse_utc_ts(meta.get("finished_at"))
    if not start or not end or start > end or end > datetime.now(UTC):
        raise ComparisonError("invalid writer run times")
    prompt_sha, inst_sha = meta.get("prompt_sha256"), meta.get("instructions_sha256")
    if not _is_sha(prompt_sha):
        raise ComparisonError("writer order not found")
    prompt_text = _read_checked(writer_dir, "prompt.md", prompt_sha, "writer order").decode("utf-8")
    inst_text = (
        _read_checked(writer_dir, "instructions.md", inst_sha, "writer instructions").decode("utf-8")
        if inst_sha is not None
        else ""
    )
    resp_bytes = _read_checked(writer_dir, "response.txt", meta.get("response_sha256"), "writer response")
    if not resp_bytes.decode("utf-8").strip():
        raise ComparisonError("empty writer response")
    language, words = _classify_order_language(prompt_text, inst_text)
    new_sha = digest(resp_bytes)
    record = {
        "writer_run": run_label, "writer_model": canon_model,
        "writer_started_at": page_history._when(start.isoformat()),
        "writer_finished_at": page_history._when(end.isoformat()),
        "prompt_sha256": prompt_sha, "instructions_sha256": inst_sha,
        "prompt_words": words, "prompt_language": language, "new_sha256": new_sha,
    }
    return record, {new_sha, digest(resp_bytes.removesuffix(b"\n"))}


def _locate_run_path(runs: proof.Runs, task_id: str, run_nonce: object) -> Path:
    for path in dict.fromkeys(runs.candidates(task_id, None)):
        try:
            candidate = proof.read_run(path)
        except FileNotFoundError:
            continue
        if candidate and candidate.get("task_id") == task_id and candidate.get("run_nonce") == run_nonce:
            return Path(path)
    raise OSError("unreadable verified run")


def _verify_judge_run(
    runs: proof.Runs,
    task_id: str,
    *,
    run_nonce: str | None = None,
    expected_result_sha: str | None = None,
    expected_shas: set[str] | None = None,
    writer_family: str | None = None,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Verify one judge run directly through ``page_proof.Runs.find`` and ``TaskFiles.packets``."""
    found = runs.find("comparison", task_id, nonce=run_nonce)
    if not found.run or not found.span:
        raise ComparisonError(_FIND_REASONS.get(found.reason, "judge run did not finish"))
    if found.reason == "private run":
        raise ComparisonError("judge run is private")
    run, times = found.run, found.span
    canon_model, judge_family = _model_and_family(run.get("resolved_model") or run.get("model"), "judge")
    if writer_family is not None and judge_family == writer_family:
        raise ComparisonError("judge is from the writer's company")
    if expected_result_sha and run.get("result_sha256") != expected_result_sha:
        raise ComparisonError("judge result hash differs")
    path = _locate_run_path(runs, task_id, run.get("run_nonce"))
    result_bytes = store.read_regular_bytes(path.with_suffix(".result"))
    prompt_bytes = store.read_regular_bytes(runs.root / path.with_suffix(".prompt").name)
    if digest(prompt_bytes) != run.get("prompt_sha256"):
        raise ComparisonError("judge prompt hash differs")
    texts: dict[str, str] = {}
    _extract_order_texts(prompt_bytes, texts)
    for raw in runs.files.packets(run, proof.named_digests(prompt_bytes), read=bytes):
        if not raw:
            raise OSError("unreadable attached judge order")
        _extract_order_texts(raw, texts)
    if len(texts) != 2 or (expected_shas is not None and set(texts) != expected_shas):
        raise ComparisonError("comparison text missing from judge order")
    return {
        "task_id": run["task_id"], "run_nonce": run.get("run_nonce"), "model": canon_model,
        "started_at": page_history._when(times[0].isoformat()),
        "finished_at": page_history._when(times[1].isoformat()),
        "prompt_sha256": run.get("prompt_sha256"), "result_sha256": run.get("result_sha256"),
        "choice_sha256": _parse_judge_choice(result_bytes, set(texts)),
    }, texts


def record_comparison(
    page: str,
    writer_dir: Path,
    judge_ids: Sequence[str],
    *,
    state: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Read writer and judge runs and append one permanent comparison row to page history."""
    if not page_history._PAGE.fullmatch(page):
        raise ComparisonError("invalid page name")
    if len(set(judge_ids)) != len(judge_ids):
        raise ComparisonError("duplicate judge run name")
    writer, new_candidates = _read_writer_run(writer_dir)
    root_state = state or batch_state_dir()
    runs = proof.Runs(root_state, page)
    new_sha: str = writer["new_sha256"]
    old_sha: str | None = None
    judges: list[dict[str, Any]] = []
    for task_id in judge_ids:
        info, texts = _verify_judge_run(runs, task_id)
        matched = set(texts) & new_candidates
        if len(matched) != 1:
            raise ComparisonError("writer text missing from judge order")
        j_new = matched.pop()
        j_old = (set(texts) - {j_new}).pop()
        if old_sha is None:
            new_sha, old_sha = j_new, j_old
        elif (j_new, j_old) != (new_sha, old_sha):
            raise ComparisonError("judges compared different texts")
        judges.append({**info, "choice": "new" if info["choice_sha256"] == new_sha else "old"})
    judges.sort(key=lambda item: (str(item["task_id"]), str(item["run_nonce"])))
    choices = {item["choice"] for item in judges}
    winner = ("new" if choices == {"new"} else "old" if choices == {"old"} else "split") if judges else None
    canonical = {**writer, "new_sha256": new_sha, "old_sha256": old_sha, "judges": judges, "winner": winner}
    row = page_history.comparison_row({
        **canonical,
        "comparison_id": digest(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()),
        "recorded_at": page_history._when((now or datetime.now(UTC)).isoformat()),
    })
    page_history.add(root_state, page, {"comparisons": [row]}, now=now)
    return row


def _story_text(value: Any, key: str = "") -> str:
    if isinstance(value, dict):
        return "\n".join(_story_text(v, k) for k, v in value.items() if k not in page_state._NOT_READ)
    if isinstance(value, list):
        if key in {"text", "sentence"}:
            return "".join(p.get("label", "") if isinstance(p, dict) else str(p) for p in value)
        return "\n".join(_story_text(v) for v in value)
    return value if isinstance(value, str) else ""


def _first_attack_text(
    page: str, rec: Mapping[str, Any], read: proof.Reader, runs: proof.Runs, first_runs: Sequence[Mapping[str, Any]],
) -> str:
    """Read the page text at the first attack (``before_fingerprint`` if repaired, else today's text)."""
    before = rec.get("before_fingerprint")
    if before and before != rec.get("fingerprint"):
        if not first_runs:
            raise ComparisonError("no proved reading of the page at first attack")
        chunks: list[str] = []
        for run in first_runs:
            run_path = _locate_run_path(runs, run["task_id"], run.get("run_nonce"))
            prompt_bytes = store.read_regular_bytes(runs.root / run_path.with_suffix(".prompt").name)
            if digest(prompt_bytes) != run.get("prompt_sha256"):
                raise OSError("unreadable first-attack prompt")
            if not page_history.looks_private(text := prompt_bytes.decode("utf-8", errors="replace")):
                chunks.append(text)
            inputs = (run.get("write_boundary") or {}).get("inputs") or ()
            given = {item["sha256"] for item in inputs if isinstance(item, dict) and isinstance(item.get("sha256"), str)}
            for raw in runs.files.packets(run, given, read=bytes):
                if not raw:
                    raise OSError("unreadable first-attack input")
                if b"\x00" not in raw and not page_history.looks_private(text := raw.decode("utf-8", errors="replace")):
                    chunks.append(text)
        return "\n".join(chunks)
    kind, slug = page.split("/")
    if kind in proof.SWITCH:
        data = read(proof.SWITCH[kind].format(slug))
        if not isinstance(data, dict):
            raise OSError("unreadable page story")
        return _story_text(data)
    raw = read.raw(f"site/src/data/a1/lessons/{slug}/lesson.ts") if kind == "a1" and slug != "index" else proof.doc_source(page, read)[1]
    if raw is None:
        raise OSError("unreadable page source")
    return bytes(raw).decode("utf-8")


def _had_prior_edition(page: str, edition: Mapping[str, Any], base: proof.Reader) -> bool:
    if edition.get("kept"):
        return True
    kind, slug = page.split("/")
    base_index = base(f"site/page-versions/{page}/index.json")
    if isinstance(base_index, dict):
        selected = base_index.get("selected")
        raw_ver = selected.get("version") if isinstance(selected, dict) else None
        ver = raw_ver if isinstance(raw_ver, str) else "1.0"
        return bool(base_index.get("kept")) or int(ver.removeprefix("draft of ").split(".", 1)[0]) < 2
    if kind in proof.SWITCH:
        story = base(proof.SWITCH[kind].format(slug))
        return isinstance(story, dict) and story.get("published") is True
    return kind == "a1" and slug != "index" and base.raw(f"site/src/data/a1/lessons/{slug}/lesson.ts") is not None


def _check_row(
    row: Mapping[str, Any],
    canon_writer: str,
    writer_family: str,
    prior: bool,
    runs: proof.Runs,
    get_page_text: Any,
) -> tuple[bool, str] | str:
    words = row.get("prompt_words")
    if not _is_sha(row.get("prompt_sha256")) or not isinstance(words, dict) or not all(
        type(words.get(k)) is int for k in ("cyrillic", "latin")
    ):
        return (False, "writer order not found")
    if row.get("prompt_language") != "uk" or words["cyrillic"] <= 0 or words["cyrillic"] <= words["latin"]:
        return (False, "writer order is English")
    if canonical_model_id(row.get("writer_model")) != canon_writer:
        return (False, "writer model differs from page record")
    if not prior:
        return f"ukrainian prompt, {row.get('writer_run', 'writer')}"
    new_sha, old_sha, judges = row.get("new_sha256"), row.get("old_sha256"), row.get("judges") or []
    if (
        not judges or not _is_sha(new_sha) or not _is_sha(old_sha) or new_sha == old_sha
        or len({(j.get("task_id"), j.get("run_nonce")) for j in judges}) != len(judges)
    ):
        return (False, "no valid judge runs in comparison")
    row_runs = proof.Runs(runs.root.parent, runs.page, runs.files)
    choices, winner_text = [], ""
    try:
        for judge in judges:
            info, texts = _verify_judge_run(
                row_runs, judge.get("task_id", ""), run_nonce=judge.get("run_nonce"),
                expected_result_sha=judge.get("result_sha256"), expected_shas={old_sha, new_sha},
                writer_family=writer_family,
            )
            choices.append(info["choice_sha256"])
            winner_text = texts[new_sha]
        matches = winner_matches_page(winner_text, get_page_text())
    except ComparisonError as exc:
        return (False, str(exc))
    if any(choice != new_sha for choice in choices):
        return (matches, "not every judge chose the new text")
    if not matches:
        return (False, "winner text does not match the page")
    return f"{len(judges)} judges, {row.get('writer_run', 'writer')}"


def verify_page_comparison(
    page: str,
    edition: Mapping[str, Any],
    rec: Mapping[str, Any],
    read: proof.Reader,
    base: proof.Reader,
    runs: proof.Runs,
    first_runs: Sequence[Mapping[str, Any]],
) -> proof.Step:
    """Verify the permanent comparison history and live judge runs for an edition 2.0+ page."""
    try:
        canon_writer, writer_family = _model_and_family(rec.get("writer"), "writer")
    except ComparisonError:
        return proof.Step(page, "comparison", 1, "page record names no valid writer model")
    prior = _had_prior_edition(page, edition, base)
    rows = runs.history.get("comparisons") or []
    if not rows:
        return proof.Step(page, "comparison", 1, "no recorded comparison for edition 2.0")
    get_page_text = cache(lambda: _first_attack_text(page, rec, read, runs, first_runs))
    saw_unknown, matched_reason, last_reason = False, None, "no recorded comparison for edition 2.0"
    for row in rows:
        try:
            outcome = _check_row(row, canon_writer, writer_family, prior, runs, get_page_text)
        except proof.UNKNOWN:
            saw_unknown = True
            continue
        if isinstance(outcome, str):
            return proof.Step(page, "comparison", 0, outcome)
        matches, last_reason = outcome
        if matches:
            matched_reason = last_reason
    if saw_unknown:
        return proof.Step(page, "comparison", 2, "cannot read evidence")
    return proof.Step(page, "comparison", 1, matched_reason or last_reason)


_HELP_EPILOG = """Judge order format (repeat for both texts in blind order, named only by SHA-256):
  === TEXT <64-hex-sha256> ===
  <exact UTF-8 text>
  === END TEXT <64-hex-sha256> ===

Judge final line (required as the last non-empty line of the judge's answer, once only):
  WINNER: <64-hex-sha256>

Examples:
  .venv/bin/python -I -m lu_machinery.ops.page_comparison record --page a1/lesson-01 \\
    --writer /path/to/writer-run --judge judge-1 --judge judge-2
  .venv/bin/python -I -m lu_machinery.ops.page_comparison record --page bio/new-person --writer /path/to/writer-run

Outputs: appends one immutable comparison row to batch_state/page-history/<kind>/<slug>.json.
Exit codes: 0 recorded, 1 missing or invalid evidence, 2 unreadable evidence or invalid arguments.
Related: lu_machinery/ops/page_proof.py, lu_machinery/api/page_history.py, #3170"""


def main(argv: Sequence[str] | None = None) -> int:
    fmt = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        description="Record one blind comparison into a page's permanent history for edition 2.0 checks.",
        formatter_class=fmt, epilog=_HELP_EPILOG,
    )
    rec_p = parser.add_subparsers(dest="command", required=True).add_parser(
        "record", help="Verify writer folder and judge runs and append one comparison row.",
        formatter_class=fmt, epilog=_HELP_EPILOG,
    )
    rec_p.add_argument("--page", required=True, help="Page identifier, e.g. a1/lesson-01 or bio/oleksa-dovbush")
    rec_p.add_argument("--writer", required=True, type=Path, help="Writer's clean_start run folder (default: none)")
    rec_p.add_argument("--judge", action="append", default=[], help="Blind judge task ID; repeat per judge (default: empty)")
    args = parser.parse_args(argv)
    try:
        row = record_comparison(args.page, args.writer, args.judge)
    except ComparisonError as exc:
        print(f"{args.page}  comparison  refused  {exc}", file=sys.stderr)
        return 1
    except (page_history.HistoryError, *proof.UNKNOWN):
        print(f"{args.page}  comparison  unknown  cannot read or write evidence", file=sys.stderr)
        return 2
    print(
        f"{args.page}  comparison  recorded  id={row['comparison_id'][:12]} "
        f"writer={row['writer_model']} lang={row['prompt_language']} "
        f"judges={len(row.get('judges') or ())} winner={row.get('winner', 'none')}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
