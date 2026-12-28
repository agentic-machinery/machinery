"""The CTO retro decisions ledger: one parser for the Monitor API and the validator CLI.

Each weekly retro is one dated folder, ``<retros dir>/<YYYY-MM-DD>/``, holding the retro
documents and ``decisions.yaml``. Two schemas parse:

- ``retro-decisions.v1``: ``id``, ``change``, ``repo``, ``milestone``, ``issues``, ``owner``,
  ``status``, ``status_reason``, ``evidence`` and ``updated`` on every decision.
- ``retro-decisions.v2``: the same ten keys plus ``review_by`` and ``successor_ids``, with the
  per-row rules V1 (``review_by``), V2 (``successor_ids``), V4 (``status_reason``) and
  V5 (``evidence``). The statuses are the same six.

The API (``lu_machinery.api.cto_retros_router``) serves the ten v1 keys for both schemas. The
``validate`` command adds the cross-ledger rules: V3 (each successor exists in a strictly later
retro), V7 (every open v2 row's ``review_by`` is after the newest retro), V8 (the newest retro
takes at most five changes, and no more than were finished since the one before it) and, with
``--as-of``, the due list and the missed-retro check. V6 (ids unique across ledgers) holds by
construction: every id must name its own folder's date, and folder names are unique dates.

Reads fail closed. A missing, unreadable or invalid ``decisions.yaml`` is a typed reason,
never an empty or all-done list. A reason names the file, decision index and field, never the
value. Free text passes through secret and OPSEC redaction.
"""

from __future__ import annotations

import argparse
import os
import re
import stat
import sys
import unicodedata
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from lu_machinery.api.opsec_scan import scan_text
from lu_machinery.secret_redactor import redact_text

SCHEMA_V1 = "retro-decisions.v1"
SCHEMA_V2 = "retro-decisions.v2"
DECISIONS_FILE = "decisions.yaml"
STATUSES: tuple[str, ...] = ("not_started", "slotted", "in_progress", "done", "rejected", "carried_over")
OPEN_STATUSES = frozenset({"not_started", "slotted", "in_progress"})
REDACTED = "[redacted]"
# V1: an open row is reviewed again at most four weekly retros after its last update.
REVIEW_WINDOW_DAYS = 28
DEFAULT_MAX_RETRO_AGE_DAYS = 7
# V8 (machinery#3335) binds retros after this day; the ledgers up to it were written without the rule.
INTAKE_RULE_AFTER = date(2026, 12, 28)
MAX_NEW_CHANGES = 5  # not-a-parameter: part of ledger rule V8, the same on every host

_MAX_DECISIONS_BYTES = 512 * 1024
_MAX_DECISIONS = 500
_MAX_LIST_ITEMS = 50
_MAX_TEXT = 2000
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
_ID_RE = re.compile(r"R([0-9]{8})-([1-9][0-9]{0,5})", re.ASCII)
REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.-]{1,100}", re.ASCII)
_ISSUE_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.-]{1,100})#([1-9][0-9]{0,9})", re.ASCII)
_HTTPS_URL_RE = re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[^\s]*)?", re.ASCII)
# The secret redactor reads a commit SHA as an opaque token; an exact commit URL is kept as a link.
_COMMIT_URL_RE = re.compile(
    r"https://github\.com/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9_.-]{1,100}/commit/[0-9a-f]{40}", re.ASCII
)
_TOP_KEYS = frozenset({"schema", "retro_date", "decisions"})
_V1_KEYS = frozenset(
    {"id", "change", "repo", "milestone", "issues", "owner", "status", "status_reason", "evidence", "updated"}
)
_V2_ONLY_KEYS = frozenset({"review_by", "successor_ids"})
_KEYS = {SCHEMA_V1: _V1_KEYS, SCHEMA_V2: _V1_KEYS | _V2_ONLY_KEYS}
# Controls, format (bidi), surrogate, private-use and unassigned code points: a surrogate cannot be
# encoded in the JSON response, and the others hide or reorder what the page shows.
_HIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})


class _Invalid(ValueError):
    """``decisions.yaml`` breaks the schema; the message names the field, never its value."""


