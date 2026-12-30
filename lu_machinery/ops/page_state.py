"""Page evidence rules shared by publication and the Monitor. No network or task lookups."""

from __future__ import annotations

import ast
import base64
import csv
import hashlib
import html
import io
import json
import math
import re
import subprocess
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.common.git_context import sanitized_git_env

VERSIONED = re.compile(r"(?:(?:bio|hist)/[a-z0-9]+(?:-[a-z0-9]+)*|a1/lesson-[0-9]{2,})")
DIGEST = re.compile("[a-f0-9]{64}")
VOWEL_TABLE = "scripts/a1_course/vowels.py"
SENTENCES = re.compile("[a-f0-9]{8}(?: [a-f0-9]{8})*")
_STEP_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_PUBLIC_LINK = re.compile(r"https://[^\s<>\"']+")
_PROMPT_LANGUAGES = frozenset({"en", "uk"})


class Invalid(ValueError):
    """Fixed, public-safe reason for refusing a record."""


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Invalid("duplicate field")
    return obj


def _nonfinite(_: str) -> None:
    raise Invalid("invalid number")


def strict_json(raw: bytes | str, *, max_depth: int) -> Any:
    """An unreadable file raises ValueError. An ambiguous JSON object raises Invalid."""
    return json_depth.loads(raw, max_depth=max_depth, object_pairs_hook=_unique, parse_constant=_nonfinite)


def decode(raw: bytes | str, *, max_depth: int) -> Any:
    try:
        return strict_json(raw, max_depth=max_depth)
    except Invalid:
        raise
    except (ValueError, RecursionError) as exc:
        raise Invalid("damaged JSON") from exc


def day(value: object) -> date:
    try:
        parsed = date.fromisoformat(str(value))
    except ValueError as exc:
        raise Invalid("impossible date") from exc
    if parsed.isoformat() != value or parsed > datetime.now(UTC).date():
        raise Invalid("invalid or future date")
    return parsed


# The folders that hold the files of every versioned page.
FOLDERS = ("site/src/data/a1/lessons", "site/public/audio/a1", "site/src/data/bio/entries", "site/src/data/history/lessons")


def directories(page: str) -> list[str]:
    if not VERSIONED.fullmatch(page):
        raise Invalid("invalid versioned page")
    kind, slug = page.split("/")
    if kind == "a1":
        return [f"site/src/data/a1/lessons/{slug}", f"site/public/audio/{page}"]
    folder = "bio/entries" if kind == "bio" else "history/lessons"
    return [f"site/src/data/{folder}/{slug}"]


def listed_files(root: Path, folders: Iterable[str], *, timeout: float) -> list[str]:
    """The checkout's files in ``folders``, including untracked edits but excluding ignored scratch."""
    data = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *folders],
        cwd=root, env=sanitized_git_env(), timeout=timeout, stderr=subprocess.DEVNULL,
    )
    return [name.decode() for name in data.split(b"\0") if name]


def local_inputs(root: Path, page: str, *, timeout: float, listed: Callable[[], list[str]] | None = None) -> Iterable[str]:
    """The files of one page. ``listed`` gives one listing of ``FOLDERS`` that serves many pages."""
    folders = directories(page)
    if (root / ".git").exists():
        names = listed() if listed else listed_files(root, folders, timeout=timeout)
        prefixes = tuple(folder + "/" for folder in folders)
        files = [root / name for name in names if name in folders or name.startswith(prefixes)]
    else:
        files = [item for folder in folders for item in (root / folder).rglob("*") if not item.is_dir() or item.is_symlink()]
    for path in files:
        if path.resolve() != path.absolute() or not path.is_file():
            raise Invalid("linked or missing page input")
        yield path.relative_to(root).as_posix()


def fingerprint(page: str, paths: Iterable[str], read: Callable[[str], bytes | None]) -> str:
    """Match scripts/review/page_versions.py's Path order and exact byte hashes."""
    hashes = {}
    for path in sorted(paths, key=Path):
        data = read(path)
        if data is None or path in hashes:
            raise Invalid("missing or duplicate page input")
        hashes[path] = hashlib.sha256(data).hexdigest()
    if not hashes:
        raise Invalid("no page inputs")
    return hashlib.sha256(json.dumps([page, hashes], separators=(",", ":")).encode()).hexdigest()


