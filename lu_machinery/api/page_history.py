"""The permanent history of a content page (``page-history.v1``): its tasks, review verdicts and messages (#2805).

Telemetry events and message bodies are deleted after 30 days, and task records are archived. What was done to a
page stays here: one JSON file per page, ``batch_state/page-history/<kind>/<slug>.json``, outside every retention
rule and named in ``config/backup-allowlist.json``. The files are local state and never go to a public repository.

The publisher records its latest check, including refusals, separately from the tasks that supplied proof.
The dispatcher adds a settled task that names its page (``record_settled``), and the
page-life collector adds everything else it links to the page on each refresh: tasks found by path or pull request,
verdicts and Fleet Comms messages. Rows are only added or completed, never removed: ``add`` reads the file again
under one lock, merges by the row's key and replaces the file in one step, so two writers lose nothing and an
event recorded twice stands there once. A file that cannot be read is never overwritten; every failure is a
``HistoryError`` whose ``code`` the caller shows.

What a row never holds: a prompt's text, a server path, a secret, a private tutor text, or the name, prompt and
files of a private task beyond its id. The calls do not show that id either (``public_view``).
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import sqlite3
import stat
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any

from lu_machinery.api import opsec_scan
from lu_machinery.common import json_depth
from lu_machinery.secret_redactor import redact_text
from lu_machinery.telemetry import emit

SCHEMA_VERSION = "page-history.v1"
DIR_NAME = "page-history"
# The runs of a regular prompt (lu_machinery/regular_prompts.py). Their messages can name an open security hole, so
# a message that belongs to one or names one is kept without its text, for good.
PROMPT_KIND = "prompt/"
_BODY_RETRY = timedelta(days=1)  # not-a-parameter: how long a message waits for a body that cannot be read
LOCK_NAME = ".lock"
# A settlement never waits longer for the lock; the collector's next refresh adds a row it skipped.
LOCK_WAIT_S = 5.0  # not-a-parameter: structural bound of one lock wait
MAX_RECORD_BYTES = 32 * 1024 * 1024  # not-a-parameter: structural read and write guard of one page's file
MAX_TEXT_CHARS = 20_000  # not-a-parameter: structural bound of one stored message text
_MAX_JSON_DEPTH = 32  # not-a-parameter: JSON parser stack-depth guard

# Each list with the fields that identify one event and the time that orders two versions of it.
_LISTS: dict[str, tuple[tuple[str, ...], str]] = {
    "tasks": (("task_id", "run_nonce"), "finished_at"),
    "verdicts": (("pr", "reviewed_sha", "task_id", "review_round"), "recorded_at"),
    "fleet_messages": (("message_id",), "created_at"),
    "comparisons": (("comparison_id",), "recorded_at"),
}
_REQUIRED_LISTS = ("tasks", "verdicts", "fleet_messages")
# All that is kept of a private task or of a message a private task sent or received.
_PRIVATE_FIELDS = frozenset({
    "task_id", "run_nonce", "status", "mode", "started_at", "finished_at", "match_kind", "private",
    "message_id", "kind", "sender", "recipients", "created_at", "text_withheld", "publication_proof",
})
# Markers of private tutor material, which is never stored or returned as text.
_PRIVATE_TEXT_MARKERS = ("PRIVATE_TUTOR_PROMPT", "private-tutor", "tutor-prompt")

_PAGE = re.compile(r"([a-z0-9][a-z0-9_-]{0,63})/([a-z0-9][a-z0-9_-]{0,127})")
_PAGE_IN_TEXT = re.compile(rf"(?<![A-Za-z0-9_-]){_PAGE.pattern}(?![A-Za-z0-9_-])")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}")
_RUN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_SHA = re.compile(r"[0-9a-f]{7,64}")
_SHA64 = re.compile(r"[0-9a-f]{64}")
_FILE_NAME = re.compile(r"[\w][\w. +-]{0,159}")


class HistoryError(RuntimeError):
    """A page's record could not be read or written; ``code`` says why, without a path."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# --- Values ---------------------------------------------------------------------------------------------------------


def _text(value: object, pattern: re.Pattern[str]) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) and ".." not in value else None