class LedgerUnavailable(Exception):
    """One retro's ledger cannot be read as valid: ``reason`` is typed, ``detail`` names the field."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


def parse_retro_date(value: str) -> date | None:
    """The calendar date ``value`` names in exactly ``YYYY-MM-DD`` form, else ``None``."""
    if not _DATE_RE.fullmatch(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def dated_folders(base: Path) -> tuple[list[tuple[date, Path]], list[str]]:
    """The real dated folders of ``base``, newest first, and the date-named entries that are not one.

    ``OSError`` when ``base`` itself cannot be listed.
    """
    folders: list[tuple[date, Path]] = []
    rejected: list[str] = []
    with os.scandir(base) as iterator:
        entries = list(iterator)
    for entry in entries:
        parsed = parse_retro_date(entry.name)
        if parsed is None:
            continue
        try:
            is_folder = stat.S_ISDIR(entry.stat(follow_symlinks=False).st_mode)
        except OSError:
            is_folder = False
        if not is_folder:
            rejected.append(entry.name)
            continue
        folders.append((parsed, base / entry.name))
    return sorted(folders, key=lambda item: item[0], reverse=True), sorted(rejected)


class _NoAliasLoader(yaml.SafeLoader):
    """A safe loader that refuses aliases, so a small file cannot expand into a large object graph."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            event = self.get_event()
            raise yaml.composer.ComposerError(None, None, "aliases are not allowed", event.start_mark)
        return super().compose_node(parent, index)


def _plain(value: str) -> str:
    """One line of text with secrets and every OPSEC scanner finding replaced."""
    line = redact_text(" ".join(value.split())) or ""
    findings = sorted(scan_text(line), key=lambda finding: finding.start)
    parts: list[str] = []
    position = 0
    for finding in findings:
        if finding.start >= position:
            parts.append(line[position : finding.start])
            parts.append(REDACTED)
        position = max(position, finding.end)
    parts.append(line[position:])
    return "".join(parts)


def _visible(value: str, where: str) -> str:
    """``value`` as one line, or ``_Invalid`` when it holds a character the response or page cannot show as is."""
    line = " ".join(value.split())
    if any(unicodedata.category(character) in _HIDDEN_CATEGORIES for character in line):
        raise _Invalid(f"{where}: has a control, format, surrogate or unassigned character")
    return line


def _text(raw: dict[str, Any], key: str, where: str, *, required: bool = True, nullable: bool = False) -> str | None:
    value = raw.get(key)
    if value is None and nullable:
        return None
    if not isinstance(value, str):
        raise _Invalid(f"{where}.{key}: must be a string")
    if len(value) > _MAX_TEXT:
        raise _Invalid(f"{where}.{key}: longer than {_MAX_TEXT} characters")
    text = _plain(_visible(value, f"{where}.{key}"))
    if required and not text:
        raise _Invalid(f"{where}.{key}: must not be empty")
    return text


def _day(value: Any, where: str) -> date:
    # A YAML timestamp loads as datetime, a subclass of date; only a bare date is admitted.
    if type(value) is date:
        return value
    if isinstance(value, str) and (parsed := parse_retro_date(value)) is not None:
        return parsed
    raise _Invalid(f"{where}: must be a YYYY-MM-DD date")


def _string_list(raw: dict[str, Any], key: str, where: str) -> list[str]:
    value = raw.get(key)
    if not isinstance(value, list):
        raise _Invalid(f"{where}.{key}: must be a list")
    if len(value) > _MAX_LIST_ITEMS:
        raise _Invalid(f"{where}.{key}: more than {_MAX_LIST_ITEMS} items")
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip() or len(item) > _MAX_TEXT:
            raise _Invalid(f"{where}.{key}[{index}]: must be a non-empty string of at most {_MAX_TEXT} characters")
    return [_visible(item, f"{where}.{key}[{index}]") for index, item in enumerate(value)]