def versions(page: str, raw: bytes | None, current_digest: Callable[[], str], *, max_depth: int) -> dict[str, Any]:
    if raw is None:
        raise Invalid("missing version index")
    data = decode(raw, max_depth=max_depth)
    if not isinstance(data, dict) or set(data) != {"schema", "page", "selected", "kept"}:
        raise Invalid("unknown or missing version fields")
    if data["schema"] != "page-versions.v1" or data["page"] != page or not isinstance(data["kept"], list):
        raise Invalid("wrong version schema, page or kept editions")
    seen = set()
    for i, row in enumerate([data["selected"], *data["kept"]]):
        fields = {"version", "date", "change", "sha256"}
        if i:
            fields.add("state")
            if isinstance(row, dict) and row.get("state") == "former" and "bundle_sha256" in row:
                if not isinstance(row["bundle_sha256"], str) or not DIGEST.fullmatch(row["bundle_sha256"]):
                    raise Invalid("invalid archived edition")
                fields.add("bundle_sha256")
        if not isinstance(row, dict) or set(row) - {"proof"} != fields or not all(isinstance(row[k], str) for k in fields):
            raise Invalid("unknown, missing or invalid edition fields")
        if i and row["state"] not in ("waiting", "former"):
            raise Invalid("invalid kept state")
        if (not re.fullmatch(r"0\.9|(?:draft of )?[1-9][0-9]*\.(?:0|[1-9][0-9]*)", row["version"])
                or (i and row["version"].startswith("draft of "))):
            raise Invalid("invalid version number")
        day(row["date"])
        note = row["change"].replace("\u00a0", " ").replace("\u202f", " ")
        if (
            not note.isprintable()
            or not re.fullmatch(r"[^!?<>]{1,199}[.!?]", note)
            or note != note.strip()
            or not any(c.isalnum() for c in note)
            or re.search(r"(?<!\b[A-Z])(?<!\bDr)(?<!\bMr)(?<!\bMs)(?<!\bMrs)(?<!\bProf)\. +[A-ZА-ЯІЇЄҐ]", note)
        ):
            raise Invalid("invalid change description")
        if not DIGEST.fullmatch(row["sha256"]) or row["sha256"] in seen:
            raise Invalid("invalid or duplicate edition digest")
        seen.add(row["sha256"])
        if "proof" in row:
            proof = row["proof"]
            if (row["version"].startswith(("0.9", "draft of ")) or not isinstance(proof, dict) or set(proof) != {"head", "sha256", "inputs_sha256"}
                    or not all(isinstance(v, str) and re.fullmatch("[a-f0-9]{40}" if k == "head" else DIGEST, v)
                               for k, v in proof.items())):
                raise Invalid("invalid publication reference")
    if data["selected"]["sha256"] != current_digest():
        raise Invalid("edition does not match page inputs")
    return {"selected": data["selected"], "kept": data["kept"]}


def local_versions(root: Path, page: str, raw: bytes | None, *, timeout: float, max_depth: int,
                   listed: Callable[[], list[str]] | None = None) -> dict[str, Any]:
    paths = local_inputs(root, page, timeout=timeout, listed=listed)
    return versions(page, raw, lambda: fingerprint(page, paths, lambda p: (root / p).read_bytes()), max_depth=max_depth)


PLAN_FIELDS = {"workflow_sha256", "workflow_version", "prompt_sha256", "inputs_sha256", "plan_fingerprints", "plan_version"}
OWNERS = {"owner", "site-owner", "operator"}