def _number(value: object) -> int | float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _count(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _when(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    moment = moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _relative_paths(value: object) -> list[str]:
    """The repository-relative paths of a list; an absolute path or one that leaves the repository is dropped."""
    paths = [raw.strip() for raw in (value if isinstance(value, (list, tuple)) else []) if isinstance(raw, str)]
    return [path for path in dict.fromkeys(paths) if path.isprintable() and path[:1] != "~" and "\\" not in path
            and not {"", ".", ".."} & set(path.split("/"))]


def looks_private(text: str, name: str = "") -> bool:
    """Whether a text, or the file it came from, is private tutor material."""
    low = name.lower()
    return ("tutor" in low and "private" in low) or any(marker in text for marker in _PRIVATE_TEXT_MARKERS)


def clean_text(text: str) -> tuple[str | None, str | None]:
    """``(text, None)`` without secrets, server paths and host names, or ``(None, reason)`` when it must stay out."""
    if looks_private(text):
        return None, "private_tutor_text"
    cleaned = redact_text(text) or ""
    findings = opsec_scan.scan_text(cleaned)
    if not findings:
        return cleaned, None
    for finding in sorted(findings, key=lambda item: item.start, reverse=True):
        cleaned = f"{cleaned[:finding.start]}[removed]{cleaned[finding.end:]}"
    if opsec_scan.scan_text(cleaned):
        return None, "server_details"
    return cleaned, None


def task_prs(record: Mapping[str, Any], repos: Mapping[str, Any] | None = None) -> list[int]:
    """The pull requests a task record or event names: the one it was started for, those it opened or delivered.

    An event names them by number, a record as ``owner/name#N``; one of another repository is left out.
    A reader of many records passes the fleet registry as ``repos``; otherwise it is read for each record.
    """
    scope = record.get("pr_scope")
    named = [record.get("pr"), scope.get("number") if isinstance(scope, Mapping) else None]
    for field in ("prs", "delivery_prs", "opened_prs"):
        refs = record.get(field)
        if isinstance(refs, list) and any(isinstance(ref, str) for ref in refs):
            refs = emit._delivery_numbers(refs, record.get("repo"), repos)
        named += refs if isinstance(refs, list) else []
    return list(dict.fromkeys(number for ref in named if (number := _count(ref)) is not None))


def task_paths(record: Mapping[str, Any]) -> list[str]:
    """The repository paths a task owns by its order, by a later grant or by its pull request's scope."""
    grants, scope = record.get("owned_path_grants"), record.get("pr_scope")
    lists = [record.get("owned_paths"), *(grant.get("owned_paths") for grant in (grants if isinstance(grants, list) else [])
                                          if isinstance(grant, Mapping)),
             scope.get("paths") if isinstance(scope, Mapping) else None]
    return list(dict.fromkeys(path for paths in lists for path in _relative_paths(paths)))


# --- Rows -----------------------------------------------------------------------------------------------------------


def task_cause(task: Mapping[str, Any]) -> str | None:
    """The dispatcher's typed cause of a run that did not succeed; the free text of an error stays out."""
    codes = (task.get("cause"), task.get("timeout_code"), task.get("settle_cause"), task.get("never_started_reason"))
    return next((code for value in codes if (code := _text(value, _LABEL))), None)


def task_row(task: Mapping[str, Any], *, match_kind: str, matched_by: object = None, private: bool = False,
             prompt_private: bool | None = None) -> dict[str, Any]:
    """One settled task, from its dispatcher record or from the collector's row of it."""
    options = task.get("options")
    prompt_file = options.get("prompt_file") if isinstance(options, Mapping) else None
    prompt_name = PurePosixPath(prompt_file).name if isinstance(prompt_file, str) else task.get("prompt_name")
    pulls = task_prs(task)
    return _visible({
        "task_id": _text(task.get("task_id"), _LABEL),
        "run_nonce": _text(task.get("run_nonce"), _LABEL),
        "agent": _text(task.get("agent"), _LABEL),
        "model": _text(task.get("resolved_model") or task.get("model"), _LABEL),
        "effort": _text(task.get("effort"), _LABEL),
        "mode": _text(task.get("mode"), _LABEL),
        "repo": _text(task.get("repo"), _LABEL),
        "status": _text(task.get("status"), _LABEL),
        "cause": task_cause(task),
        "started_at": _when(task.get("running_at") or task.get("started_at") or task.get("admitted_at")),
        "finished_at": _when(task.get("finished_at")),
        "duration_s": _number(task.get("duration_s")),
        "vendor_cost_usd": _number(task.get("vendor_cost_usd")),
        "pr": pulls[0] if pulls else None,
        "prs": pulls,
        "head_sha": _text(task.get("head_sha"), _SHA),
        "start_sha": _text(task.get("worktree_start_sha"), _SHA),
        "allowance": _allowance(task.get("allowance")),
        "owned_paths": task_paths(task),
        "match_kind": match_kind,
        "matched_by": matched_by if isinstance(matched_by, str) else None,
        "prompt_name": _text(prompt_name, _FILE_NAME),
        "prompt_sha256": _text(task.get("prompt_sha256"), _SHA),
        "prompt_private": prompt_private,
        "result_sha256": _text(task.get("result_sha256"), _SHA),
        "private": private,
    })


def _allowance(value: object) -> dict[str, Any] | None:
    """The weekly allowance of a task's account at its start and end; a side the meter did not tell stays out."""
    if not isinstance(value, Mapping):
        return None
    sides = {side: {"remaining_pct": left, "at": _when(reading.get("at"))} for side in ("start", "finish")
             if isinstance(reading := value.get(side), Mapping) and (left := _number(reading.get("remaining_pct"))) is not None}
    return {"pool": _text(value.get("pool"), _LABEL), **sides} if sides else None


def verdict_row(verdict: Mapping[str, Any]) -> dict[str, Any]:
    """One recorded review verdict, from the collector's ``review.round`` row."""
    model = _text(verdict.get("model"), _LABEL)
    return _visible({
        "pr": _count(verdict.get("pr")),
        "reviewed_sha": _text(verdict.get("reviewed_sha"), _SHA),
        "task_id": _text(verdict.get("task_id"), _LABEL),
        "review_round": _count(verdict.get("review_round")),
        "repo": _text(verdict.get("repo"), _LABEL),
        "verdict": _text(verdict.get("verdict"), _LABEL),
        "reviewer_model": model,
        "reviewer_family": _family(model),
        "review_profile": _text(verdict.get("review_profile"), _LABEL),
        "recorded_at": _when(verdict.get("ts")),
    })


def _family(model: str | None) -> str | None:
    from lu_machinery.review.second_seat import (  # noqa: PLC0415  # lazy-ok: half a second a settling task never needs
        IdentityError,
        concrete_family,
    )

    if model is None:
        return None
    try:
        return concrete_family(model, what="reviewer")
    except IdentityError:
        return None


def _nonneg_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def comparison_row(data: Mapping[str, Any]) -> dict[str, Any]:
    """One recorded comparison or clean-start writer check: fingerprints, run names, models, times and choice only."""
    words_raw = data.get("prompt_words")
    words = (
        {"cyrillic": cyr, "latin": lat}
        if isinstance(words_raw, Mapping)
        and (cyr := _nonneg_int(words_raw.get("cyrillic"))) is not None
        and (lat := _nonneg_int(words_raw.get("latin"))) is not None
        else None
    )
    raw_judges = data.get("judges")
    judges: list[dict[str, Any]] = []
    if isinstance(raw_judges, list):
        for item in raw_judges:
            if not isinstance(item, Mapping):
                continue
            judges.append(_visible({
                "task_id": _text(item.get("task_id"), _RUN_NAME),
                "run_nonce": _text(item.get("run_nonce"), _RUN_NAME),
                "model": _text(item.get("model"), _LABEL),
                "started_at": _when(item.get("started_at")),
                "finished_at": _when(item.get("finished_at")),
                "prompt_sha256": _text(item.get("prompt_sha256"), _SHA64),
                "result_sha256": _text(item.get("result_sha256"), _SHA64),
                "choice": item.get("choice") if item.get("choice") in ("new", "old") else None,
                "choice_sha256": _text(item.get("choice_sha256"), _SHA64),
            }))
    return _visible({
        "comparison_id": _text(data.get("comparison_id"), _SHA64),
        "recorded_at": _when(data.get("recorded_at")),
        "writer_run": _text(data.get("writer_run"), _RUN_NAME),
        "writer_model": _text(data.get("writer_model"), _LABEL),
        "writer_started_at": _when(data.get("writer_started_at")),
        "writer_finished_at": _when(data.get("writer_finished_at")),
        "prompt_sha256": _text(data.get("prompt_sha256"), _SHA64),
        "instructions_sha256": _text(data.get("instructions_sha256"), _SHA64),
        "prompt_words": words,
        "prompt_language": data.get("prompt_language") if data.get("prompt_language") in ("uk", "en", "unknown") else None,
        "new_sha256": _text(data.get("new_sha256"), _SHA64),
        "old_sha256": _text(data.get("old_sha256"), _SHA64),
        "judges": judges,
        "winner": data.get("winner") if data.get("winner") in ("new", "old", "split") else None,
    })


def _visible(row: Mapping[str, Any]) -> dict[str, Any]:
    """The row without empty values and, when it is private, without all that describes the work."""
    return {name: value for name, value in row.items()
            if value is not None and value is not False and value != []
            and (not row.get("private") or name in _PRIVATE_FIELDS)}


# --- The file -------------------------------------------------------------------------------------------------------


def _split(page: str) -> tuple[str, str]:
    match = _PAGE.fullmatch(page)
    if match is None:
        raise HistoryError("page_name_invalid")
    return match[1], match[2]


def _load(batch_state: Path, page: str) -> dict[str, Any] | None:
    kind, slug = _split(page)
    try:
        fd = os.open(batch_state / DIR_NAME / kind / f"{slug}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as stream:
            regular = stat.S_ISREG(os.fstat(fd).st_mode)
            raw = stream.read(MAX_RECORD_BYTES + 1) if regular else b""
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise HistoryError("record_unreadable") from exc
    if len(raw) > MAX_RECORD_BYTES:
        raise HistoryError("record_too_large")
    try:
        document = json_depth.loads(raw, max_depth=_MAX_JSON_DEPTH)
    except (ValueError, RecursionError) as exc:
        raise HistoryError("record_damaged") from exc
    if (not isinstance(document, dict) or document.get("schema_version") != SCHEMA_VERSION
            or document.get("page") != page
            or not all(isinstance(document.get(name), list) and all(isinstance(row, dict) for row in document[name])
                       for name in _REQUIRED_LISTS)
            or any(name in document and not (isinstance(document[name], list) and all(isinstance(row, dict) for row in document[name]))
                   for name in _LISTS)):
        raise HistoryError("record_damaged")
    for name in _LISTS:
        document.setdefault(name, [])
    return document


def read(batch_state: Path, page: str) -> dict[str, Any]:
    """The page's record, or one with empty lists when nothing was recorded yet; ``HistoryError`` when unreadable."""
    kind, slug = _split(page)
    return _load(batch_state, page) or {
        "schema_version": SCHEMA_VERSION, "page": page, "kind": kind, "slug": slug, "updated_at": None,
        **{name: [] for name in _LISTS},
    }


@contextmanager
def locked(directory: Path, wait_s: float) -> Iterator[None]:
    fd = os.open(directory / LOCK_NAME, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise HistoryError("lock_busy") from None
                # flock has no timeout; this poll interval bounds the wait to wait_s.
                time.sleep(0.05)  # not-a-parameter: lock poll step  # nosemgrep: python.lang.best-practice.arbitrary-sleep
        yield
    finally:
        os.close(fd)


def _merge_row(old: Mapping[str, Any], new: Mapping[str, Any], time_field: str) -> dict[str, Any]:
    """Both versions of one event: the later one decides, the other fills what it does not say.

    A source knows less as it ages (an archived task record, for one), so an empty value never erases a known one
    and the lists are united, in one order whoever writes last.
    """
    first, last = (old, new) if str(new.get(time_field) or "") >= str(old.get(time_field) or "") else (new, old)
    row = {**_visible(first), **_visible(last)}
    row.update({name: sorted({*first.get(name, ()), *last.get(name, ())}) for name in ("prs", "owned_paths") if name in row})
    return _visible(row)


def merged(document: Mapping[str, Any], rows: Mapping[str, Iterable[Mapping[str, Any]]]) -> dict[str, Any]:
    """The record with ``rows`` (by list name) added; equal to ``document`` when they say nothing new."""
    result = dict(document)
    for name, (key_fields, time_field) in _LISTS.items():
        by_key = {tuple(row.get(field) for field in key_fields): dict(row) for row in (document.get(name) or ())}
        for row in rows.get(name, ()):
            key = tuple(row.get(field) for field in key_fields)
            if not any(key):
                continue  # its source names no event
            if key in by_key:
                if name == "comparisons":
                    continue  # A recorded comparison is permanent and never overwritten.
                by_key[key] = _merge_row(by_key[key], row, time_field)
            else:
                by_key[key] = _visible(dict(row))
        result[name] = sorted(by_key.values(), key=lambda row: (str(row.get(time_field) or ""),
                                                                [str(row.get(field)) for field in key_fields]))
    return result


def publication_result(head: str, checks: Iterable[tuple[str, str]]) -> dict[str, Any]:
    """Reduce all runs of each step. A later success cannot erase an earlier failure in the same check."""
    outcomes = ("proved", "missing", "unknown")
    steps: dict[str, str] = {}
    for step, outcome in checks:
        if not isinstance(step, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", step):
            raise ValueError("invalid publication step")
        steps[step] = max(steps.get(step, "proved"), outcome, key=outcomes.index)
    return {"head": head, "steps": steps, "verdict": max(steps.values(), key=outcomes.index, default="unknown")}


def add(batch_state: Path, page: str, rows: Mapping[str, Sequence[Mapping[str, Any]]], *,
        publication: Mapping[str, Any] | None = None,
        now: datetime | None = None, wait_s: float = LOCK_WAIT_S) -> dict[str, Any]:
    """Merge ``rows`` into the page's record and return it; nothing is written when they say nothing new."""
    kind, slug = _split(page)
    root = batch_state / DIR_NAME
    try:
        (root / kind).mkdir(mode=0o700, parents=True, exist_ok=True)
        with locked(root, wait_s):
            current = read(batch_state, page)
            document = merged(current, rows)
            if publication is not None:
                document["publication"] = dict(publication)
            if document == current:
                return current
            document["updated_at"] = _when((now or datetime.now(UTC)).isoformat())
            data = (json.dumps(document, ensure_ascii=False, allow_nan=False, indent=1) + "\n").encode()
            if len(data) > MAX_RECORD_BYTES:
                raise HistoryError("record_too_large")
            replace_file(root / kind, f"{slug}.json", data)
            return document
    except (OSError, ValueError) as exc:
        raise HistoryError("record_not_written") from exc


def replace_file(directory: Path, name: str, data: bytes) -> None:
    """Put ``data`` in place of a private file in one durable step."""
    staged = directory / f".{name}.{uuid.uuid4().hex}.tmp"
    try:
        with open(staged, "xb", opener=lambda path, flags: os.open(path, flags, 0o600)) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, directory / name)
    finally:
        staged.unlink(missing_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def record_settled(record: Mapping[str, Any], batch_state: Path) -> None:
    """Add a settled task to the record of the page it names; a task without a page has none. May raise."""
    page = emit.page_reference(record.get("page"))
    if page is not None:
        private = emit.record_visibility(record) != emit.PUBLIC
        add(batch_state, page, {"tasks": [task_row(record, match_kind="page_label", private=private)]})


# --- Messages -------------------------------------------------------------------------------------------------------

_MESSAGES = """
SELECT m.message_id, m.kind, m.sender, m.recipient, m.created_at, m.body_inline, m.body_artifact_id,
       meta.provenance_json
FROM comms_messages m LEFT JOIN authority_message_metadata meta ON meta.message_id = m.message_id
WHERE m.created_at >= ? ORDER BY m.created_at, m.message_id
"""
# A message to several recipients has no recipient of its own; its deliveries name them. CROSS JOIN makes SQLite take
# the messages first: from the deliveries it would look up the message of each one ever sent, only to drop it by date.
_RECIPIENTS = """
SELECT m.message_id, d.recipient FROM comms_messages m CROSS JOIN authority_deliveries d
WHERE d.message_id = m.message_id AND m.recipient IS NULL AND m.created_at >= ? ORDER BY d.recipient
"""


def message_rows(plane_root: Path, *, since: datetime, pages: Collection[str], pages_of_task: Mapping[str, set[str]],
                 known: Mapping[str, Collection[str]], is_private: Callable[[str], bool | None]) -> dict[str, list[dict[str, Any]]]:
    """The new messages of each page since ``since``: a message belongs to a page by three links.

    Its own page label, a task of the page that sent or received it, or the page's name (``<kind>/<slug>``) in the
    first characters the store keeps inline. ``known`` holds the message ids a page's record already has.
    A private party withholds the text. An undecided party (None) defers the message until the next refresh.
    """
    from lu_machinery.fleet_comms.artifacts import (  # noqa: PLC0415  # lazy-ok: a settling task reads no messages
        ArtifactStore,
        ArtifactStoreError,
    )

    found: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
    # Most messages mention no page. Only run the full token scan when a
    # known kind occurs. Task links and explicit labels are independent.
    prefixes = tuple({page.partition("/")[0] + "/" for page in pages})
    start = since.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    try:
        with ArtifactStore.open_readonly(root=plane_root) as store:
            # A group and its deliveries commit together. Read messages first so a concurrent
            # publish cannot give us a message whose recipients we already missed.
            messages = store.connection.execute(_MESSAGES, (start,)).fetchall()
            recipients: defaultdict[str, list[str]] = defaultdict(list)
            for message_id, name in store.connection.execute(_RECIPIENTS, (start,)):
                recipients[message_id].append(name)
            for row in messages:
                message_id, kind, sender, recipient, created_at, inline, artifact_id, provenance = tuple(row)
                parties = [sender, *([recipient] if recipient else recipients.get(message_id, []))]
                text_hint = inline if inline and any(prefix in inline for prefix in prefixes) else ""
                links = _links(provenance, text_hint, parties, pages, pages_of_task)
                about_prompt = any(page.startswith(PROMPT_KIND) for page in links)
                links = {page: link for page, link in links.items() if message_id not in known.get(page, ())}
                if not links:
                    continue
                privacy = [is_private(name) for name in parties]
                if None in privacy:
                    continue  # Even a row without text would make this id permanent.
                message: dict[str, Any] = {
                    "message_id": message_id, "kind": _text(kind, _LABEL), "sender": _text(sender, _LABEL),
                    "recipients": [name for name in parties[1:] if _text(name, _LABEL)], "created_at": _when(created_at),
                }
                if any(privacy):
                    message.update(private=True, text_withheld="private_task")
                elif about_prompt:
                    message.update(text_withheld="prompt_run")
                else:
                    try:
                        body = store.read_bytes(artifact_id).decode("utf-8", "replace")
                    except (ArtifactStoreError, OSError):  # its start alone cannot tell whether the rest names a prompt
                        if (sent := message["created_at"]) and datetime.fromisoformat(sent) > datetime.now(UTC) - _BODY_RETRY:
                            continue  # the next refresh asks again
                        body = None
                    names_prompt = body and PROMPT_KIND in body and any(
                        name[1] + "/" == PROMPT_KIND for name in _PAGE_IN_TEXT.finditer(body))
                    text, withheld = (None, "not_checked") if body is None else (None, "prompt_run") if names_prompt else clean_text(body)
                    message.update(text=None if text is None else text[:MAX_TEXT_CHARS], text_withheld=withheld,
                                   text_truncated=text is not None and len(text) > MAX_TEXT_CHARS)
                for page, link in links.items():
                    found[page].append(_visible({**message, "match_kind": link}))
    except (ArtifactStoreError, sqlite3.Error, OSError) as exc:
        raise HistoryError("messages_unreadable") from exc
    return dict(found)


def _links(provenance: str | None, text: str, parties: Sequence[str], pages: Collection[str],
           pages_of_task: Mapping[str, set[str]]) -> dict[str, str]:
    links = {match[0]: "named_in_text" for match in _PAGE_IN_TEXT.finditer(text) if match[0] in pages}
    links |= {page: "task" for party in parties for page in pages_of_task.get(party, ())}
    # A JSON key can spell Page with escapes.
    if not provenance or ("Page" not in provenance and "\\" not in provenance):
        return links
    try:
        label = json_depth.loads(provenance, max_depth=_MAX_JSON_DEPTH).get("Page")
    except (ValueError, AttributeError, RecursionError):
        label = None
    if isinstance(label, str) and _PAGE.fullmatch(label):
        links[label] = "page_label"
    return links


# --- What the calls show --------------------------------------------------------------------------------------------


def public_view(row: Mapping[str, Any]) -> dict[str, Any]:
    """A row as the calls show it: a private one without its task, sender, recipient and message id."""
    if not row.get("private"):
        return dict(row)
    return {name: value for name, value in row.items()
            if name not in {"task_id", "run_nonce", "sender", "recipients", "message_id", "publication_proof"}}