def _review_terms(raw: dict[str, Any], where: str, status: str, updated: date) -> dict[str, Any]:
    """The v2 ``review_by`` and ``successor_ids`` of one row, checked against rules V1 and V2."""
    review_by: date | None = None
    if status in OPEN_STATUSES:
        if raw["review_by"] is None:
            raise _Invalid(f"{where}.review_by: required while the status is open")
        review_by = _day(raw["review_by"], f"{where}.review_by")
        # A difference of dates cannot overflow, unlike updated + 28 days near date.max.
        if not 0 < (review_by - updated).days <= REVIEW_WINDOW_DAYS:
            raise _Invalid(f"{where}.review_by: must be after updated and at most {REVIEW_WINDOW_DAYS} days later")
    elif raw["review_by"] is not None:
        raise _Invalid(f"{where}.review_by: must be null once the status is closed")
    successors = _string_list(raw, "successor_ids", where)
    for index, item in enumerate(successors):
        if _ID_RE.fullmatch(item) is None:
            raise _Invalid(f"{where}.successor_ids[{index}]: must be a decision id R<YYYYMMDD>-<n>")
    if status == "carried_over" and not successors:
        raise _Invalid(f"{where}.successor_ids: must name the successor of a carried_over decision")
    if status in {"done", "rejected"} and successors:
        raise _Invalid(f"{where}.successor_ids: must be empty when the status is done or rejected")
    return {"review_by": None if review_by is None else review_by.isoformat(), "successor_ids": successors}


def _decision(raw: Any, index: int, retro: date, seen: set[str], schema: str) -> dict[str, Any]:
    where = f"decisions[{index}]"
    if not isinstance(raw, dict):
        raise _Invalid(f"{where}: must be a mapping")
    keys = _KEYS[schema]
    if missing := sorted(keys - raw.keys()):
        raise _Invalid(f"{where}: missing {', '.join(missing)}")
    if any(key not in keys for key in raw):
        raise _Invalid(f"{where}: has a field outside {schema}")
    decision_id = raw["id"]
    match = _ID_RE.fullmatch(decision_id) if isinstance(decision_id, str) else None
    if match is None or match.group(1) != retro.strftime("%Y%m%d"):
        raise _Invalid(f"{where}.id: must be R<retro date YYYYMMDD>-<n>")
    if decision_id in seen:
        raise _Invalid(f"{where}.id: duplicate id")
    seen.add(decision_id)
    repo = raw["repo"]
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo):
        raise _Invalid(f"{where}.repo: must be owner/name")
    status = raw["status"]
    if status not in STATUSES:
        raise _Invalid(f"{where}.status: must be one of {', '.join(STATUSES)}")
    issues = []
    for item_index, item in enumerate(_string_list(raw, "issues", where)):
        issue = _ISSUE_RE.fullmatch(item)
        if issue is None:
            raise _Invalid(f"{where}.issues[{item_index}]: must be owner/name#number")
        issues.append({"ref": item, "url": f"https://github.com/{issue.group(1)}/issues/{issue.group(2)}"})
    evidence: list[dict[str, str | None]] = []
    # Items arrive as one visible line each (``_string_list``).
    for item in _string_list(raw, "evidence", where):
        prefix = item[:-40]
        if _COMMIT_URL_RE.fullmatch(item) and not scan_text(item) and redact_text(prefix) == prefix:
            evidence.append({"text": item, "url": item})
            continue
        line = _plain(item)
        url = item if _HTTPS_URL_RE.fullmatch(item) and line == item else None
        evidence.append({"text": line, "url": url})
    v2 = schema == SCHEMA_V2
    row = {
        "id": decision_id,
        "change": _text(raw, "change", where),
        "repo": repo,
        "milestone": _text(raw, "milestone", where, nullable=True),
        "issues": issues,
        "owner": _text(raw, "owner", where),
        "status": status,
        # V4: a v2 row says why it has this status and this date.
        "status_reason": _text(raw, "status_reason", where, required=v2),
        "evidence": evidence,
        "updated": _day(raw["updated"], f"{where}.updated").isoformat(),
    }
    if v2:
        # V5: every status other than not_started rests on evidence.
        if status != "not_started" and not evidence:
            raise _Invalid(f"{where}.evidence: must not be empty unless the status is not_started")
        row.update(_review_terms(raw, where, status, date.fromisoformat(row["updated"])))
    return row