def normalize_digest(value: object) -> str | None:
    """Normalize a 64-char hex or ``sha256-b64:...`` digest to 64-char lowercase hex."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if DIGEST.fullmatch(text):
        return text
    if re.fullmatch(r"sha256-b64:[A-Za-z0-9_-]{43}", text):
        try:
            raw = base64.urlsafe_b64decode(text.removeprefix("sha256-b64:") + "=")
        except ValueError:
            return None
        if len(raw) == 32:
            return raw.hex()
    return None


def normalize_fingerprint(value: object) -> str | None:
    """Normalize a ``sha256-v2-b64:...``, ``sha256-b64:...`` or legacy 64-char hex digest."""
    if not isinstance(value, str):
        return None
    if DIGEST.fullmatch(value):
        return "sha256-b64:" + base64.urlsafe_b64encode(bytes.fromhex(value)).decode("ascii").rstrip("=")
    if re.fullmatch(r"sha256-(?:v2-)?b64:[A-Za-z0-9_-]{43}", value):
        try:
            raw = base64.urlsafe_b64decode(value.split(":", 1)[1] + "=")
        except ValueError:
            return None
        return value if len(raw) == 32 else None
    return None


def fields(record: Any, allowed: str) -> None:
    if not isinstance(record, dict) or record.keys() - set(allowed.split()):
        raise Invalid("unknown field or malformed record")


def excerpt_counts(value: Any) -> bool:
    """A quote in several pieces has, for each piece, its count in the page text and in the built page."""
    return isinstance(value, list) and len(value) > 1 and all(
        isinstance(pair, list) and len(pair) == 2 and all(type(n) is int and n >= 0 for n in pair) and any(pair)
        for pair in value
    )


def _milliseconds(value: Any) -> bool:
    return type(value) is int and value >= 0


def _raw_proof(proof: Any, names: set[str]) -> bool:
    """A cut names the raw take and gives exactly the measurements for that cut."""
    return (
        isinstance(proof, dict) and proof.keys() == names | {"raw_sha256"}
        and isinstance(proof["raw_sha256"], str) and bool(DIGEST.fullmatch(proof["raw_sha256"]))
        and all(_milliseconds(proof[name]) for name in names - {"pauses"})
    )


def _raw_pauses(proof: Any) -> bool:
    return (
        _raw_proof(proof, {"trim_ms", "pauses"}) and isinstance(proof["pauses"], list)
        and all(
            isinstance(pause, dict) and pause.keys() == {"start_ms", "length_ms", "cut_ms"}
            and all(_milliseconds(n) for n in pause.values())
            for pause in proof["pauses"]
        )
    )


def timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:Z|\+00:00)", value):
        raise Invalid("expected UTC timestamp")
    try:
        when = datetime.fromisoformat(value)
    except ValueError as exc:
        raise Invalid("impossible timestamp") from exc
    if when > datetime.now(UTC):
        raise Invalid("future timestamp")
    return when


def record(kind: str, data: Any, page: str, spec: Mapping[str, Any]) -> None:
    """Reject malformed evidence before any receipt or history can count it."""
    if not isinstance(data, dict):
        raise Invalid("missing or malformed record")
    body = {k: v for k, v in data.items() if k not in PLAN_FIELDS}
    if "page" in data and data["page"] != page:
        raise Invalid("record for another page")
    if kind == "owner_read":
        fields(body, "page fingerprint approved_by recorded_at source note sound_sha256")
        if data.get("page") != page:
            raise Invalid("missing owner page")
        permitted = {name.strip().lower() for name in spec.get("allowed_identities", OWNERS)}
        if str(data.get("approved_by")).strip().lower() not in permitted & OWNERS:
            raise Invalid("approval is not from the owner")
        if (not isinstance(data.get("note", ""), str) or not isinstance(data.get("source"), str)
                or not re.search(r"https://\S+|#\d+", data["source"])
                or ("sound_sha256" in data and not normalize_digest(data["sound_sha256"]))):
            raise Invalid("invalid approval source or note")
        timestamp(data.get("recorded_at"))
    elif kind == "teacher_read":
        fields(body, "page fingerprint tutor_sha256 model date could_count must task plan_sha256 sound_sha256 "
                     "sound_check_run response response_sha256 verdicts must_count before_fingerprint before_plan writer editor "
                     "reviewer recordings_checked about_plan recorded_at step_timestamps owner_question")
        if "before_plan" in data:
            packet = data["before_plan"]
            old = data.get("before_fingerprint")
            current = data.get("fingerprint")
            if (not isinstance(packet, str) or not packet.strip() or not isinstance(old, str)
                    or not (normalize_digest(old) or re.fullmatch("sha256-v2-b64:[A-Za-z0-9_-]{43}", old))
                    or (normalize_digest(old) or old) == (normalize_digest(current) or current)):
                raise Invalid("original plan requires a different original fingerprint")
        if "date" in data:
            day(data["date"])
        questions = data.get("about_plan", [])
        if not isinstance(questions, list) or not all(isinstance(item, str) for item in questions):
            raise Invalid("invalid plan questions")
        times = data.get("step_timestamps", {})
        if not isinstance(times, dict) or not isinstance(data.get("must", []), list):
            raise Invalid("invalid step times or findings")
        for value in times.values():
            timestamp(value)
        fields(data.get("verdicts", {}), "ukrainian_check final_read")
        fields(data.get("sound_check_run", {}), "runner run_id")
        for item in data.get("must", []):
            fields(item, "place issue quote proof status before_count correct_before excerpt_counts added added_before")
            if "added" in item or "added_before" in item:
                counts = item.get("added_before")
                if (item.get("status") != "repaired" or not isinstance(item.get("added"), str)
                        or not re.search(r"\w", item["added"]) or counts != [0, 0]
                        or not all(type(n) is int for n in counts)):
                    raise Invalid("invalid added words or original counts")
            if "excerpt_counts" in item and not excerpt_counts(item["excerpt_counts"]):
                raise Invalid("invalid excerpt counts")
    elif kind == "source_check":
        fields(body, "page sentences checks")
        sentences = data.get("sentences", {})
        if not isinstance(sentences, dict) or not all(isinstance(v, str) for v in sentences.values()):
            raise Invalid("invalid source sentences")
        if not isinstance(data.get("checks"), list):
            raise Invalid("missing source checks")
        for check in data["checks"]:
            fields(check, "page checker date wrote read of text ids faults named settled_in statements")
            if "page" in check and check["page"] != page:
                raise Invalid("source check for another page")
            if "ids" in check and not (isinstance(check["ids"], str) and SENTENCES.fullmatch(check["ids"])):
                raise Invalid("invalid sentence ids")
            day(check.get("date"))
            if not isinstance(check.get("faults", []), list) or not isinstance(check.get("wrote", []), list):
                raise Invalid("invalid source faults or authors")
            for fault in check.get("faults", []):
                fields(fault, "id words kind said why settled")
    elif kind == "language_check":
        if body.keys() - {"sha256", "not in VESUM", "stress"}:
            raise Invalid("unknown language field")
        if not isinstance(data.get("sha256"), str) or not DIGEST.fullmatch(data["sha256"]):
            raise Invalid("invalid language digest")
        for name in ("not in VESUM", "stress"):
            if not isinstance(data.get(name, {}), dict):
                raise Invalid("invalid language findings")
        for info in data.get("not in VESUM", {}).values():
            if not isinstance(info, dict) or info.keys() - {"ULIF", "marked wrong"}:
                raise Invalid("invalid dictionary finding")
    elif kind in {"a1_receipt", "a1_sound"}:
        fields(body, "ukrainian sound links recorded_at sound_recorded_at sound_check_run in_print")
        in_print = data.get("in_print", {})
        if not isinstance(in_print, dict) or not all(
            isinstance(sentence, str) and sentence.strip() and isinstance(reason, str) and reason.strip()
            for sentence, reason in in_print.items()
        ):
            raise Invalid("invalid print-only sentences")
        fields(data.get("ukrainian", {}), "phrases right russianisms sha256 words")
        if not isinstance(data.get("sound", {}), dict):
            raise Invalid("invalid recording list")
        for clip in data.get("sound", {}).values():
            # Acoustic measurements evolve independently. They still enter the signed digest.
            if not isinstance(clip, dict):
                raise Invalid("invalid recording")
            fields({k: v for k, v in clip.items() if not (
                type(v) is int or (type(v) is float and math.isfinite(v))
            )}, "away by edge heard instead listened listened_by listener listener_mode loudness "
                "raw_end raw_pauses said seconds sha256 stress text vowels wait word")
            if "raw_pauses" in clip and not _raw_pauses(clip["raw_pauses"]):
                raise Invalid("invalid recording pause proof")
            if "raw_end" in clip and not _raw_proof(clip["raw_end"], {"start_ms", "cut_ms", "end_ms"}):
                raise Invalid("invalid recording end proof")
        if "sound_recorded_at" in data:
            timestamp(data["sound_recorded_at"])
        if "sound_check_run" in data:
            meta = data["sound_check_run"]
            fields(meta, "host models recorded_at run_id runner sound_sha256")
            timestamp(meta.get("recorded_at"))
    if "recorded_at" in data:
        timestamp(data["recorded_at"])


def settled(fault: Mapping[str, Any]) -> bool:
    value = fault.get("settled")
    return bool(value == "corrected") or bool(isinstance(value, str) and value.startswith("kept:") and value[5:].strip())


def needs_owner(spec: Mapping[str, Any], slug: str, question: bool) -> bool:
    applies = spec.get("applies_to")
    if not isinstance(applies, dict):
        return True
    lesson = re.fullmatch(r"lesson-(\d+)", slug)
    return bool((lesson and int(lesson[1]) in applies.get("lessons", []))
                or (applies.get("when_open_question") is True and question))


def combine(step: Mapping[str, Any], ev: dict[str, Any], checked: Mapping[str, Any], *, candidate: bool) -> None:
    """Use the publisher’s decision for a checked step. Local records supply its supporting detail."""
    sid = step["id"]
    kind = step["proof"]["kind"]
    gate = checked["steps"].get(sid)
    if kind == "owner_read" and gate == "proved" and checked["steps"].get("final_read") == "proved":
        # The publisher compared the two comments at this exact head, including unlinked final readings.
        ev["final_order_checked"] = True
    if gate == "proved" and kind == "github_verdict":
        ev.update(proved=True, has_record=True, unknown=False, reason=None, explanation="Confirmed at this revision.")
    elif gate in ("missing", "unknown"):
        ev.update(proved=False, has_record=True, unknown=gate == "unknown", reason=f"publication_{gate}",
                  explanation=f"Publication check: {gate}.")
    elif candidate and gate is None and step["required_for_publish"] and ev.get("proved") and kind in {
        "teacher_read", "github_verdict", "owner_read", "source_check", "a1_sound",
    }:
        ev.update(proved=False, has_record=True, unknown=True, reason="publication_pending",
                  explanation="Run not confirmed for this revision.")


def public_number(issued: str, description: str, footer: bytes) -> str:
    """Read PageVersion.astro's output. A cached footer from a different edition is not evidence."""
    rows = re.findall(rb"<small data-page-version\b[^>]*>\s*<span[^>]*>Version ([0-9]+\.[0-9]+) [^<]*"
                      rb'<time datetime="([0-9-]+)"[^>]*>[^<]+</time></span> [^ ]+ ([^<]+)</small>', footer)
    if len(rows) != 1:
        raise ValueError("unreadable lesson footer")
    version, date, change = rows[0]
    if date.decode() != issued or html.unescape(change.decode().strip()) != description:
        raise ValueError("footer belongs to another edition")
    return bytes(version).decode()


def release(edition: dict[str, Any] | None, checked: Mapping[str, Any], steps: list[dict[str, Any]]) -> dict[str, Any]:
    required = [s for s in steps if s["required_for_publish"] and s["id"] != "owner_read"]
    missing = [step["id"] for step in required if step["status"] != "done"]
    optional = {"owner_read", *(s["id"] for s in steps if not s["required_for_publish"])}
    missing.extend(sid for sid, state in checked["steps"].items()
                   if state != "proved" and sid not in missing and sid not in optional)
    verdict = checked["verdict"]
    if checked["steps"].get("owner_read") in ("missing", "unknown"):
        remaining = [state for sid, state in checked["steps"].items() if sid != "owner_read"]
        verdict = max(remaining, key=("proved", "missing", "unknown").index, default="unknown")
    return {
        "verdict": verdict, "missing": missing,
        "ready": bool(required and not missing and verdict == "proved"
                      and edition and not edition["selected"]["version"].startswith(("0.9", "draft of "))),
    }


def complete(check: Mapping[str, Any]) -> bool:
    return bool(type(check.get("of")) is int and check["of"] > 0 and type(check.get("read")) is int
                and check["read"] == check["of"] and check.get("checker") not in check.get("wrote", ()))


def accepted_words(data: Any) -> set[str]:
    if not isinstance(data, dict):
        return set()
    nested = data.get("words")
    return set(nested if isinstance(nested, dict) else data)