def _read_decisions_bytes(folder: Path) -> bytes:
    """The bytes of a regular, bounded ``decisions.yaml``; ``_Invalid`` otherwise, typed by the caller."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(folder / DECISIONS_FILE, flags)
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise _Invalid("decisions.yaml: not a regular file")
        data = handle.read(_MAX_DECISIONS_BYTES + 1)
    if len(data) > _MAX_DECISIONS_BYTES:
        raise _Invalid(f"decisions.yaml: larger than {_MAX_DECISIONS_BYTES} bytes")
    return data


def load_ledger(folder: Path, retro: date) -> tuple[str, list[dict[str, Any]]]:
    """The schema and decisions of one retro folder; ``LedgerUnavailable`` with a typed reason otherwise.

    v2 rows also carry ``review_by`` (ISO date or ``None``) and ``successor_ids``.
    """
    try:
        data = _read_decisions_bytes(folder)
    except FileNotFoundError:
        raise LedgerUnavailable("decisions_missing", "decisions.yaml is not in this retro folder") from None
    except _Invalid as exc:
        raise LedgerUnavailable("decisions_unreadable", str(exc)) from None
    except OSError:
        raise LedgerUnavailable("decisions_unreadable", "decisions.yaml could not be read as a regular file") from None
    try:
        loader = _NoAliasLoader(data.decode("utf-8"))
        try:
            loaded = loader.get_single_data()
        finally:
            loader.dispose()
    except RecursionError:
        raise LedgerUnavailable("decisions_invalid", "decisions.yaml nests too deeply") from None
    # PyYAML's constructors raise plain ValueError, KeyError, OverflowError and others, not only
    # YAMLError (an unquoted 2026-11-31 is one). Any failure to build the document is an invalid ledger.
    except Exception:
        raise LedgerUnavailable("decisions_invalid", "decisions.yaml is not valid UTF-8 YAML without aliases") from None
    try:
        if not isinstance(loaded, dict):
            raise _Invalid("top level: must be a mapping")
        if set(loaded) != _TOP_KEYS:
            raise _Invalid(f"top level: must have exactly {', '.join(sorted(_TOP_KEYS))}")
        schema = loaded["schema"]
        if not isinstance(schema, str) or schema not in _KEYS:
            raise _Invalid(f"schema: must be {SCHEMA_V1} or {SCHEMA_V2}")
        if _day(loaded["retro_date"], "retro_date") != retro:
            raise _Invalid("retro_date: must equal the folder date")
        raw = loaded["decisions"]
        if not isinstance(raw, list):
            raise _Invalid("decisions: must be a list")
        if len(raw) > _MAX_DECISIONS:
            raise _Invalid(f"decisions: more than {_MAX_DECISIONS} items")
        seen: set[str] = set()
        rows = [_decision(item, index, retro, seen, schema) for index, item in enumerate(raw)]
    except _Invalid as exc:
        raise LedgerUnavailable("decisions_invalid", str(exc)) from None
    return schema, rows


def _unavailable(reason: str, detail: str) -> dict[str, Any]:
    return {"status": "unavailable", "reason": reason, "detail": detail, "total": None, "summary": None, "rows": None}


def read_decisions(folder: Path, retro: date) -> dict[str, Any]:
    """The decisions of one retro folder as the API serves them, or an unavailable reading with its reason.

    Rows carry the ten v1 keys for both schemas; the v2 keys are validated, not served.
    """
    try:
        _schema, loaded = load_ledger(folder, retro)
    except LedgerUnavailable as exc:
        return _unavailable(exc.reason, exc.detail)
    rows = [{key: value for key, value in row.items() if key not in _V2_ONLY_KEYS} for row in loaded]
    summary = dict.fromkeys(STATUSES, 0)
    for row in rows:
        summary[row["status"]] += 1
    return {"status": "ok", "reason": None, "detail": None, "total": len(rows), "summary": summary, "rows": rows}


def _id_date(decision_id: str) -> date | None:
    match = _ID_RE.fullmatch(decision_id)
    if match is None:
        return None
    try:
        return date(int(match.group(1)[:4]), int(match.group(1)[4:6]), int(match.group(1)[6:]))
    except ValueError:
        return None


def _intake_failure(ledgers: dict[date, tuple[str, list[dict[str, Any]]]]) -> str | None:
    """V8: why the newest retro takes too many changes, else ``None``.

    A change is a row of that ledger. Finished means ``done`` and updated after the previous ledger's
    date; a dropped or carried row is not finished. There is no upper date, so evidence added to a
    done row after the retro does not turn a landed ledger invalid.
    """
    if not ledgers or (newest := max(ledgers)) <= INTAKE_RULE_AFTER:
        return None
    previous = max((retro for retro in ledgers if retro < newest), default=date.min)
    finished = sum(
        row["status"] == "done" and date.fromisoformat(row["updated"]) > previous
        for _schema, rows in ledgers.values()
        for row in rows
    )
    taken = len(ledgers[newest][1])
    if taken <= min(MAX_NEW_CHANGES, finished):
        return None
    return (
        f"invalid too_many_changes {newest.isoformat()}/{DECISIONS_FILE} decisions: takes {taken} change(s), "
        f"but {finished} finished since the last retro; take no more than were finished, and at most {MAX_NEW_CHANGES}"
    )


def validate(
    base: Path,
    *,
    require_schema: str | None = None,
    as_of: date | None = None,
    max_retro_age_days: int = DEFAULT_MAX_RETRO_AGE_DAYS,
) -> tuple[int, list[str]]:
    """Check every ledger under ``base``; return the exit code and the report lines.

    Exit 0: valid (and, with ``as_of``, nothing due and no missed retro). Exit 1: valid, but rows
    are due or the newest retro is more than ``max_retro_age_days`` old. Exit 2: a ledger or the
    folder is unreadable or invalid. Without ``as_of`` the result does not depend on the clock.
    """
    failures: list[str] = []
    notes: list[str] = []
    try:
        if not stat.S_ISDIR(base.lstat().st_mode):
            return 2, ["invalid retros_dir_not_directory: the retros path is not a real directory", "result: invalid"]
        folders, rejected = dated_folders(base)
    except OSError:
        return 2, ["invalid retros_dir_unreadable: the retros folder could not be listed", "result: invalid"]
    failures.extend(f"invalid retro_folder_not_directory {name}: not a real directory" for name in rejected)
    ledgers: dict[date, tuple[str, list[dict[str, Any]]]] = {}
    broken: set[date] = set()
    for retro, folder in sorted(folders):
        where = f"{retro.isoformat()}/{DECISIONS_FILE}"
        try:
            ledgers[retro] = load_ledger(folder, retro)
        except LedgerUnavailable as exc:
            if exc.reason == "decisions_missing":
                notes.append(f"ledger_absent {retro.isoformat()}: no {DECISIONS_FILE}")
                continue
            broken.add(retro)
            failures.append(f"invalid {exc.reason} {where}: {exc.detail}")
            continue
        if require_schema == "v2" and ledgers[retro][0] != SCHEMA_V2:
            failures.append(f"invalid schema_mismatch {where}: schema must be {SCHEMA_V2}")
    present = set(ledgers) | broken
    if not present:
        failures.append("invalid no_ledgers: no dated retro folder holds a decisions.yaml")
    # V7 cuts at the newest retro folder, with or without its ledger: a retro that lands its
    # documents but not its ledger still has to reconcile the rows due by it.
    cutoff = max(retro for retro, _folder in folders) if folders else None
    # The missed-retro check counts only ledgers: a retro folder without one is a missed ledger.
    newest = max(present) if present else None
    # An unreadable ledger may hold finished rows, so V8 waits until every ledger parses.
    if not broken and (intake := _intake_failure(ledgers)) is not None:
        failures.append(intake)
    known = {row["id"] for _schema, rows in ledgers.values() for row in rows}
    open_rows: list[tuple[date | None, str, str]] = []
    due = 0
    for retro, (schema, rows) in sorted(ledgers.items()):
        where = f"{retro.isoformat()}/{DECISIONS_FILE}"
        for index, row in enumerate(rows):
            for item, successor in enumerate(row.get("successor_ids", ())):
                field = f"{where} decisions[{index}].successor_ids[{item}]"
                target = _id_date(successor)
                # V3: a strictly later retro also rules out self-reference and cycles.
                if target is None or target <= retro:
                    failures.append(f"invalid successor_not_later {field}: must be a decision of a later retro")
                elif successor in known:
                    continue
                elif target in broken:
                    failures.append(f"invalid successor_unresolvable {field}: its ledger is unreadable or invalid")
                else:
                    failures.append(f"invalid successor_unknown {field}: no ledger holds this decision")
            if row["status"] not in OPEN_STATUSES:
                continue
            review_by = None if row.get("review_by") is None else date.fromisoformat(row["review_by"])
            # V7: the newest retro reconciled every row due by it (clock-free).
            if schema == SCHEMA_V2 and cutoff is not None and review_by is not None and review_by <= cutoff:
                failures.append(
                    f"invalid unreconciled {where} decisions[{index}].review_by: "
                    "must be after the newest retro folder date; disposition the row or re-date it with evidence"
                )
            # A v1 open row has no review date, so it is always due (fail closed).
            is_due = as_of is not None and (review_by is None or review_by <= as_of)
            due += is_due
            line = (
                f"open {row['id']} {row['status']} review_by {review_by.isoformat() if review_by else 'none'}"
                f"{' DUE' if is_due else ''} owner {row['owner']}: {row['change']}"
            )
            open_rows.append((review_by, row["id"], line))
    lines = failures + notes + [line for _when, _id, line in sorted(open_rows, key=lambda r: (r[0] or date.min, r[1]))]
    missed = as_of is not None and (newest is None or (as_of - newest).days > max_retro_age_days)
    if missed:
        newest_text = newest.isoformat() if newest else "none"
        lines.append(f"retro_missed: newest retro {newest_text} is more than {max_retro_age_days} days before {as_of}")
    if failures:
        lines.append(f"result: invalid, {len(failures)} failure(s); the due list is unresolved")
        return 2, lines
    summary = f"result: valid, {len(ledgers)} ledger(s), {len(open_rows)} open"
    if as_of is None:
        return 0, [*lines, summary]
    lines.append(f"{summary}, {due} due as of {as_of.isoformat()}{', retro_missed' if missed else ''}")
    return (1 if due or missed else 0), lines


def _as_of(value: str) -> date:
    parsed = parse_retro_date(value)
    if parsed is None:
        raise argparse.ArgumentTypeError("must be a YYYY-MM-DD date")
    return parsed


def _positive(value: str) -> int:
    if not value.isdecimal() or int(value) < 1:
        raise argparse.ArgumentTypeError("must be a whole number of days, at least 1")
    return int(value)


_EPILOG = """\
Examples:
  <project python> -I -m lu_machinery.retro_ledger validate docs/cto/retros --require-schema v2
  <project python> -I -m lu_machinery.retro_ledger validate docs/cto/retros --as-of 2026-12-13
  <project python> -I -m lu_machinery.retro_ledger validate docs/cto/retros --as-of 2026-12-14 --max-retro-age-days 7