# Match scripts/story_checks/page.py and scripts/a1_course/ukrainian.py in the lesson repository.
_NOT_READ = {
    "file", "id", "to", "era", "approved", "published", "updated", "type", "kind", "layer", "mark",
    "swatch", "stop", "en", "en_title", "evidenceRefs",
}
_INNERMOST = re.compile(r'<(\w+)\b[^<>]*>([^<]*)</\1>')
_QUOTED_TAG = re.compile(
    r'<(?:q|blockquote)\b|<\w+\b[^<>]*\bclass="(?:[^"]* )?(?:say|old|src-w|src-raw)(?: [^"]*)?"'
)
_BREAK = re.compile(
    r"</?(?:p|li|ul|ol|h\d|div|summary|details|tr|td|th|figcaption|text|title|desc|br|small|button|span|footer)\b[^>]*>"
)
_OLD_LETTER = re.compile("[ѣѢъЪыЫэЭёЁѧѦѫѪѩѨѭѬѱѰѯѮѳѲѵѴѡѠꙋꙊꙗꙖꙑꙐ]")
_WORD = re.compile("[А-Яа-яЄєІіЇїҐґЁё\u0301'-]+")


def _own_lines(text: str) -> Iterable[str]:
    """Keep the author's prose, removing nested quotations from the inside out."""
    text = re.sub(r"<br\b[^<>]*>", "\n", text)
    text = re.sub(r"<(?:img|hr|wbr)\b[^<>]*>|<[^<>]*/>", "", text)

    def untag(match: re.Match[str]) -> str:
        if _QUOTED_TAG.match(match[0]):
            return " ◦ "
        return f"\n{match[2]}\n" if _BREAK.match(match[0]) else match[2]

    while (shorter := _INNERMOST.sub(untag, text)) != text:
        text = shorter
    text = html.unescape(re.sub(r"<[^>]*>", "", _BREAK.sub("\n", text)))
    while (shorter := re.sub(r"«[^«»]*»|„[^„“”]*[“”]|“[^“”]*”", " ◦ ", text)) != text:
        text = shorter
    for line in text.split("\n"):
        old = [word for word in line.split() if _OLD_LETTER.search(word)]
        if len(old) <= 1:
            yield " ".join(word for word in re.sub(r"\S*[A-Za-z\d]\S*", " ", line).split() if word not in old)


def _words(text: str) -> Iterable[str]:
    for token in _WORD.findall(re.sub("[’ʼ]", "'", text)):
        word = token.strip("'-")
        if len(word.replace("\u0301", "")) > 1:
            yield word


def _story_words(data: Any) -> tuple[list[str], list[str]]:
    if not isinstance(data, dict):
        raise Invalid("invalid story")
    prose: list[str] = []
    cards: list[str] = []

    def walk(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            if isinstance(value.get("word"), str) and "meaning" in value:
                cards.extend(_words(unicodedata.normalize("NFC", value["word"])))
            for name, item in value.items():
                if name not in _NOT_READ:
                    walk(item, name)
        elif isinstance(value, list):
            if key in {"text", "sentence"}:
                # A link can divide a word between adjacent pieces.
                parts: list[str] = []
                for part in value:
                    label = part.get("label") if isinstance(part, dict) else part
                    if not isinstance(label, str):
                        raise Invalid("invalid story text")
                    parts.append(label)
                walk("".join(parts))
            else:
                for item in value:
                    walk(item)
        elif isinstance(value, str):
            for line in _own_lines(unicodedata.normalize("NFC", value)):
                prose.extend(_words(line))

    walk(data)
    return prose, cards


def same_words(prior: bytes, current: bytes, *, max_depth: int) -> bool:
    """Compare the ordered words, including repetitions and the stress printed on cards."""
    return _story_words(decode(prior, max_depth=max_depth)) == _story_words(decode(current, max_depth=max_depth))


def unchanged_words(
    root: Path, rel: str, commit: str, current: Path | bytes | None, *, timeout: float, max_depth: int,
) -> bool:
    """A later metadata edit need not invalidate an earlier dictionary check."""
    if current is None or not re.fullmatch("[a-f0-9]{40}", commit):
        return False

    try:
        prior = subprocess.check_output(
            ["git", "show", f"{commit}:{rel}"], cwd=root, env=sanitized_git_env(), timeout=timeout, stderr=subprocess.DEVNULL,
        )
        return same_words(prior, current.read_bytes() if isinstance(current, Path) else current, max_depth=max_depth)
    except (OSError, Invalid, subprocess.SubprocessError):
        return False


def parse_units(raw: bytes | None) -> dict[str, str | None]:
    if not raw:
        return {}
    units: dict[str, str | None] = {}
    try:
        rows = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), delimiter="\t", strict=True)
        if not rows.fieldnames or any(rows.fieldnames.count(key) != 1 for key in ("lesson", "unit")):
            return {}
        for row in rows:
            lesson, unit = row["lesson"] or "", row["unit"] or ""
            if not re.fullmatch(r"[0-9]{1,4}", lesson) or not int(lesson):
                continue
            slug = f"lesson-{int(lesson):02d}"
            valid = slug not in units and re.fullmatch(r"[0-9]{1,2}", unit) and int(unit)
            units[slug] = f"{int(unit):02d}" if valid else None
    except (UnicodeDecodeError, csv.Error):
        return {}
    return units