Outputs: stdout only, one line per finding: "invalid <reason> <date>/decisions.yaml <field>: ...",
  "ledger_absent <date>", "open <id> <status> review_by <date> [DUE] owner <owner>: <change>"
  (sorted by review_by), "retro_missed: ...", then one "result:" line. Free text is redacted.
  Nothing is written.

Exit codes:
  0  valid; with --as-of, nothing due and no missed retro
  1  valid, but with --as-of rows are due or the newest retro is too old (retro_missed)
  2  a ledger or the retros folder is unreadable or invalid (the due list is then unresolved)

Related: lu_machinery/api/cto_retros_router.py (GET /api/cto/retros, same parser);
  agents_extensions/shared/skills/cto/references/cycle.md step 8; machinery#2309."""


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lu_machinery.retro_ledger",
        description=(
            "Validate the CTO retro decision ledgers (docs/cto/retros/<date>/decisions.yaml) and list open decisions.\n"
            "Use it in the infra CI step, in eggbot's Sunday pack and at the CTO's Monday cycle; "
            "it never writes a ledger."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_EPILOG,
    )
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser(
        "validate",
        help="check every ledger under a retros folder and list the open decisions",
        description="Check every ledger under RETROS_DIR (rules V1-V8) and list the open decisions.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_EPILOG,
    )
    check.add_argument("retros_dir", type=Path, help="the retros folder, e.g. docs/cto/retros in an infra checkout")
    check.add_argument(
        "--require-schema",
        choices=("v2",),
        default=None,
        help="refuse any ledger not on this schema (v2: retro-decisions.v2); default: v1 and v2 both accepted",
    )
    check.add_argument(
        "--as-of",
        type=_as_of,
        default=None,
        metavar="YYYY-MM-DD",
        help="mark rows with review_by on or before this date as due and check for a missed retro; "
        "default: none (clock-free, as CI runs it)",
    )
    check.add_argument(
        "--max-retro-age-days",
        type=_positive,
        default=DEFAULT_MAX_RETRO_AGE_DAYS,
        metavar="N",
        help=f"with --as-of, report retro_missed when the newest retro is more than N days old "
        f"(default: {DEFAULT_MAX_RETRO_AGE_DAYS})",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    code, lines = validate(
        args.retros_dir,
        require_schema=args.require_schema,
        as_of=args.as_of,
        max_retro_age_days=args.max_retro_age_days,
    )
    sys.stdout.write("".join(f"{line}\n" for line in lines))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