def parse_prompt_languages(raw: bytes | None) -> dict[tuple[str, str], str | None]:
    """Read plans/prompt-language.tsv (kind, slug, prompt_language). Raises Invalid when present but unreadable."""
    if raw is None:
        return {}
    cols = ("kind", "slug", "prompt_language")
    try:
        lines = raw.decode("utf-8-sig").splitlines(keepends=True)
        start = 0
        while start < len(lines) and lines[start].startswith("#"):
            start += 1
        if start >= len(lines) or not lines[start].strip():
            raise Invalid("missing prompt language header")
        rows = csv.DictReader(io.StringIO("".join(lines[start:])), delimiter="\t", strict=True)
        if not rows.fieldnames or any(rows.fieldnames.count(k) != 1 for k in cols):
            raise Invalid("invalid prompt language header")
        result: dict[tuple[str, str], str | None] = {}
        for row in rows:
            if not any(isinstance(v, str) and v.strip() for v in row.values()):
                continue
            if None in row or any(row[k] is None for k in cols):
                raise Invalid("malformed prompt language row")
            kind, slug, lang = (row[k].strip() for k in cols)
            if not kind or not slug:
                raise Invalid("missing kind or slug")
            result[kind, slug] = lang if (kind, slug) not in result and lang in _PROMPT_LANGUAGES else None
    except (UnicodeDecodeError, csv.Error) as exc:
        raise Invalid("unreadable prompt language table") from exc
    return result


def edition_manifest_record_sha(
    raw: bytes, page: str, edition_sha256: str, *, bundle_sha256: str | None = None, max_depth: int,
) -> str | None:
    """Return the blob sha256 of ``plans/teacher-reads/<page>.json`` from a kept manifest, or None if absent."""
    if bundle_sha256 is not None and hashlib.sha256(raw).hexdigest() != bundle_sha256:
        raise Invalid("edition manifest digest mismatch")
    meta = decode(raw, max_depth=max_depth)
    if (not isinstance(meta, dict) or meta.get("schema") != "page-bundle.v1" or meta.get("page") != page
            or meta.get("sha256") != edition_sha256 or not isinstance(meta.get("files"), dict)):
        raise Invalid("invalid edition manifest")
    blob_sha = meta["files"].get(f"plans/teacher-reads/{page}.json")
    if blob_sha is None and f"plans/teacher-reads/{page}.json" not in meta["files"]:
        return None
    if not isinstance(blob_sha, str) or not DIGEST.fullmatch(blob_sha):
        raise Invalid("invalid edition record digest")
    return blob_sha


def edition_record(raw: bytes, page: str, *, expected_sha256: str | None = None, max_depth: int) -> dict[str, Any]:
    """Read only the small step and role fields of an edition record. Reader prose never leaves this function."""
    if expected_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise Invalid("edition record digest mismatch")
    data = decode(raw, max_depth=max_depth)
    record("teacher_read", data, page, {})
    roles = {}
    for role in ("writer", "editor", "reviewer"):
        val = data.get(role)
        if val is not None and (not isinstance(val, str) or not val.strip() or not val.isprintable()):
            raise Invalid(f"invalid {role}")
        roles[role] = val.strip() if isinstance(val, str) else None
    recorded_at, times, verdicts = data.get("recorded_at"), dict(data.get("step_timestamps") or {}), dict(data.get("verdicts") or {})
    if any(not isinstance(sid, str) or not _STEP_ID.fullmatch(sid) for sid in times):
        raise Invalid("invalid step id")
    if isinstance(recorded_at, str) and "teacher_read" not in times:
        times["teacher_read"] = recorded_at
    if any(not isinstance(v, str) or not _PUBLIC_LINK.fullmatch(v) or not v.isprintable() for v in verdicts.values()):
        raise Invalid("invalid verdict link")
    step_ids = list(dict.fromkeys((*times, *verdicts)))
    steps = [{"id": sid, "when": times.get(sid), **({"url": verdicts[sid]} if sid in verdicts else {})} for sid in step_ids]
    return {**roles, "recorded_at": recorded_at, "steps": steps}


def empty_said_rows(raw: bytes | None) -> dict[str, str]:
    """Read only the literal MISHEARD_SOUND table. Never import or execute the lesson script."""
    if not raw or len(raw) > 512 * 1024:  # not-a-parameter: bound the source before parsing
        return {}
    try:
        tree = ast.parse(raw.decode("utf-8"))
        tables = [
            node.value for node in tree.body
            if isinstance(node, ast.Assign) and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "MISHEARD_SOUND"
        ]
        if len(tables) != 1 or not isinstance(table := tables[0], ast.Dict):
            return {}
        rows = ast.literal_eval(table)
    except (ValueError, SyntaxError, TypeError, RecursionError, MemoryError):
        return {}
    if len(rows) != len(table.keys) or not all(
        isinstance(key, str) and DIGEST.fullmatch(key) and isinstance(pair, tuple)
        and len(pair) == 2 and all(isinstance(s, str) for s in pair)
        for key, pair in rows.items()
    ):
        return {}
    return {key: word for key, (word, heard) in rows.items() if heard == ""}


def reading_change(data: Mapping[str, Any], *, max_depth: int) -> str | None:
    """Only the reader's answers can establish which ordering exceptions apply."""
    response = data.get("response")
    if not isinstance(response, str) or not response.strip():
        return None
    if (
        "response_sha256" in data
        and normalize_digest(data["response_sha256"]) != hashlib.sha256(response.encode()).hexdigest()
    ):
        return None
    try:
        replies = [decode(line, max_depth=max_depth) for line in response.splitlines() if line.strip()]
    except Invalid:
        return None
    if not all(isinstance(a, dict) and isinstance(a.get("must"), list) for a in replies):
        return None
    if "page" in data and any("page" in a and a["page"] != data["page"] for a in replies):
        return None
    current = normalize_fingerprint(data.get("fingerprint"))
    reply_fps = [normalize_fingerprint(a.get("fingerprint")) for a in replies]
    if current is None or reply_fps[-1] != current:
        return None
    before = normalize_fingerprint(data.get("before_fingerprint"))
    if before is not None and reply_fps[0] == before != current:
        return "repaired"
    must_count = data.get("must_count")
    if (
        isinstance(data.get("must"), list)
        and not data["must"]
        and (must_count is None or (type(must_count) is int and must_count == 0))
        and "before_fingerprint" not in data
        and all(fp == current and not a["must"] for fp, a in zip(reply_fps, replies, strict=True))
    ):
        return "unchanged"
    return None


def predecessors(
    sid: str, needs: list[str], change: str | None, steps: Mapping[str, Mapping[str, Any]], *, a1: bool,
) -> set[str]:
    """Match teacher_read.validate_step_order, including the dependencies of parallel A1 work."""
    result = set(needs)
    if change:
        if sid == "ukrainian_check" and change == "unchanged":
            result.discard("teacher_read")
        elif sid == "teacher_repairs":
            result.discard("ukrainian_check")
            result.add("teacher_read")
        elif sid == "teacher_reread" and change == "unchanged":
            result.discard("teacher_repairs")
            if a1:
                # Monitor can already have replaced the empty repairs step with its prerequisite.
                result.discard("ukrainian_check")
            result.add("teacher_read")
        elif sid == "final_read":
            result.add("ukrainian_check")
            if change == "unchanged":
                result.add("teacher_repairs")
                if a1 or "teacher_reread" in result:
                    result.add("teacher_read")
    if a1:
        redo = steps.get("sound", {}).get("redo") or {}
        if sid == "final_read" or sid in redo.get("invalidates", []):
            result.add("sound")
        if sid in {"teacher_read", "ukrainian_check", "teacher_repairs", "teacher_reread"} and "sound" in result:
            result.remove("sound")
            prior = "edit" if sid in {"teacher_read", "ukrainian_check"} else "auto_checks"
            result.update(steps.get(prior, {}).get("needs", []))
        elif sid == "sound":
            result.discard("auto_checks")
            result.update(steps.get("edit", {}).get("needs", []))
        elif sid == "publish":
            result.add("auto_checks")
    return result


def repeated_after_repair(
    steps: Sequence[Mapping[str, Any]], sid: str, dep: str, times: Mapping[str, datetime | None],
) -> bool:
    """A text repair repeats earlier checks. The first reading keeps its time if a later one needs both."""
    read, repeated = times.get(sid), times.get(dep)
    if read is None or repeated is None:
        return False
    repairs = {step["id"] for step in steps if sid in step.get("needs", [])}
    return any(
        (repaired := times.get(repair)) is not None and read < repaired <= repeated
        for later in steps if dep in later.get("needs", []) for repair in repairs.intersection(later.get("needs", []))
    )
