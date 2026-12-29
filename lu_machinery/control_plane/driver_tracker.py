"""Short-transaction Postgres driver tracker for Python 3.14 and newer."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import sys
import unicodedata
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import unquote, urlsplit

from lu_machinery.common import json_depth

if TYPE_CHECKING:
    import psycopg
    from psycopg.rows import DictRow

KINDS = (
    "operator_order",
    "commitment",
    "goal",
    "inflight",
    "blocker",
    "next_action",
    "decision",
    "standing_order",
    "handoff_note",
    "owner_wait",
)
STATUSES = ("open", "in_progress", "blocked", "done", "dropped")
LINKS = ("issue", "pr", "task", "branch", "deploy", "fleet_message", "doc")
# Owner-wait links are written only by `owner-wait add`, which validates their grammar.
OWNER_WAIT_LINK = "blocks"
OWNER_WAIT_SUMMARY_MAX = 200
OWNER_WAIT_BLOCKS_MAX = 20
OWNER_WAIT_LINKS_MAX = 10
OWNER_WAIT_LINK_LABEL_MAX = 80
OWNER_WAIT_LINK_URL_MAX = 2048
OWNER_WAIT_LINK_REQUIRED_ERROR = "OWNER_WAIT_LINK_REQUIRED"
OWNER_WAIT_LINKS_SCHEMA_REQUIRED_ERROR = "OWNER_WAIT_LINKS_SCHEMA_REQUIRED"
OWNER_WAIT_DONE_WHEN = "The owner has answered or acted on the ask"
OWNER_ANSWER_EVENT = "owner_answer"
OWNER_ANSWER_MAX = 500
ORDER_ISSUE_REQUIRED_ERROR = "ORDER_ISSUE_REQUIRED"
ORDER_PROOF_REQUIRED_ERROR = "ORDER_PROOF_REQUIRED"
STANDING_PROOF_STALE_ERROR = "STANDING_PROOF_STALE"
STANDING_CHECK_EVENT = "standing_check"
STANDING_RULE_EVENT = "standing_rule"
OWNER_MESSAGE_VERDICT_EVENT = "owner_message_verdict"
OWNER_MESSAGE_VERDICTS_ALIAS = "owner-message-verdicts"
OWNER_ORDERS_SCHEMA_VERSION = "owner_orders.v1"
OWNER_ORDERS_APPLY_SCHEMA_VERSION = "owner_orders_apply.v1"
OWNER_MESSAGES_SCHEMA_VERSION = "owner_messages.v1"
OWNER_MESSAGE_VERDICTS_SCHEMA_VERSION = "owner_message_verdicts.v1"
OWNER_MESSAGE_VERDICT_RETRACT_SCHEMA_VERSION = "owner_message_verdict_retract.v1"
OWNER_ORDERS_ITEM_VERDICTS = frozenset({"HOLDS", "REPLACED", "DOUBLE", "PAST", "OPEN", "UNKNOWN"})
OWNER_ORDERS_MESSAGE_VERDICTS = frozenset({"NO_ORDER", "ENTERED"})
OWNER_ORDERS_APPLY_VERDICTS = OWNER_ORDERS_ITEM_VERDICTS | OWNER_ORDERS_MESSAGE_VERDICTS
OWNER_ORDERS_CLOSE_VERDICTS = frozenset({"REPLACED", "DOUBLE", "PAST", "NO_ORDER"})
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
# PR #3536 (a6d445bd5b) merged at 2026-12-25T12:20:12Z, introducing the stricter order proof rule.
ORDER_PROOF_RULE_MERGED_UTC = datetime(2026, 12, 25, 12, 20, 12, tzinfo=UTC)
_SHORT_ITEM_ID_RE = re.compile(r"^C-0*([1-9][0-9]*)$")
OWNER_ORDERS_MAX_LINES = 10  # not-a-parameter: fixed ten-line digest contract (#3024)
OWNER_ORDERS_OVERDUE_DAYS = 3.0  # not-a-parameter: three-day grace window from #3024 contract
OWNER_ORDERS_DEFAULT_STANDING_PERIOD_HOURS = 24.0  # not-a-parameter: one-day repeating check period
OWNER_ORDERS_NOT_ENTERED_GRACE_HOURS = 12.0  # not-a-parameter: half-day digest cycle cadence
OWNER_ORDERS_CHECK_MAX = 300  # not-a-parameter: CLI string validation bound
OWNER_ORDERS_SUMMARY_MAX = 120  # not-a-parameter: one-line summary display width
OWNER_MESSAGES_DIR_ENV = "LU_OWNER_MESSAGES_DIR"
_ORDER_PLACEHOLDER_EXCERPTS = frozenset({"", "-", "n/a", "na", "none", "tbd"})
_MERGE_ONLY_CLAIM_RE = re.compile(
    r"(?i)^(?:pr\s*#?\d+\s+)?merged(?:\s+(?:on\s+main|pr\b(?:\s*#?\d+)?|sha\b|at\b|as\b)\s*[0-9a-f]{0,40}|\s+[0-9a-f]{7,40})?\.?$"
)
_OWNER_MSG_ID_RE = re.compile(r"(?<![\w-])MSG-[0-9]{8}-[0-9]{4}(?:-[0-9]+)?(?![\w-])")
_OWNER_MSG_LINE_RE = re.compile(r"^([0-9]{2}:[0-9]{2})Z\s+(.*)$")
_OWNER_MSG_FILE_RE = re.compile(r"^([0-9]{4}-[0-9]{2}-[0-9]{2})\.md$")
_OWNER_MSG_DIRECTIVE_RE = re.compile(
    r"(?i)(?:\b(?:should|must|always|never|from\s+now\s+on|make\s+sure|add\s+it\s+to|fixed\s+workflow|workflow\s+step|"
    r"every\s+(?:page|lesson|bio|biography|deploy|cycle|morning|evening|day|week|pr)|"
    r"do\s+not|don't|stop\s+|start\s+|switch\s+to|use\s+only|keep\s+|leave\s+|hide\s+|show\s+|"
    r"fix\s+|build\s+|create\s+|implement\s+|check\s+|run\s+|require\s+|block\s+|enforce\s+|approve[d]?|standing)\b)"
)
_REPO_KEY_ISSUE_RE = re.compile(r"\b([a-z0-9][a-z0-9.-]{0,99})#([1-9][0-9]{0,9})\b")
_REPO_SLUG_ISSUE_RE = re.compile(r"\b([A-Za-z0-9][A-Za-z0-9_.-]{0,38}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99})#([1-9][0-9]{0,9})\b")
_GITHUB_ISSUE_URL_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9][A-Za-z0-9_.-]{0,38}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99})/issues/([1-9][0-9]{0,9})\b",
    re.IGNORECASE,
)
_GITHUB_REPO_URL_RE = re.compile(r"\bgithub\.com(?::[0-9]+)?/([\w.-]+/[\w.-]+)", re.IGNORECASE)
_STANDING_STEP_RE = re.compile(
    r"(?i)(?:"
    r"\bfixed\s+workflow\s+step\b"
    r"|\bafter\s+each\s+(?:content\s+)?deploy\b"
    r"|\bbefore\s+go-live\s+on\s+every\b"
    r"|\b(?:on\s+every|for\s+every)\s+(?:page|changed\s+live\s+page|landed\s+\w+|published\s+\w+|biography|lesson|deploy|pr|pull\s+request|cycle)\b"
    r"|\b(?:periodic(?:ally)?|every\s+(?:cycle|morning|evening|day|week|deploy|deployment))\b[^\n.;]{0,60}\b(?:check|read|review|report|verify|audit|sweep|run)\b"
    r"|\b(?:check|read|review|report|verify|audit|sweep|run)\b[^\n.;]{0,60}\b(?:every\s+(?:cycle|morning|evening|day|week|deploy|deployment)|on\s+every\s+(?:page|deploy|pr|lesson|biography)|after\s+each\s+(?:content\s+)?deploy)\b"
    r")"
)
_PASSIVE_DECISION_DW_RE = re.compile(
    r"(?i)^(?:recorded(?:\s+for\s+handoff)?|absorbed\s+into\b.*|standing(?:\s+(?:order|rule|decision))?"
    r"|never(?:;?\s*standing|\s+reopened.*)?|replaced\s+by\b.*|superseded\s+by\b.*"
    r"|maintained\s+until\b.*|owner\s+changes\s+focus|n/a|-|none)\.?$"
)
_ROUTING_CARD_RE = re.compile(
    r"(?i)^(?:\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?Z?\s+)?ROUTING_CARD_V\d"
)
_SENT_ENVELOPE_RE = re.compile(r"^\[sent [^\]]{1,120}\]\s*", re.IGNORECASE)
_LEADING_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:-\d{2}:\d{2})?Z?)?\s*")
_LEADING_ROLE_RE = re.compile(
    r"^(?:OWNER|OPERATOR|USER|CTO)\b(?:\s+(?:order|ruling|decision|standing rule|chat))?"
    r"(?:\s+\d{4}-\d{2}-\d{2})?(?:\s+~?\d{2}:\d{2}(?:-\d{2}:\d{2})?Z?)?"
    r"(?:\s*\([^()]{0,80}\))?:?\s*",
    re.IGNORECASE,
)


def _strip_leading_attribution(value: str) -> str:
    """Strip leading [sent ...], date stamps, and OWNER/OPERATOR/CTO headers in linear time."""
    text_out = _SENT_ENVELOPE_RE.sub("", value.lstrip(), count=1)
    for _ in range(4):
        prev = text_out
        text_out = _LEADING_DATE_RE.sub("", text_out, count=1)
        text_out = _LEADING_ROLE_RE.sub("", text_out, count=1)
        if text_out == prev:
            break
    return text_out
_QUOTED_SPAN_RE = re.compile(
    r'"[^"]*"|\u201c[^\u201d]*\u201d|\u00ab[^\u00bb]*\u00bb|\u201e[^\u201c\u201d]*[\u201c\u201d]|(?<![A-Za-z])\'[^\']{3,}\'(?![A-Za-z])'
)
_VERBATIM_OWNER_RE = re.compile(r"(?i)\bverbatim\b")
_INTERNAL_REF_SCRUB_RE = re.compile(
    r"\b(?:message_[0-9a-f]{8,}|authority-delivery_[0-9a-f]{8,}|batch_state/\S+)\b",
    re.IGNORECASE,
)
_OWNER_PAREN_SCRUB_RE = re.compile(r"\((?:[^()]{0,120}\b(?:owner|operator|user)\b[^()]{0,120})\)", re.IGNORECASE)
# Quotation marks would let an owner's words be pasted verbatim into the shared feed.
_QUOTE_MARKS = frozenset('"\u201c\u201d\u201e\u201f\u00ab\u00bb\u2039\u203a\u300c\u300d\u300e\u300f\uff02')
_LINK_DISALLOWED_UNICODE_CATS = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})
_HOST_FS_ROOT_PREFIXES = (
    "/home",
    "/users",
    "/volumes",
    "/private",
    "/opt",
    "/srv",
    "/tmp",
    "/var",
    "/etc",
    "/proc",
    "/root",
)
_PAGE_REF_URL_RE = re.compile(
    r"https?://\S+|(?:^|[\s(])/[a-z][a-z0-9._/#-]*"
    r"|\b[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.(?:com|org|net|io|dev|app|ua|uk|edu|gov|test)(?:/[^\s]*)?\b"
    r"|\b[A-Za-z0-9_.-]+\.(?:md|html?|pdf)\b",
    re.IGNORECASE,
)
_PAGE_REF_KEYWORD_RE = re.compile(
    r"\b(?:web\s*pages?|home\s*pages?|pages?|web\s*sites?|sites?|dashboards?|pull\s+requests?|pull\s+#?[1-9][0-9]*|prs?|gh-[1-9][0-9]*|issues?"
    r"|docs?|documents?|documentation|runbooks?|wiki|readmes?|urls?|links?)\b"
    r"|\b[a-z0-9][a-z0-9._-]*#[1-9][0-9]*\b"
    r"|(?:^|[\s(])#[1-9][0-9]*\b",
    re.IGNORECASE,
)
JOURNAL_TYPES = (
    "decision",
    "landed",
    "applied",
    "started",
    "stopped",
    "incident",
    "escalation",
    "correction",
    "note",
    "compact_recall",
)
COMPACT_RECALL_TYPE = "compact_recall"
_COMPACT_RECALL_SQL = (
    "(entry_type = 'compact_recall' "
    "OR COALESCE(source_key, '') LIKE 'claude-compact:%%' "
    "OR (entry_type = 'note' AND headline = 'Claude compact recall'))"
)
RENDER_LIMIT = 40_000
TERMINAL_TASK_STATUSES = {
    "done",
    "failed",
    "timeout",
    "rate_limited",
    "cancelled",
    "crashed",
    "no_deliverable",
}


def timestamp(value: str) -> datetime:
    """Require an actual timezone-aware instant, never guess an incomplete date."""
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError
        return result.astimezone(UTC)
    except ValueError as exc:
        raise ValueError("timestamp must be ISO 8601 with timezone, e.g. 2026-10-22T12:00Z") from exc


def _format_utc(value: datetime) -> str:
    rendered = value.astimezone(UTC).isoformat()
    if rendered.endswith("+00:00"):
        return rendered[:-6] + "Z"
    return rendered


def _leading_utc_timestamp(text: str) -> tuple[str, datetime] | None:
    """Return the leading ISO-8601 UTC instant, or none.

    The instant is the longest prefix of the first token that
    ``datetime.fromisoformat`` accepts, so a fractional second stays attached
    to its designator and a numeric offset is never shortened. That parse is
    a UTC timestamp only when its offset is zero (``Z``, ``±00:00``,
    ``±0000``, or ``±00``). A naive value or any other offset is not one.
    """
    if not text or text[0].isspace():
        return None
    token = text.split(None, 1)[0]
    found: tuple[str, datetime] | None = None
    for end in range(len(token), 0, -1):
        raw = token[:end]
        if "T" not in raw and "t" not in raw:
            continue
        candidate = raw[:-1] + "+00:00" if raw[-1] in "Zz" else raw
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        found = (raw, parsed)
        break
    if found is None:
        return None
    raw, parsed = found
    offset = parsed.utcoffset()
    if offset is None or offset.total_seconds() != 0:
        return None
    return raw, parsed.astimezone(UTC)


def refuse_leading_timestamp(text: str, now: datetime) -> None:
    """Refuse a leading UTC timestamp more than 120 seconds from the clock.

    Text with no leading timestamp is unchanged: the database already records
    every event's time.
    """
    found = _leading_utc_timestamp(text)
    if found is None:
        return
    raw, stated = found
    if abs((stated - now).total_seconds()) > 120:
        raise ValueError(f"leading timestamp {raw} differs from clock {_format_utc(now)} by more than 120 seconds")


def connect() -> psycopg.Connection[DictRow]:
    """Preserve DSN settings; append safety timeouts and UTC so they win conflicts.

    DSN options accept runtime assignments (-c name=value, -cname=value, or
    --name=value). As in libpq, backslashes escape whitespace/backslashes;
    quotes are literal, not shell quoting. PostgreSQL validates setting names
    and values. No password lookup, migration, retry, or persistent connection.
    """
    dsn = os.environ.get("LU_DRIVER_STATE_DSN")
    if not dsn or not dsn.strip():
        raise ValueError("DRIVER_STATE_DSN_UNSET: set LU_DRIVER_STATE_DSN")
    import psycopg
    from psycopg.conninfo import conninfo_to_dict
    from psycopg.rows import dict_row

    try:
        parameters = conninfo_to_dict(dsn)
        options = cast(str, parameters.get("options", ""))
        # Match PostgreSQL's pg_split_opts, not shell quote/comment semantics.
        lexer = shlex.shlex(options, posix=True)
        lexer.whitespace = " \t\n\r\v\f"
        lexer.whitespace_split = True
        lexer.quotes = ""
        lexer.commenters = ""
        tokens = iter(lexer)
        for token in tokens:
            if token == "-c":
                assignment = next(tokens)
            elif token.startswith("-c") or token.startswith("--"):
                assignment = token[2:]
            else:
                raise ValueError
            name, separator, _ = assignment.partition("=")
            if not separator or not name or name.startswith("-"):
                raise ValueError
    except psycopg.ProgrammingError, ValueError, StopIteration:
        # Both libpq and tokenization errors can include private input.
        raise ValueError("invalid driver-state connection options") from None
    # Explicit options already override service and environment defaults in libpq.
    service = parameters.get("service", os.environ.get("PGSERVICE"))
    if "options" not in parameters and (service or os.environ.get("PGOPTIONS")):
        raise ValueError("DRIVER_STATE_AMBIENT_OPTIONS_REFUSED: set options explicitly in LU_DRIVER_STATE_DSN")
    safety_options = (
        "-c statement_timeout=10000 -c lock_timeout=5000 "
        "-c transaction_timeout=10000 -c idle_in_transaction_session_timeout=10000 -c timezone=UTC"
    )
    return psycopg.connect(
        dsn,
        connect_timeout=3,
        row_factory=dict_row,
        options=(options + " " if options.strip() else "") + safety_options,
    )


def context(conn: psycopg.Connection[DictRow], actor: str, reason: str = "") -> None:
    conn.execute("SELECT set_config('driver_state.actor', %s, true)", (actor,))
    conn.execute("SELECT set_config('driver_state.reason', %s, true)", (reason,))


def resolve(conn: psycopg.Connection[DictRow], ident: str) -> str:
    rows = conn.execute("SELECT id FROM driver_state.item WHERE id = %s OR alias = %s", (ident, ident)).fetchall()
    if len(rows) > 1:
        raise ValueError(f"ambiguous item identifier: {ident}")
    if not rows:
        raise ValueError("item or alias does not exist")
    return cast(str, rows[0]["id"])


def add(conn: psycopg.Connection[DictRow], **values: Any) -> str:
    if "id" in values:
        raise ValueError("explicit item IDs are reserved")
    if not (values.get("owner") or "").strip():
        raise ValueError("--owner must not be blank")
    kind = values.get("kind")
    standing_rule = bool(values.get("standing_rule"))
    if kind == "standing_rule":
        kind = "standing_order"
        values = {**values, "kind": kind}
        standing_rule = True
    standing_check = values.get("standing_check")
    period_hours = values.get("period_hours")
    if period_hours is not None and not standing_check:
        raise ValueError("--period-hours requires --standing-check")
    if standing_check is not None:
        standing_check = validate_standing_check(standing_check)
        period_hours = validate_period_hours(
            OWNER_ORDERS_DEFAULT_STANDING_PERIOD_HOURS if period_hours is None else period_hours
        )
    raw_issues = values.get("issues") or []
    issues = [owner_order_issue_ref(ref) for ref in raw_issues]
    task_ids = values.get("task_ids") or []
    if kind == "inflight":
        if not task_ids:
            raise ValueError("--kind inflight requires --task-id")
    elif task_ids:
        raise ValueError("--task-id requires --kind inflight")
    for task_id in task_ids:
        validate_task_id(task_id)
    if _requires_order_issue_link(kind, values.get("statement") or "", values.get("done_when") or ""):
        source_issues = _extract_qualified_issues(values.get("source_ref") or "", _fleet_repo_maps())
        if not issues and not source_issues and not standing_rule and not standing_check:
            raise ValueError(
                f"{ORDER_ISSUE_REQUIRED_ERROR}: creating an {kind} requires --issue KEY#N "
                "(e.g. machinery#3024) unless --standing-rule/--standing-check or --kind standing_order is used"
            )
    handoff = kind == "handoff_note"
    if handoff and values["lane"] == "cto":
        from lu_machinery.config_layer import load_config_data

        limit = load_config_data("driver_lanes.json")["cto_note_max_chars"]
        if len(values["statement"]) > limit:
            raise ValueError(
                f"CTO handoff notes allow {limit} characters. Move background and parked work "
                "to an issue. Keep issue links, live task IDs with full run nonces and the next three actions."
            )
    if handoff:
        # Lock before inserting so concurrent adds also serialize on an empty lane.
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext('driver_state.handoff_note'), hashtext(%s))",
            (values["lane"],),
        )
    alias = values.get("alias")
    if alias is not None:
        if re.fullmatch(r"C-[0-9]{4,}", alias):
            raise ValueError(f"alias uses reserved item ID shape: {alias}")
        if conn.execute("SELECT id FROM driver_state.item WHERE id=%s OR alias=%s", (alias, alias)).fetchone():
            raise ValueError(f"alias already exists: {alias}")
    columns = [
        "alias",
        "lane",
        "kind",
        "parent_id",
        "statement",
        "source_ref",
        "owner",
        "target_utc",
        "done_when",
    ]
    params: list[Any] = [values.get(c) for c in columns]
    if values.get("links") is not None:
        from psycopg.types.json import Jsonb

        columns.append("links")
        params.append(Jsonb(values["links"]))
    row = conn.execute(
        "INSERT INTO driver_state.item ("
        + ",".join(columns)
        + ") VALUES ("
        + ",".join(["%s"] * len(columns))
        + ") RETURNING id",
        tuple(params),
    ).fetchone()
    if row is None:
        raise ValueError("item insert returned no ID")
    ident = cast(str, row["id"])
    if handoff:
        prior = conn.execute(
            "SELECT id FROM driver_state.item "
            "WHERE lane=%s AND kind='handoff_note' AND status NOT IN ('done','dropped') AND id<>%s "
            "ORDER BY id FOR UPDATE",
            (values["lane"], ident),
        ).fetchall()
        reason = f"Superseded by handoff note {ident}"
        for old in prior:
            record_evidence(conn, old["id"], reason, "add --kind handoff_note", ident)
            change_status(conn, old["id"], "done", reason, check_order_proof=False)
    for task_id in dict.fromkeys(task_ids):
        conn.execute(
            "INSERT INTO driver_state.link (item_id,kind,ref) VALUES (%s,'task',%s)",
            (ident, task_id),
        )
        record_event(conn, ident, "link", "", f"task:{task_id}")
    for issue_ref in dict.fromkeys(issues):
        conn.execute(
            "INSERT INTO driver_state.link (item_id,kind,ref) VALUES (%s,'issue',%s) ON CONFLICT DO NOTHING",
            (ident, issue_ref),
        )
        record_event(conn, ident, "link", "", f"issue:{issue_ref}")
    if standing_check is not None:
        resolved_period = (
            OWNER_ORDERS_DEFAULT_STANDING_PERIOD_HOURS if period_hours is None else period_hours
        )
        payload = json.dumps({"check": standing_check, "period_hours": resolved_period}, sort_keys=True)
        record_event(conn, ident, STANDING_CHECK_EVENT, "Standing step check registered", payload)
    elif standing_rule:
        record_event(conn, ident, STANDING_RULE_EVENT, "Marked as standing rule at creation", "true")
    return ident


def validate_task_id(task_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", task_id):
        raise ValueError("task ID must be a filename-safe identifier")


def settle_inflight(conn: psycopg.Connection[DictRow], lane: str | None, tasks_dir: Path) -> None:
    """Only explicit task links with readable terminal records prove settlement."""
    rows = conn.execute(
        "SELECT id FROM driver_state.item WHERE kind='inflight' "
        "AND status NOT IN ('done','dropped') AND (%s::text IS NULL OR lane=%s) "
        "ORDER BY id FOR UPDATE",
        (lane, lane),
    ).fetchall()
    for row in rows:
        refs = conn.execute(
            "SELECT ref FROM driver_state.link WHERE item_id=%s AND kind='task' ORDER BY ref",
            (row["id"],),
        ).fetchall()
        settled = {}
        for ref in refs:
            task_id = ref["ref"]
            try:
                validate_task_id(task_id)
                record = json_depth.loads((tasks_dir / f"{task_id}.json").read_text(encoding="utf-8"), max_depth=512)
            except OSError, ValueError, RecursionError:
                break
            if (
                not isinstance(record, dict)
                or not isinstance(record.get("status"), str)
                or record["status"] not in TERMINAL_TASK_STATUSES
            ):
                break
            settled[task_id] = record["status"]
        else:
            if settled:
                reason = "All linked tasks settled: " + ", ".join(
                    f"{task_id}={status}" for task_id, status in settled.items()
                )
                record_evidence(
                    conn,
                    row["id"],
                    "All linked tasks settled",
                    "check task records",
                    json.dumps(settled, sort_keys=True),
                )
                change_status(conn, row["id"], "done", reason, check_order_proof=False)


def record_event(
    conn: psycopg.Connection[DictRow],
    ident: str,
    what: str,
    reason: str,
    to_value: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO driver_state.event (item_id,actor,what,to_value,reason) "
        "VALUES (%s,current_setting('driver_state.actor'),%s,%s,%s)",
        (ident, what, to_value, reason),
    )


def record_evidence(
    conn: psycopg.Connection[DictRow],
    ident: str,
    claim: str,
    command: str,
    excerpt: str,
) -> None:
    excerpt = excerpt[:500]  # The stored excerpt must be enough to reproduce its digest.
    conn.execute(
        "INSERT INTO driver_state.evidence (item_id,claim,command,excerpt,excerpt_sha256) VALUES (%s,%s,%s,%s,%s)",
        (ident, claim, command, excerpt, hashlib.sha256(excerpt.encode()).hexdigest()),
    )
    record_event(conn, ident, "evidence", "", claim)


def change_status(
    conn: psycopg.Connection[DictRow],
    ident: str,
    status: str,
    reason: str,
    *,
    check_order_proof: bool = True,
) -> None:
    if status == "dropped" and not re.search(r"\boperator\b.*\S|\bOO-\d+\b", reason, re.IGNORECASE):
        raise ValueError("dropping requires an operator reference in --reason")
    if status == "done" and check_order_proof:
        _require_order_close_proof(conn, ident)
    conn.execute("SELECT set_config('driver_state.reason', %s, true)", (reason,))
    if status in {"done", "dropped"}:
        conn.execute("UPDATE driver_state.item SET status=%s WHERE id=%s", (status, ident))
        return
    updated = conn.execute(
        "UPDATE driver_state.item SET status=%s WHERE id=%s AND NOT "
        "(kind='owner_wait' AND status IN ('done','dropped')) "
        "AND COALESCE(alias, '') <> %s",
        (status, ident, OWNER_MESSAGE_VERDICTS_ALIAS),
    )
    if updated.rowcount == 0:
        raise ValueError("item no longer exists or cannot reopen a closed owner wait or internal verdict anchor")
    if status == "open":
        sr_row = conn.execute(
            "SELECT to_value, utc FROM driver_state.event "
            "WHERE item_id=%s AND what=%s ORDER BY utc DESC, ctid DESC LIMIT 1",
            (ident, STANDING_RULE_EVENT),
        ).fetchone()
        if sr_row is not None and str(sr_row.get("to_value") or "").strip().lower() == "true":
            record_event(conn, ident, STANDING_RULE_EVENT, reason, "false")


def list_items(conn: psycopg.Connection[DictRow], args: argparse.Namespace) -> list[dict]:
    clauses, params = [], []
    if not args.all and not args.status:
        clauses.append("status NOT IN ('done','dropped')")
    for name in ("lane", "kind", "status", "owner"):
        if value := getattr(args, name, None):
            clauses.append(f"{name} = %s")
            params.append(value)
    if args.overdue:
        clauses.append("target_utc < now() AND status NOT IN ('done','dropped')")
    where = " AND ".join(clauses) or "true"
    return conn.execute(
        f"SELECT * FROM driver_state.item WHERE {where} ORDER BY created_utc DESC, id DESC",
        params,
    ).fetchall()


def flags_for(
    item: dict,
    last_event: datetime | None,
    evidence_count: int,
    now: datetime,
) -> list[str]:
    flags = []
    active = item["status"] not in {"done", "dropped"}
    if (
        active
        and item["kind"] not in {"owner_wait", "goal"}
        and item["status"] != "blocked"
        and (now - item["created_utc"]).total_seconds() >= 7200
        and not (item["owner"] or "").strip()
    ):
        flags.append("UNOWNED")
    if (
        item["status"] in {"open", "in_progress"}
        and item["kind"] in {"inflight", "next_action", "blocker", "goal"}
        and (now - (last_event or item["created_utc"])).total_seconds() >= 43200
    ):
        flags.append("STALE")
    if active and item["target_utc"] and item["target_utc"] < now:
        flags.append("OVERDUE")
    if item["status"] == "done" and not evidence_count:
        flags.append("DONE_WITHOUT_EVIDENCE")
    return flags


def check(conn: psycopg.Connection[DictRow], lane: str | None) -> list[dict]:
    rows = conn.execute(
        "SELECT i.*, (SELECT max(utc) FROM driver_state.event WHERE item_id=i.id) AS last_event,"
        " (SELECT count(*) FROM driver_state.evidence WHERE item_id=i.id) AS evidence_count,"
        " now() AS checked_utc FROM driver_state.item i WHERE (%s::text IS NULL OR lane=%s)",
        (lane, lane),
    ).fetchall()
    return [
        {"id": row["id"], "lane": row["lane"], "owner": row["owner"], "flag": flag}
        for row in rows
        for flag in flags_for(
            row,
            row["last_event"],
            row["evidence_count"],
            row["checked_utc"],
        )
    ]


def text(value: Any) -> str:
    """Keep user text on one output line, including Unicode line separators."""
    return " ".join(str(value or "-").splitlines())


def check_text(flags: list[dict], *, summary: bool) -> str:
    lines = []
    if summary and flags:
        counts = Counter(flag["flag"] for flag in flags)
        lines.append("Tracker flags: " + ", ".join(f"{flag}={count}" for flag, count in sorted(counts.items())))
        lines.append("Use check --all or check --json for every row.")
        flags = [flag for flag in flags if flag["flag"] in {"UNOWNED", "OVERDUE"}]
    lines.extend(f"{text(f['id'])} {text(f['lane'])} {text(f['owner'])} {f['flag']}" for f in flags)
    return "\n".join(lines)


def startup_items(active: list[dict]) -> list[bytes]:
    """Keep live references without copying every item's statement into the prompt."""
    lines = []
    for kind in ("owner_wait", "inflight", "blocker", "goal", "operator_order", "standing_order"):
        group = [item for item in active if item["kind"] == kind]
        if not group:
            continue
        lines.append(f"\n## {kind} ({len(group)} active)\n".encode())
        if kind == "owner_wait":
            lines.extend(f"- {text(item['id'])}: {text(item['statement'])}\n".encode() for item in group)
        else:
            ids = (text(item["id"]) for item in group)
            lines.extend((" ".join(batch) + "\n").encode() for batch in batched(ids, 24, strict=False))
    return lines


def render(
    items: list[dict],
    lane: str,
    *,
    all_items: bool = False,
    verbose: bool = False,
    owner_answers: list[dict] | None = None,
) -> str:
    if all_items:
        return render_all(items, lane)
    active = [i for i in items if i["status"] not in {"done", "dropped"}]
    active.sort(
        key=lambda i: (i.get("created_utc", datetime.min.replace(tzinfo=UTC)), i["id"]),
        reverse=True,
    )
    compact = lane == "cto" and not verbose
    header_text = (
        f"# Driver state: {text(lane)[:200]}\n\nGenerated from Postgres. Do not edit.\n"
        "Startup view. Use render --all for the full view. Decisions and actions waiting "
        "on the owner are owner_wait items; owner-wait list --json lists them for every lane.\n"
    )
    if compact:
        header_text += "Use show <ID> for details, list --kind for a full group, or render --verbose for previews.\n"
    header = header_text.encode()
    newest = next((i for i in active if i["kind"] == "handoff_note"), None)
    handoff = b""
    if newest:
        heading = f"\n## handoff_note\n\n- {text(newest['id'])}"
        statement = text(newest["statement"])
        handoff = (
            f"{heading} {text(newest['alias'])} "
            f"[{newest['status']}] owner={text(newest['owner'])}; "
            f"target={text(newest['target_utc'])}\n"
            f"  {statement}\n  Done when: {text(newest['done_when'])}\n"
        ).encode()
    answers = []
    for row in owner_answers or []:
        entry = (
            f"- {text(row['id'])} ({text(row['lane'])}) {text(row['statement'])}\n"
            f"  {_format_utc(row['utc'])} {text(row['answer'])}\n"
        )
        answers.append(entry.encode())
    if answers:
        answers[0] = b"\n## Owner answers (last 24 hours)\n\n" + answers[0]
    lines = list(answers)
    if compact:
        lines.extend(startup_items(active))
    else:
        for item in active:
            if item is newest:
                continue
            kind = item["kind"]
            if kind == "handoff_note":
                lines.append(f"- {text(item['id'])} (older open handoff note)\n".encode())
            elif kind in {"owner_wait", "operator_order", "standing_order", "inflight"} or (
                item.get("alias") or ""
            ).startswith("ML-"):
                prefix = f"- {text(item['id'])} {text(item['alias'])} [{item['status']}] {kind}: "
                excerpt = text(item["statement"]).encode()[:200].decode("utf-8", errors="ignore")
                lines.append(f"{prefix}{excerpt}\n".encode())
        if answers and len(lines) > len(answers):
            lines[len(answers)] = b"\n## Open items\n\n" + lines[len(answers)]

    def footer(count: int) -> bytes:
        if count and compact:
            return b"Output trimmed. Use render --verbose for previews, list --kind for complete groups, and show <ID>.\n"
        if count and answers:
            return f"{count} more entries omitted; use render --all for open items and show <ID> for history\n".encode()
        return f"{count} more open items omitted; use render --all\n".encode() if count else b""

    remaining = RENDER_LIMIT - 1 - len(header)  # main() prints a final newline.
    if len(handoff) + sum(map(len, lines)) <= remaining:
        return (header + handoff + b"".join(lines)).decode()

    omitted = len(lines)
    # Keep space for recent answers even when the saved handoff note needs a preview.
    handoff_budget = remaining - len(footer(omitted)) - min(sum(map(len, answers)), remaining // 2)
    if newest and len(handoff) > handoff_budget:
        pointer = f"\nRun lu-driver-state show {text(newest['id'])} for the full note.\n".encode()
        preview = f"{heading}\n  {statement}".encode()
        preview = preview[: handoff_budget - len(pointer)].decode("utf-8", errors="ignore").encode()
        handoff = preview + pointer

    parts = [header, handoff]
    remaining -= len(handoff)
    for line in lines:
        if len(line) + len(footer(omitted - 1)) > remaining:
            break
        parts.append(line)
        remaining -= len(line)
        omitted -= 1
    parts.append(footer(omitted))
    return b"".join(parts).decode()


def render_all(items: list[dict], lane: str) -> str:
    output = f"# Driver state: {text(lane)[:200]}\n\nGenerated from Postgres. Do not edit.\n"
    order = (
        "handoff_note",
        "owner_wait",
        "inflight",
        "blocker",
        "goal",
        "next_action",
        "operator_order",
        "standing_order",
        "decision",
        "commitment",
    )
    groups = {
        kind: sorted(
            (i for i in items if i["kind"] == kind),
            key=lambda i: (i.get("created_utc", datetime.min.replace(tzinfo=UTC)), i["id"]),
            reverse=True,
        )
        for kind in order
    }

    def footer(counts: dict[str, int]) -> str:
        omitted = ", ".join(f"{kind}={count}" for kind, count in counts.items() if count)
        return (
            f"\nOmitted items by kind: {omitted}.\n"
            f"Use lu-driver-state list --lane {shlex.quote(text(lane)[:200])} --json "
            "and lu-driver-state show <ID> for full entries.\n"
        )

    omitted = {kind: len(group) for kind, group in groups.items()}
    budget = RENDER_LIMIT - len(footer(omitted).encode())
    # Leave half the pin for compact entries when the lane is too large.
    full_budget = budget // 2
    compact_only = False
    for kind, group in groups.items():
        if not group:
            continue
        section = f"\n## {kind}\n"
        for index, item in enumerate(group):
            full = (
                f"\n- {text(item['id'])} {text(item['alias'])} [{item['status']}] "
                f"owner={text(item['owner'])}; target={text(item['target_utc'])}\n"
                f"  {text(item['statement'])}\n  Done when: {text(item['done_when'])}\n"
            )
            compact = (
                f"- {text(item['id'])} {text(item['alias'])} [{item['status']}] "
                f"owner={text(item['owner'])}: {text(item['statement'])[:200]}\n"
            )
            older_handoff = kind == "handoff_note" and index > 0
            if not older_handoff and len((output + section + full).encode()) > full_budget:
                compact_only = True
            line = compact if older_handoff or compact_only else full
            if len((output + section + line).encode()) > budget:
                continue
            output += section + line
            section = ""
            omitted[kind] -= 1
    if any(omitted.values()):
        output += footer(omitted)
    return output


def _registry_keys() -> set[str]:
    """Repository keys from the packaged fleet registry, never a checkout path."""
    import yaml

    from lu_machinery.config_layer.loader import packaged_config_path, read_runtime_yaml

    try:
        registry = read_runtime_yaml(packaged_config_path("fleet_repos.yaml"))
    except OSError, UnicodeError, yaml.YAMLError:
        raise argparse.ArgumentTypeError("installed fleet repository registry is unreadable") from None
    repos = registry.get("repos") if isinstance(registry, dict) else None
    if not isinstance(repos, dict) or not repos:
        raise argparse.ArgumentTypeError("installed fleet repository registry is invalid")
    return {str(key) for key in repos}


def journal_project(project: str) -> str:
    if project == "fleet":
        return project
    if project not in _registry_keys():
        raise argparse.ArgumentTypeError("project must be an installed fleet repository key or fleet")
    return project


def owner_wait_summary(summary: str) -> str:
    """Refuse summaries that could carry the owner's words or deployment detail.

    The summary is the only free text the Monitor feed shows, so it is checked
    where it is written: one line, at most OWNER_WAIT_SUMMARY_MAX characters,
    no quotation marks, and no finding from the shared OPSEC scanner.
    """
    if not summary.strip() or len(summary) > OWNER_WAIT_SUMMARY_MAX:
        raise argparse.ArgumentTypeError(f"--summary must contain 1 to {OWNER_WAIT_SUMMARY_MAX} characters")
    if any(not ch.isprintable() for ch in summary):
        raise argparse.ArgumentTypeError("--summary must be one line of printable text")
    if _QUOTE_MARKS.intersection(summary):
        raise argparse.ArgumentTypeError("--summary must not quote anyone; describe the ask in your own words")

    from lu_machinery.api.opsec_scan import scan_text

    if findings := scan_text(summary, field_path="summary"):
        kinds = ", ".join(sorted({finding.kind for finding in findings}))
        raise argparse.ArgumentTypeError(f"--summary contains deployment detail ({kinds})")
    return summary


def owner_wait_lane(lane: str) -> str:
    """Lanes are seat names such as infra or curriculum-upgrade; the feed shows them verbatim."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", lane):
        raise argparse.ArgumentTypeError("--lane must be a lane name such as infra or curriculum-upgrade")
    return lane


def owner_wait_block(ref: str) -> str:
    """A blocked item: a driver-state item ID (C-0001) or a registry key and number (machinery#12)."""
    if re.fullmatch(r"C-[0-9]{4,}", ref):
        return ref
    match = re.fullmatch(r"([a-z0-9][a-z0-9.-]{0,99})#([1-9][0-9]{0,9})", ref)
    if match is None:
        raise argparse.ArgumentTypeError("--blocks must be an item ID such as C-0001 or KEY#N such as machinery#12")
    if match.group(1) not in _registry_keys():
        raise argparse.ArgumentTypeError("--blocks repository must be an installed fleet repository key")
    return ref


def owner_wait_subject(subject: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/#-]{0,159}", subject):
        raise argparse.ArgumentTypeError("--subject must be a stable key such as machinery#12/merge-grant")
    return subject.lower()


def _has_unsafe_link_chars(value: str) -> bool:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() or ch == "\\" for ch in value):
        return True
    return any(unicodedata.category(ch) in _LINK_DISALLOWED_UNICODE_CATS for ch in value)


def _is_safe_monitor_relative_path(url: str) -> bool:
    if not url.startswith("/") or url.startswith("//"):
        return False
    parsed = urlsplit(url)
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
        return False
    decoded_path = unquote(parsed.path)
    if "\\" in decoded_path or any(
        ord(ch) < 0x20 or ord(ch) == 0x7F or unicodedata.category(ch) in _LINK_DISALLOWED_UNICODE_CATS
        for ch in decoded_path
    ):
        return False
    if any(seg in {".", ".."} for seg in parsed.path.split("/")) or any(
        seg in {".", ".."} for seg in decoded_path.split("/")
    ):
        return False
    decoded_lower = decoded_path.lower()
    for prefix in _HOST_FS_ROOT_PREFIXES:
        if decoded_lower == prefix or decoded_lower.startswith(prefix + "/"):
            return False
    return True


def validate_owner_wait_link_url(url: str) -> str:
    """Accept only http(s) URLs without credentials or safe Monitor-relative / paths."""
    if not isinstance(url, str) or not url or url != url.strip() or len(url) > OWNER_WAIT_LINK_URL_MAX:
        raise ValueError("link URL must be a non-empty http(s) URL or Monitor-relative / path")
    try:
        url.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("link URL must be valid UTF-8") from exc
    if _has_unsafe_link_chars(url):
        raise ValueError("link URL must not contain whitespace, backslashes, or control characters")
    if url.startswith("/"):
        if not _is_safe_monitor_relative_path(url):
            raise ValueError("relative link must be a safe Monitor path starting with /")
    else:
        try:
            parsed = urlsplit(url)
            _ = parsed.port
        except ValueError as exc:
            raise ValueError("link URL is malformed") from exc
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.netloc
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("link URL must use http://, https://, or a Monitor-relative / path")
    from lu_machinery.api.opsec_scan import scan_text

    if findings := scan_text(url, field_path="link"):
        kinds = ", ".join(sorted({finding.kind for finding in findings}))
        raise ValueError(f"link URL contains deployment detail ({kinds})")
    return url


def _default_owner_wait_link_label(url: str) -> str:
    if url.startswith("/"):
        return url[:OWNER_WAIT_LINK_LABEL_MAX]
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    path = parsed.path.rstrip("/")
    label = f"{host}{port}{path}" if path else f"{host}{port}"
    if len(label) > OWNER_WAIT_LINK_LABEL_MAX:
        return label[: OWNER_WAIT_LINK_LABEL_MAX - 1] + "…"
    return label


def owner_wait_link(raw: str) -> dict[str, str]:
    """Parse and validate an owner-wait --link value (URL or LABEL=URL)."""
    if not isinstance(raw, str) or not raw.strip():
        raise argparse.ArgumentTypeError("must be a URL or LABEL=URL")
    candidate = raw.strip()
    if re.match(r"^https?://", candidate, re.IGNORECASE) or candidate.startswith("/"):
        try:
            url = validate_owner_wait_link_url(candidate)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None
        return {"label": _default_owner_wait_link_label(url), "url": url}
    label_part, sep, url_part = candidate.partition("=")
    if not sep:
        try:
            validate_owner_wait_link_url(candidate)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None
    label = label_part.strip()
    url_raw = url_part.strip()
    if not label or len(label) > OWNER_WAIT_LINK_LABEL_MAX:
        raise argparse.ArgumentTypeError(f"label must contain 1 to {OWNER_WAIT_LINK_LABEL_MAX} characters")
    if any(not ch.isprintable() or unicodedata.category(ch) in _LINK_DISALLOWED_UNICODE_CATS for ch in label):
        raise argparse.ArgumentTypeError("label must be one line of printable text")
    if _QUOTE_MARKS.intersection(label):
        raise argparse.ArgumentTypeError("label must not contain quotation marks")
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", label):
        raise argparse.ArgumentTypeError("label must not start with a URI scheme")
    from lu_machinery.api.opsec_scan import scan_text

    if findings := scan_text(label, field_path="link_label"):
        kinds = ", ".join(sorted({finding.kind for finding in findings}))
        raise argparse.ArgumentTypeError(f"label contains deployment detail ({kinds})")
    try:
        url = validate_owner_wait_link_url(url_raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None
    return {"label": label, "url": url}


def owner_wait_summary_references_page(summary: str) -> bool:
    """Return True when an ask summary names or references a page, PR, issue, doc, or URL."""
    return bool(_PAGE_REF_URL_RE.search(summary) or _PAGE_REF_KEYWORD_RE.search(summary))


def _dedupe_owner_wait_links(links: list[dict[str, str]]) -> list[dict[str, str]]:
    """Preserve order while deduplicating by URL (later label for the same URL updates it)."""
    by_url: dict[str, dict[str, str]] = {}
    for entry in links:
        by_url[entry["url"]] = {"label": entry["label"], "url": entry["url"]}
    result = list(by_url.values())
    if len(result) > OWNER_WAIT_LINKS_MAX:
        raise ValueError(f"at most {OWNER_WAIT_LINKS_MAX} --link values are allowed")
    return result


def _normalize_stored_links(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        return []
    out: list[dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        label = entry.get("label")
        url = entry.get("url")
        if isinstance(label, str) and label.strip() and isinstance(url, str) and url.strip():
            out.append({"label": label, "url": url})
    return out


def _item_has_links_column(conn: psycopg.Connection[DictRow]) -> bool:
    row = conn.execute(
        "SELECT 1 FROM information_schema.columns "
        "WHERE table_schema = 'driver_state' AND table_name = 'item' AND column_name = 'links'"
    ).fetchone()
    return row is not None


def _ensure_item_links_column(conn: psycopg.Connection[DictRow]) -> bool:
    """Ensure driver_state.item.links exists; migrate in place when the role has DDL privileges."""
    if _item_has_links_column(conn):
        return True
    import psycopg

    try:
        with conn.transaction():
            conn.execute(
                "ALTER TABLE driver_state.item "
                "ADD COLUMN IF NOT EXISTS links jsonb NOT NULL DEFAULT '[]'::jsonb"
            )
            return True
    except psycopg.errors.InsufficientPrivilege:
        return False


def owner_wait_add(conn: psycopg.Connection[DictRow], args: argparse.Namespace) -> str:
    """Create one open ask per subject and return the existing item on an alias retry."""
    if re.fullmatch(r"C-[0-9]{4,}", args.alias):
        raise ValueError(f"alias uses reserved item ID shape: {args.alias}")
    refuse_leading_timestamp(args.summary, datetime.now(UTC))
    blocks = list(dict.fromkeys(args.blocks))
    if len(blocks) > OWNER_WAIT_BLOCKS_MAX:
        raise ValueError(f"at most {OWNER_WAIT_BLOCKS_MAX} --blocks values are allowed")
    links = _dedupe_owner_wait_links(list(getattr(args, "link", None) or []))
    if not links and owner_wait_summary_references_page(args.summary):
        raise ValueError(
            f"{OWNER_WAIT_LINK_REQUIRED_ERROR}: summary references a page, PR, issue, doc, or URL; "
            "pass at least one --link URL (or LABEL=URL)"
        )
    # This low-volume write path checks both the global retry alias and the open subject.
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('driver_state.owner_wait'), 0)")
    existing = conn.execute(
        "SELECT id, kind, source_ref, status FROM driver_state.item WHERE id=%s OR alias=%s",
        (args.alias, args.alias),
    ).fetchone()
    if existing is not None:
        if existing["kind"] != "owner_wait":
            raise ValueError(f"alias already exists: {args.alias}")
        if existing["source_ref"] not in {None, args.subject}:
            raise ValueError("this owner-wait alias belongs to a different subject")
        existing_id = cast(str, existing["id"])
        if links:
            if existing["status"] in {"done", "dropped"}:
                if _item_has_links_column(conn):
                    stored_row = conn.execute(
                        "SELECT links FROM driver_state.item WHERE id=%s", (existing_id,)
                    ).fetchone()
                    stored_urls = {entry["url"] for entry in _normalize_stored_links((stored_row or {}).get("links"))}
                    if any(link["url"] not in stored_urls for link in links):
                        raise ValueError("cannot attach links to a closed owner wait")
                else:
                    raise ValueError("cannot attach links to a closed owner wait")
            else:
                owner_wait_update_links(conn, existing_id, links, replace=False)
        return existing_id
    duplicate = conn.execute(
        "SELECT id FROM driver_state.item WHERE kind='owner_wait' AND source_ref=%s "
        "AND status NOT IN ('done','dropped') ORDER BY created_utc, id LIMIT 1",
        (args.subject,),
    ).fetchone()
    if duplicate is not None:
        raise ValueError(f"owner wait {duplicate['id']} is already open for this subject")
    for ref in blocks:
        if ref.startswith("C-") and not conn.execute("SELECT 1 FROM driver_state.item WHERE id=%s", (ref,)).fetchone():
            raise ValueError(f"--blocks item does not exist: {ref}")
    has_links_col = _ensure_item_links_column(conn)
    if links and not has_links_col:
        raise ValueError(
            f"{OWNER_WAIT_LINKS_SCHEMA_REQUIRED_ERROR}: driver_state.item.links column is missing "
            "and this role cannot migrate it; apply the schema migration first"
        )
    add_kwargs: dict[str, Any] = {
        "alias": args.alias,
        "lane": args.lane,
        "kind": "owner_wait",
        "statement": args.summary,
        "source_ref": args.subject,
        "owner": args.actor,
        "done_when": OWNER_WAIT_DONE_WHEN,
    }
    if has_links_col:
        add_kwargs["links"] = links
    ident = add(conn, **add_kwargs)
    for ref in blocks:
        conn.execute(
            "INSERT INTO driver_state.link (item_id,kind,ref) VALUES (%s,%s,%s)",
            (ident, OWNER_WAIT_LINK, ref),
        )
        record_event(conn, ident, "link", "", f"{OWNER_WAIT_LINK}:{ref}")
    for link in links:
        record_event(conn, ident, "link", "", f"page:{link['url']}")
    return ident


def owner_wait_update_links(
    conn: psycopg.Connection[DictRow],
    ident: str,
    new_links: list[dict[str, str]],
    *,
    replace: bool = False,
) -> dict[str, Any]:
    """Attach or replace validated page links on an open owner_wait ask."""
    from psycopg.types.json import Jsonb

    if not new_links:
        raise ValueError("at least one --link is required")
    deduped_new = _dedupe_owner_wait_links(new_links)
    if not _ensure_item_links_column(conn):
        raise ValueError(
            f"{OWNER_WAIT_LINKS_SCHEMA_REQUIRED_ERROR}: driver_state.item.links column is missing "
            "and this role cannot migrate it; apply the schema migration first"
        )
    row = conn.execute(
        "SELECT kind, status, links FROM driver_state.item WHERE id=%s FOR UPDATE", (ident,)
    ).fetchone()
    if row is None:
        raise ValueError("item no longer exists")
    if row["kind"] != "owner_wait":
        raise ValueError("owner-wait link accepts only owner_wait items")
    if row["status"] in {"done", "dropped"}:
        raise ValueError("cannot update links on a closed owner wait")
    existing = _normalize_stored_links(row.get("links"))
    merged = deduped_new if replace else _dedupe_owner_wait_links([*existing, *deduped_new])
    if merged != existing:
        conn.execute(
            "UPDATE driver_state.item SET links=%s, updated_utc=now() WHERE id=%s",
            (Jsonb(merged), ident),
        )
        record_event(conn, ident, "owner_wait_links", "", json.dumps(merged, sort_keys=True))
    return {"id": ident, "links": merged}


_RESOLVED_AT = (
    "CASE WHEN i.status IN ('done','dropped') THEN (SELECT max(e.utc) FROM driver_state.event e "
    "WHERE e.item_id=i.id AND e.what='status' AND e.to_value IN ('done','dropped')) END"
)


def owner_wait_resolve(conn: psycopg.Connection[DictRow], ident: str, reason: str, *, answer: bool = False) -> dict:
    """Mark an owner wait done once; repeating the call changes nothing and returns the same time."""
    row = conn.execute("SELECT kind, status FROM driver_state.item WHERE id=%s FOR UPDATE", (ident,)).fetchone()
    if row is None:
        raise ValueError("item no longer exists")
    if row["kind"] != "owner_wait":
        raise ValueError("owner-wait answer and resolve accept only owner_wait items")
    if answer:
        previous = conn.execute(
            "SELECT to_value FROM driver_state.event WHERE item_id=%s AND what=%s",
            (ident, OWNER_ANSWER_EVENT),
        ).fetchone()
        if previous is not None and previous["to_value"] != reason:
            raise ValueError("an owner answer was already recorded for this ask")
        if previous is None:
            if row["status"] == "dropped":
                raise ValueError("cannot record an owner answer on a dropped ask")
            record_event(conn, ident, OWNER_ANSWER_EVENT, "", reason)
    if row["status"] not in {"done", "dropped"}:
        if answer:
            record_evidence(conn, ident, "The owner answered the ask", "owner-wait answer", reason)
            reason = "Owner answer recorded"
        else:
            record_evidence(conn, ident, "The owner resolved the ask", "owner-wait resolve", reason)
        change_status(conn, ident, "done", reason)
    resolved = conn.execute(
        f"SELECT {_RESOLVED_AT} AS resolved_at FROM driver_state.item i WHERE i.id=%s", (ident,)
    ).fetchone()
    resolved_at = resolved["resolved_at"] if resolved else None
    return {"id": ident, "resolved_at": _format_utc(resolved_at) if resolved_at else None}


def recent_owner_answers(conn: psycopg.Connection[DictRow], *, lane: str | None = None) -> list[dict]:
    if lane is not None:
        return conn.execute(
            "SELECT i.id, i.lane, i.statement, e.utc, e.to_value AS answer "
            "FROM driver_state.event e JOIN driver_state.item i ON i.id=e.item_id "
            "WHERE i.kind='owner_wait' AND e.what=%s AND i.lane=%s AND e.utc >= now() - interval '24 hours' "
            "ORDER BY e.utc DESC, i.id",
            (OWNER_ANSWER_EVENT, lane),
        ).fetchall()
    return conn.execute(
        "SELECT i.id, i.lane, i.statement, e.utc, e.to_value AS answer "
        "FROM driver_state.event e JOIN driver_state.item i ON i.id=e.item_id "
        "WHERE i.kind='owner_wait' AND e.what=%s AND e.utc >= now() - interval '24 hours' "
        "ORDER BY e.utc DESC, i.id",
        (OWNER_ANSWER_EVENT,),
    ).fetchall()


def owner_wait_answer(answer: str) -> str:
    if not answer.strip() or len(answer) > OWNER_ANSWER_MAX or not answer.isprintable():
        raise argparse.ArgumentTypeError(f"--answer must be one printable line of 1 to {OWNER_ANSWER_MAX} characters")
    return answer


def owner_wait_list(conn: psycopg.Connection[DictRow]) -> dict:
    """Open owner waits on every lane, oldest first, as one owner_wait.v1 object."""
    from psycopg import IsolationLevel

    conn.isolation_level = IsolationLevel.REPEATABLE_READ
    conn.read_only = True
    as_of = conn.execute("SELECT now() AS as_of").fetchone()
    assert as_of is not None  # A constant SELECT always returns a row.
    links_select = "i.links AS links, " if _item_has_links_column(conn) else "'[]'::jsonb AS links, "
    rows = conn.execute(
        f"SELECT i.id, i.lane, i.statement AS what, i.created_utc AS since, {links_select}"
        f"{_RESOLVED_AT} AS resolved_at, "
        "ARRAY(SELECT l.ref FROM driver_state.link l WHERE l.item_id=i.id AND l.kind=%s ORDER BY l.ref) AS blocks "
        "FROM driver_state.item i WHERE i.kind='owner_wait' AND i.status NOT IN ('done','dropped') "
        "ORDER BY i.created_utc, i.id",
        (OWNER_WAIT_LINK,),
    ).fetchall()
    items = [
        {
            "id": row["id"],
            "lane": row["lane"],
            "what": row["what"],
            "since": _format_utc(row["since"]),
            "blocks": list(row["blocks"]),
            "links": _normalize_stored_links(row.get("links")),
            "resolved_at": _format_utc(row["resolved_at"]) if row["resolved_at"] else None,
        }
        for row in rows
    ]
    return {"schema": "owner_wait.v1", "as_of": _format_utc(as_of["as_of"]), "items": items}


def owner_wait_parser(subs: argparse._SubParsersAction) -> None:
    group = subs.add_parser("owner-wait", help="Record and list decisions and actions waiting on the owner.")
    commands = group.add_subparsers(dest="owner_wait_verb", required=True)

    def epilog(example: str, outputs: str) -> str:
        return (
            f"Example:\n  .venv/bin/python -m lu_machinery.control_plane.driver_tracker owner-wait {example}\n\n"
            f"Outputs: {outputs}\n"
            "Exit codes: 0 success, 2 invalid or refused input, 3 database operation failed.\n"
            "Related: the Monitor reads owner-wait list --json; show displays the audited item history."
        )

    create = commands.add_parser(
        "add",
        description="Record one open ask per subject across all lanes. A repeated alias prints the existing item ID.",
        epilog=epilog(
            "add --lane infra --alias ask-merge-grant --subject 'machinery#12/merge-grant' "
            "--summary 'Approve the queue grant' --blocks machinery#12",
            "Print the item ID to stdout. Report the existing item on stderr if the subject is already open.",
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    create.add_argument("--lane", required=True, type=owner_wait_lane, help="Lane the ask blocks, e.g. infra")
    create.add_argument("--alias", required=True, help="Unique retry key for this ask, e.g. ask-merge-grant")
    create.add_argument(
        "--subject", required=True, type=owner_wait_subject,
        help="Stable question key shared by every lane, e.g. machinery#12/merge-grant (case-insensitive)",
    )
    create.add_argument(
        "--summary",
        required=True,
        type=owner_wait_summary,
        help=f"Your own one-line words, at most {OWNER_WAIT_SUMMARY_MAX} characters; no quotes or host detail",
    )
    create.add_argument(
        "--blocks",
        action="append",
        default=[],
        type=owner_wait_block,
        metavar="REF",
        help="Blocked item: C-0001 or KEY#N, e.g. machinery#12. Repeat up to 20 times",
    )
    create.add_argument(
        "--link",
        action="append",
        default=[],
        type=owner_wait_link,
        metavar="URL|LABEL=URL",
        help=(
            "Page to open (http(s)://... or Monitor-relative /path), optionally LABEL=URL. "
            f"Required when --summary names a page, PR, issue, doc, or URL. Repeat up to {OWNER_WAIT_LINKS_MAX} times"
        ),
    )
    attach_links = commands.add_parser(
        "link",
        description="Attach or replace validated page links on an open owner wait.",
        epilog=epilog(
            "link C-0001 --link 'PR #2939=https://github.com/owner/name/pull/2939'",
            "Print id and links as JSON.",
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    attach_links.add_argument("id", help="Item ID or alias, e.g. C-0001")
    attach_links.add_argument(
        "--link",
        action="append",
        required=True,
        type=owner_wait_link,
        metavar="URL|LABEL=URL",
        help=f"Page to open (http(s)://... or Monitor-relative /path), optionally LABEL=URL. Repeat up to {OWNER_WAIT_LINKS_MAX} times",
    )
    attach_links.add_argument(
        "--replace",
        action="store_true",
        help="Replace existing links on this ask instead of merging",
    )
    done = commands.add_parser(
        "resolve",
        description="Close an owner wait with evidence. Use answer to record an owner's reply.",
        epilog=epilog("resolve ask-merge-grant --reason 'Grant recorded'", "Print id and resolved_at as JSON."),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    done.add_argument("id", help="Item ID or alias, e.g. C-0001")
    done.add_argument("--reason", required=True, help="Why the ask is resolved; kept in history, never shown")
    answered = commands.add_parser(
        "answer",
        description="Record the owner's answer in item history and close the ask in the same transaction.",
        epilog=epilog(
            "answer ask-merge-grant --answer 'Approved for this release'",
            "Print id and resolved_at as JSON. The next startup render includes the answer.",
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    answered.add_argument("id", help="Item ID or alias, e.g. C-0001")
    answered.add_argument(
        "--answer", required=True, type=owner_wait_answer,
        help=f"Paraphrase the answer in one line of at most {OWNER_ANSWER_MAX} characters",
    )
    listing = commands.add_parser(
        "list",
        description="List open owner waits on every lane, oldest first.",
        epilog=epilog("list --json", "Print one owner_wait.v1 JSON object to stdout."),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    listing.add_argument("--json", action="store_true", required=True, help="Emit owner_wait.v1 JSON")
    for command in (create, attach_links, done, answered, listing):
        command.add_argument(
            "--actor",
            default=os.environ.get("LU_INBOX_WORKER") or os.environ.get("LU_DRIVER_STATE_ACTOR") or getpass.getuser(),
            help="Self-reported actor; default LU_INBOX_WORKER, LU_DRIVER_STATE_ACTOR, or OS user",
        )


def journal_timestamp(value: str, *, utc_only: bool = False) -> datetime:
    date = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
    seconds = r":[0-5][0-9](?:\.[0-9]+)?"
    clock = r"[0-9]{2}:[0-9]{2}" + (f"(?:{seconds})?" if utc_only else seconds)
    zone = r"(?:Z|\+00:00)" if utc_only else r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
    if re.fullmatch(f"{date}T{clock}{zone}", value, re.IGNORECASE):
        try:
            return timestamp(value.upper())
        except ValueError, OverflowError:
            pass
    if utc_only:
        raise ValueError("--occurred-at requires a UTC timestamp, e.g. 2026-11-24T12:00:00Z")
    raise ValueError("--since requires an RFC 3339 timestamp, e.g. 2026-11-24T12:00:00Z")


def journal_link(raw: str) -> dict[str, str]:
    label, separator, url = raw.partition("=")
    if separator and label.strip() and not re.search(r"[\s\x00-\x1f\x7f\\]", url):
        try:
            parsed = urlsplit(url)
            _ = parsed.port  # Refuse non-numeric and out-of-range ports.
            if parsed.scheme in {"http", "https"} and parsed.hostname:
                return {"label": label, "url": url}
        except ValueError:
            pass
    raise argparse.ArgumentTypeError("link must be LABEL=URL with an absolute HTTP(S) URL")


def journal_parser(subs: argparse._SubParsersAction) -> None:
    journal = subs.add_parser("journal", help="Append and read the project journal.")
    commands = journal.add_subparsers(dest="journal_verb", required=True)

    def epilog(example: str, outputs: str) -> str:
        return (
            f"Example:\n  .venv/bin/python -m lu_machinery.control_plane.driver_tracker journal {example}\n\n"
            f"Outputs: {outputs}\n"
            "Exit codes: 0 success, 2 invalid or refused input, 3 database operation failed.\n"
            "Related: project keys come from the packaged fleet repository registry."
        )

    append = commands.add_parser(
        "add",
        description="Append a journal entry as LU_INBOX_WORKER. Use a source key for retries.",
        epilog=epilog(
            "add --project fleet --type note --headline Progress --body 'Recorded a result'",
            "Append one entry and print its ID to stdout.",
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    listing = commands.add_parser(
        "list",
        description="Read journal entries. Use filters to select a project or event type.",
        epilog=epilog("list --project fleet --json", "Print one journal.v1 JSON object to stdout."),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    for command in (append, listing):
        default_help = "" if command is append else "; defaults to all"
        command.add_argument(
            "--project",
            type=journal_project,
            required=command is append,
            help=f"Project key from the packaged registry, or fleet{default_help}",
        )
        command.add_argument(
            "--type",
            choices=JOURNAL_TYPES,
            required=command is append,
            help=f"Journal entry type, e.g. note{default_help}",
        )
    append.add_argument("--headline", required=True, help="1 to 140 characters")
    append.add_argument("--body", required=True, help="Up to 2,000 characters")
    append.add_argument(
        "--link",
        type=journal_link,
        action="append",
        default=[],
        metavar="LABEL=URL",
        help="Optional HTTP(S) reference, e.g. Report=https://example.test/report. Repeat up to 10 times.",
    )
    append.add_argument("--occurred-at", metavar="UTC", help="Event time, defaults to DB time")
    append.add_argument("--source-key", help="A repeat of this key prints the existing entry ID")
    append.add_argument("--source-item", metavar="C-n", help="Optional driver-state item ID")
    append.add_argument("--corrects", type=int, metavar="ID", help="Existing ID for a correction")
    listing.add_argument("--json", action="store_true", required=True, help="Emit journal.v1 JSON")
    listing.add_argument("--since", metavar="RFC3339", help="Inclusive event-time lower bound")
    listing.add_argument("--after-id", type=int, help="Exclusive ID lower bound")
    listing.add_argument("--limit", type=int, default=50, help="1 to 100 entries, default 50")
    listing.add_argument("--offset", type=int, default=0, help="Skip this many matching entries")
    listing.add_argument(
        "--include-telemetry",
        action="store_true",
        help="Include operational telemetry rows such as compact_recall (excluded by default)",
    )


def _fleet_repo_maps() -> tuple[set[str], dict[str, str]]:
    """Return (repo_keys, github_slug_lower -> repo_key) from the packaged fleet registry."""
    import yaml

    from lu_machinery.config_layer.loader import packaged_config_path, read_runtime_yaml

    try:
        registry = read_runtime_yaml(packaged_config_path("fleet_repos.yaml"))
    except OSError, UnicodeError, yaml.YAMLError:
        return _registry_keys(), {}
    repos = registry.get("repos") if isinstance(registry, dict) else None
    if not isinstance(repos, dict) or not repos:
        return _registry_keys(), {}
    keys: set[str] = set()
    slug_to_key: dict[str, str] = {}
    for raw_key, entry in repos.items():
        key = str(raw_key)
        keys.add(key)
        if isinstance(entry, dict):
            for github in (entry.get("github"), entry.get("alternate_github")):
                if isinstance(github, str) and "/" in github:
                    slug_to_key[github.lower()] = key
            for alt in entry.get("aliases") or ():
                if isinstance(alt, str) and "/" in alt:
                    slug_to_key[alt.lower()] = key
    return keys, slug_to_key


def owner_order_issue_ref(ref: str) -> str:
    """Validate and normalize a linked issue ref (KEY#N or owner/repo#N -> key#N)."""
    cleaned = ref.strip() if isinstance(ref, str) else ""
    keys, slug_to_key = _fleet_repo_maps()
    slug_match = _REPO_SLUG_ISSUE_RE.fullmatch(cleaned)
    if slug_match is not None:
        mapped = slug_to_key.get(slug_match.group(1).lower())
        if mapped is not None:
            return f"{mapped}#{slug_match.group(2)}"
    key_match = _REPO_KEY_ISSUE_RE.fullmatch(cleaned)
    if key_match is not None and key_match.group(1) in keys:
        return f"{key_match.group(1)}#{key_match.group(2)}"
    raise argparse.ArgumentTypeError(
        "--issue must be KEY#N (e.g. machinery#3024) for an installed fleet repository"
    )


def validate_standing_check(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("--standing-check must be text")
    cleaned = " ".join(value.strip().split())
    if not cleaned or len(cleaned) > OWNER_ORDERS_CHECK_MAX:
        raise ValueError(f"--standing-check must contain 1 to {OWNER_ORDERS_CHECK_MAX} characters")
    if any(not ch.isprintable() or unicodedata.category(ch) in _LINK_DISALLOWED_UNICODE_CATS for ch in cleaned):
        raise ValueError("--standing-check must be one line of printable text")
    from lu_machinery.api.opsec_scan import scan_text

    if findings := scan_text(cleaned, field_path="standing_check"):
        kinds = ", ".join(sorted({finding.kind for finding in findings}))
        raise ValueError(f"--standing-check contains deployment detail ({kinds})")
    return cleaned


def _lead_lane_and_recipient() -> tuple[str, str]:
    """Return (lead_lane_name, lead_recipient_seat) from driver_lanes.json."""
    from lu_machinery.config_layer import load_config_data

    cfg = load_config_data("driver_lanes.json")
    recipient = str(cfg.get("guard_sender") or "")
    lead_lane = next(
        (str(entry["name"]) for entry in cfg.get("lanes") or () if isinstance(entry, dict) and entry.get("lead")),
        "cto",  # not-a-parameter: fallback lane identifier
    )
    return lead_lane, recipient


def _default_digest_sender() -> str:
    if env_worker := os.environ.get("LU_INBOX_WORKER"):
        return env_worker
    from lu_machinery.config_layer import load_config_data

    cfg = load_config_data("driver_lanes.json")
    return next(
        (str(entry["name"]) for entry in cfg.get("lanes") or () if isinstance(entry, dict) and entry.get("epic") == "devops"),
        getpass.getuser(),
    )


def validate_period_hours(value: float) -> float:
    if type(value) is bool or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError("--period-hours must be a finite positive number")
    hours = float(value)
    if hours <= 0 or hours > 8760:  # not-a-parameter: hours in one calendar year
        raise ValueError("--period-hours must be greater than 0 and at most 8760")
    return round(hours, 2)


def decision_requires_action(statement: str, done_when: str) -> bool:
    """Return True when a decision item asks for something to be done rather than recording a passive note."""
    stmt = (statement or "").strip()
    dw = (done_when or "").strip()
    if _ROUTING_CARD_RE.match(stmt):
        return False
    if is_standing_step_text(stmt, dw):
        return True
    return not _PASSIVE_DECISION_DW_RE.match(dw)


def is_standing_step_text(statement: str, done_when: str) -> bool:
    """Return True when text describes a recurring workflow step ('on every page', 'every cycle', etc.)."""
    return bool(_STANDING_STEP_RE.search(statement or "") or _STANDING_STEP_RE.search(done_when or ""))


def _requires_order_issue_link(kind: Any, statement: str, done_when: str) -> bool:
    if kind == "operator_order":
        return True
    return kind == "decision" and decision_requires_action(statement, done_when)


def qualifying_order_evidence(row: Mapping[str, Any]) -> bool:
    """Check the stored receipt and its inspectable target without running recorded commands."""
    command = str(row.get("command") or "")
    excerpt = str(row.get("excerpt") or "")
    if excerpt.strip().lower() in _ORDER_PLACEHOLDER_EXCERPTS or _MERGE_ONLY_CLAIM_RE.match(str(row.get("claim") or "").strip()):
        return False
    if hashlib.sha256(excerpt.encode()).hexdigest() != row.get("excerpt_sha256"):
        return False
    # Accept a single observation, never shell wrappers, compound commands or a merge claim alone.
    if re.search(r"[;|\n\r`$<>&]", command):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    if not tokens:
        return False
    exe, *args = tokens
    if Path(exe).name == "curl" and args and not any(ch.isspace() for ch in args[-1]):
        try:
            page = urlsplit(args[-1])
            if page.hostname in {"github.com", "www.github.com", "api.github.com"} and re.search(
                r"/(?:pulls?|commits?)/", unquote(page.path), re.IGNORECASE
            ):
                return False
            return bool(page.scheme in {"http", "https"} and page.hostname and all(
                re.fullmatch(r"-[fsSLi]+|--(?:fail|silent|show-error|location)", flag) for flag in args[:-1]
            ))
        except ValueError:
            return False
    if Path(exe).name == "gh":
        if args and args[0] in {"-R", "--repo"}:
            args = args[2:]
        if args[:2] != ["run", "view"] or len(args) < 3 or not re.fullmatch(r"[1-9][0-9]*", args[2]):
            return False
        options = iter(args[3:])
        for flag in options:
            if flag == "--log":
                continue
            if flag not in {"-R", "--repo", "--json", "--jq", "-q"} or next(options, "-").startswith("-"):
                return False
        return True
    if Path(exe).name == "sha256sum" and len(args) == 1 and not args[0].startswith("-"):
        return bool(re.fullmatch(r"[a-f0-9]{64} [ *]" + re.escape(args[0]), excerpt.strip()))
    return False


def _owner_work(row: Mapping[str, Any], lead_lane: str) -> bool:
    """Include lead work by default. Bookkeeping needs explicit attribution."""
    kind = row["kind"]
    if kind == "owner_wait":
        return False
    if kind in {"operator_order", "standing_order"}:
        return True
    statement = row.get("statement") or ""
    source = row.get("source_ref") or ""
    # A handoff can inventory many still-unentered IDs. Only its source assigns work.
    if kind == "handoff_note":
        return bool(_OWNER_MSG_ID_RE.search(source) or re.search(r"(?i)\b(?:operator|owner|user)\b", source))
    if _OWNER_MSG_ID_RE.search(source) or _OWNER_MSG_ID_RE.search(statement):
        return True
    if row["lane"] != lead_lane:
        return False
    if re.search(r"(?i)\b(?:operator|owner|user)\b", source) or re.match(r"(?i)^(?:operator|owner|user)\b", statement):
        return True
    # The CTO learning ledger uses ML- commitments for internal process corrections.
    if kind == "commitment" and (row.get("alias") or "").startswith("ML-"):
        return False
    return kind != "inflight" and not _ROUTING_CARD_RE.match(statement.strip())


def parse_standing_check_event(event: Mapping[str, Any]) -> dict[str, Any] | None:
    raw = event.get("to_value")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = json_depth.loads(raw, max_depth=8)  # not-a-parameter: JSON depth safety bound
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    check_cmd = parsed.get("check")
    period = parsed.get("period_hours")
    if not isinstance(check_cmd, str) or not check_cmd.strip():
        return None
    if type(period) is bool or not isinstance(period, (int, float)) or not math.isfinite(float(period)) or period <= 0:
        return None
    out: dict[str, Any] = {"check": check_cmd.strip(), "period_hours": round(float(period), 2)}
    if isinstance(event.get("utc"), datetime):
        out["registered_at"] = _format_utc(event["utc"])
    return out


def _require_order_close_proof(conn: psycopg.Connection[DictRow], ident: str) -> None:
    row = conn.execute(
        "SELECT kind, statement, done_when, lane, source_ref, alias FROM driver_state.item WHERE id=%s",
        (ident,),
    ).fetchone()
    if row is None:
        return
    kind = row.get("kind")
    if not _owner_work(row, _lead_lane_and_recipient()[0]) and not (
        kind == "decision" and decision_requires_action(row["statement"], row["done_when"])
    ):
        return
    ev_rows = conn.execute(
        "SELECT claim, command, excerpt, excerpt_sha256, utc FROM driver_state.evidence "
        "WHERE item_id=%s ORDER BY utc DESC",
        (ident,),
    ).fetchall()
    qualifying = [ev for ev in ev_rows if qualifying_order_evidence(ev)]
    if not qualifying:
        raise ValueError(
            f"{ORDER_PROOF_REQUIRED_ERROR}: closing {ident} ({kind}) requires recorded observed working proof "
            "(curl URL, gh run view ID or sha256sum FILE with matching output). A merge alone is insufficient"
        )
    sc_row = conn.execute(
        "SELECT to_value, utc FROM driver_state.event "
        "WHERE item_id=%s AND what=%s ORDER BY utc DESC LIMIT 1",
        (ident, STANDING_CHECK_EVENT),
    ).fetchone()
    if sc_row is not None:
        spec = parse_standing_check_event(sc_row)
        if spec is not None:
            latest_utc = qualifying[0].get("utc")
            if isinstance(latest_utc, datetime):
                now_row = conn.execute("SELECT now() AS now").fetchone()
                now = now_row["now"] if now_row and isinstance(now_row.get("now"), datetime) else datetime.now(UTC)
                age_hours = (now - latest_utc).total_seconds() / 3600.0
                if age_hours >= spec["period_hours"]:
                    raise ValueError(
                        f"{STANDING_PROOF_STALE_ERROR}: standing step {ident} proof is {age_hours:.1f}h old "
                        f"(period {spec['period_hours']:g}h); record fresh proof before closing"
                    )


def _extract_qualified_issues(raw_text: str, repo_maps: tuple[set[str], dict[str, str]]) -> list[str]:
    if not raw_text:
        return []
    keys, slug_to_key = repo_maps
    found: list[str] = []
    seen: set[str] = set()

    def add_ref(ref: str) -> None:
        if ref not in seen:
            seen.add(ref)
            found.append(ref)

    for match in _GITHUB_ISSUE_URL_RE.finditer(raw_text):
        key = slug_to_key.get(match.group(1).lower())
        if key is not None:
            add_ref(f"{key}#{match.group(2)}")
    for match in _REPO_SLUG_ISSUE_RE.finditer(raw_text):
        key = slug_to_key.get(match.group(1).lower())
        if key is not None:
            add_ref(f"{key}#{match.group(2)}")
    for match in _REPO_KEY_ISSUE_RE.finditer(raw_text):
        if match.group(1) in keys:
            add_ref(f"{match.group(1)}#{match.group(2)}")
    return found


def _public_repo_keys() -> set[str] | None:
    """Return the set of explicitly public fleet repository keys, or None if unavailable."""
    try:
        from lu_machinery.orchestration.fleet_repos import FleetRepoError, load_fleet_repos

        repos = load_fleet_repos()
    except (FleetRepoError, OSError, ValueError):
        return None
    return {
        key
        for key, repo in repos.items()
        if (repo.visibility == "public" if repo.visibility is not None else repo.role.startswith("public-"))
    }


def contains_non_public_github_url(text: str, public_slugs: set[str]) -> bool:
    """Withhold GitHub URLs unless the repository is explicitly public, including on registry failure."""
    return any(match[1].lower() not in public_slugs for match in _GITHUB_REPO_URL_RE.finditer(unquote(text)))


def _contains_non_public_repo_ref(
    raw_text: str, public_keys: set[str] | None, repo_maps: tuple[set[str], dict[str, str]] | None = None,
) -> bool:
    if not raw_text:
        return False
    keys, slug_to_key = repo_maps or _fleet_repo_maps()
    public_slugs = {slug for slug, key in slug_to_key.items() if public_keys and key in public_keys}
    if contains_non_public_github_url(raw_text, public_slugs):
        return True
    for match in _REPO_KEY_ISSUE_RE.finditer(raw_text):
        key = match.group(1)
        if key in keys and (public_keys is None or key not in public_keys):
            return True
    for match in _REPO_SLUG_ISSUE_RE.finditer(raw_text):
        key = slug_to_key.get(match.group(1).lower())
        if key is not None and (public_keys is None or key not in public_keys):
            return True
    return False


def sanitize_public_order_summary(
    statement: str, *, item_id: str, alias: str | None = None, public_keys: set[str] | None = None,
    repo_maps: tuple[set[str], dict[str, str]] | None = None,
) -> tuple[str, bool]:
    """Produce a public-safe one-line order summary with zero owner words, host details, or private refs.

    A caller with many orders passes the ``repo_maps`` it read: each reading of the registry costs a file read.
    """
    from lu_machinery.api.opsec_scan import scan_text

    raw = " ".join(str(statement or "").splitlines()).strip()
    resolved_public = _public_repo_keys() if public_keys is None else public_keys
    safe_alias = (
        alias
        if isinstance(alias, str) and alias and not _QUOTE_MARKS.intersection(alias) and not scan_text(alias)
        and not _contains_non_public_repo_ref(alias, resolved_public, repo_maps)
        else None
    )
    fallback = f"Order {safe_alias or item_id} (details withheld — run lu-driver-state show {item_id})"
    # Never echo statements that carry quoted speech, verbatim operator chat, or private repo refs.
    if _QUOTE_MARKS.intersection(raw) or _QUOTED_SPAN_RE.search(raw) or _VERBATIM_OWNER_RE.search(raw):
        return fallback, True
    if _contains_non_public_repo_ref(raw, resolved_public, repo_maps):
        return fallback, True
    cleaned = _strip_leading_attribution(raw)
    cleaned = _OWNER_PAREN_SCRUB_RE.sub("", cleaned)
    cleaned = _INTERNAL_REF_SCRUB_RE.sub("", cleaned)
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" -:;,.")
    if len(cleaned) > OWNER_ORDERS_SUMMARY_MAX:
        cleaned = cleaned[: OWNER_ORDERS_SUMMARY_MAX - 1].rstrip() + "…"
    if not cleaned or len(cleaned) < 8 or _QUOTE_MARKS.intersection(cleaned):
        return fallback, True
    if any(not ch.isprintable() or unicodedata.category(ch) in _LINK_DISALLOWED_UNICODE_CATS for ch in cleaned):
        return fallback, True
    if scan_text(cleaned, field_path="summary"):
        return fallback, True
    return cleaned, False


def _order_age_bucket(age_days: float) -> str:
    if age_days < 1.0:  # not-a-parameter: calendar age histogram boundary
        return "<1d"
    if age_days < 3.0:  # not-a-parameter: calendar age histogram boundary
        return "1-3d"
    if age_days < 7.0:  # not-a-parameter: calendar age histogram boundary
        return "3-7d"
    if age_days < 14.0:  # not-a-parameter: calendar age histogram boundary
        return "7-14d"
    if age_days < 30.0:  # not-a-parameter: calendar age histogram boundary
        return "14-30d"
    return ">=30d"


def _order_fingerprint(statement: str) -> str:
    cleaned = _strip_leading_attribution(" ".join(str(statement or "").splitlines()).strip()).lower()
    cleaned = re.sub(r"[^a-z0-9#]+", " ", cleaned).strip()
    return cleaned[:96]


def owner_orders_set_check(
    conn: psycopg.Connection[DictRow],
    ident: str,
    check_cmd: str,
    period_hours: float,
) -> dict[str, Any]:
    """Attach or update a recurring verification check and period on an open order/decision."""
    valid_check = validate_standing_check(check_cmd)
    valid_period = validate_period_hours(period_hours)
    row = conn.execute(
        "SELECT kind, status FROM driver_state.item WHERE id=%s FOR UPDATE",
        (ident,),
    ).fetchone()
    if row is None:
        raise ValueError("item no longer exists")
    if row["kind"] not in {"operator_order", "decision", "standing_order"}:
        raise ValueError("owner-orders set-check accepts only operator_order, decision, or standing_order items")
    if row["status"] in {"done", "dropped"}:
        raise ValueError("cannot set standing check on a closed item")
    payload = json.dumps({"check": valid_check, "period_hours": valid_period}, sort_keys=True)
    record_event(conn, ident, STANDING_CHECK_EVENT, "Standing step check registered", payload)
    return {"id": ident, "check": valid_check, "period_hours": valid_period}


def _resolve_owner_messages_dir(explicit: Path | None = None) -> Path | None:
    """Locate the private owner-messages directory without hardcoding host paths."""
    if explicit is not None:
        candidate = explicit
    elif raw := os.environ.get(OWNER_MESSAGES_DIR_ENV):
        candidate = Path(raw)
    else:
        try:
            from lu_machinery import state_paths

            candidate = state_paths.batch_state_path("cto", "owner-messages")
        except (ValueError, OSError):
            return None
    try:
        if candidate.is_symlink() or not candidate.is_dir():
            return None
    except OSError:
        return None
    return candidate


def _owner_message_text_sha256(body: str) -> str:
    """Hash message text without ever returning or storing the text itself."""
    return hashlib.sha256(body.strip().encode("utf-8")).hexdigest()


def _read_owner_messages(
    messages_dir: Path | None,
    *,
    now: datetime | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Read private owner-messages/<YYYY-MM-DD>.md metadata and checksums without returning message text."""
    if messages_dir is None:
        return [], 0
    try:
        files = sorted(messages_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return [], 0

    parsed_messages: list[dict[str, Any]] = []
    files_scanned = 0
    for path in files:
        match = _OWNER_MSG_FILE_RE.fullmatch(path.name)
        if match is None:
            continue
        day = match.group(1)
        try:
            file_date = datetime.fromisoformat(f"{day}T00:00:00+00:00")
        except ValueError:
            continue
        if now is not None and file_date > now:
            continue
        try:
            if path.is_symlink() or not path.is_file():
                continue
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        files_scanned += 1
        entries: list[tuple[str, str]] = []
        cur_hm: str | None = None
        cur_buf: list[str] = []
        for line in lines:
            m = _OWNER_MSG_LINE_RE.match(line)
            if m:
                if cur_hm is not None:
                    entries.append((cur_hm, " ".join(cur_buf)))
                cur_hm, cur_buf = m.group(1), [m.group(2)]
            elif cur_hm is not None and line.strip() and not line.startswith("#"):
                cur_buf.append(line.strip())
        if cur_hm is not None:
            entries.append((cur_hm, " ".join(cur_buf)))

        occurrences: Counter[str] = Counter()
        for hm, body in entries:
            occurrences[hm] += 1
            try:
                msg_dt = datetime.fromisoformat(f"{day}T{hm}:00+00:00")
            except ValueError:
                continue
            if now is not None and msg_dt > now:
                continue
            ident = f"MSG-{day.replace('-', '')}-{hm.replace(':', '')}"
            if occurrences[hm] > 1:
                ident += f"-{occurrences[hm]}"
            parsed_messages.append({
                "id": ident,
                "day": day,
                "hm": hm,
                "created_dt": msg_dt,
                "text_sha256": _owner_message_text_sha256(body),
                "is_directive": bool(_OWNER_MSG_DIRECTIVE_RE.search(body) or body.rstrip().endswith("?")),
                "is_standing_step": is_standing_step_text(body, ""),
            })
    return parsed_messages, files_scanned


def parse_owner_message_verdict_event(event: Mapping[str, Any]) -> dict[str, Any] | None:
    """Parse one driver_state.event row for owner_message_verdict."""
    raw = event.get("to_value")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = json_depth.loads(raw, max_depth=8)  # not-a-parameter: JSON depth safety bound
    except (ValueError, RecursionError):
        return None
    if not isinstance(parsed, dict):
        return None
    msg_id = parsed.get("message_id")
    verdict = parsed.get("verdict")
    if not isinstance(msg_id, str) or _OWNER_MSG_ID_RE.fullmatch(msg_id) is None:
        return None
    if not isinstance(verdict, str) or verdict not in {"NO_ORDER", "ENTERED", "RETRACTED"}:
        return None
    entry_id = parsed.get("entry_id")
    text_sha256 = parsed.get("text_sha256")
    operator_ref = parsed.get("operator_ref")
    if verdict == "RETRACTED":
        entry_id = None
        text_sha256 = None
    else:
        if not isinstance(text_sha256, str) or _SHA256_HEX_RE.fullmatch(text_sha256) is None:
            return None
        if verdict == "ENTERED":
            if not isinstance(entry_id, str) or not entry_id.strip():
                return None
            entry_id = entry_id.strip()
        else:
            entry_id = None
    if operator_ref is not None and not isinstance(operator_ref, str):
        operator_ref = None
    utc_val = event.get("utc")
    return {
        "item_id": event.get("item_id"),
        "message_id": msg_id,
        "verdict": verdict,
        "entry_id": entry_id,
        "text_sha256": text_sha256,
        "operator_ref": operator_ref,
        "reason": str(event.get("reason") or ""),
        "actor": str(event.get("actor") or ""),
        "utc": utc_val,
    }


def _load_owner_message_verdicts(
    conn: psycopg.Connection[DictRow],
    *,
    as_of: datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Reconstruct latest owner-message verdict per message_id from driver_state.event."""
    rows = conn.execute(
        "SELECT item_id, actor, to_value, reason, utc FROM driver_state.event "
        "WHERE what = %s ORDER BY utc ASC, ctid ASC",
        (OWNER_MESSAGE_VERDICT_EVENT,),
    ).fetchall()
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        if as_of is not None and isinstance(row.get("utc"), datetime) and row["utc"] > as_of:
            continue
        parsed = parse_owner_message_verdict_event(row)
        if parsed is not None:
            latest[parsed["message_id"]] = parsed
    return latest


def _ensure_owner_message_verdicts_anchor(conn: psycopg.Connection[DictRow]) -> str:
    """Return or create the single dropped anchor item carrying NO_ORDER message verdict events."""
    row = conn.execute(
        "SELECT id FROM driver_state.item WHERE alias = %s",
        (OWNER_MESSAGE_VERDICTS_ALIAS,),
    ).fetchone()
    if row is not None:
        return cast(str, row["id"])
    created = conn.execute(
        "INSERT INTO driver_state.item (alias,lane,kind,statement,owner,done_when,status) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id",
        (
            OWNER_MESSAGE_VERDICTS_ALIAS,
            "owner-messages",
            "decision",
            "Anchor entry for owner-message verdict events",
            "system",
            "recorded",
            "dropped",
        ),
    ).fetchone()
    if created is None:
        raise ValueError("anchor item insert returned no ID")
    return cast(str, created["id"])


def _scan_unentered_owner_messages(
    messages_dir: Path | None,
    tracked_items: list[dict[str, Any]],
    now: datetime,
    *,
    active_verdicts: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Scan private owner-messages/<YYYY-MM-DD>.md for directives never entered in the tracker.

    Returns (not_entered_entries, files_scanned). Never echoes any words of the owner.
    """
    if messages_dir is None:
        return [], 0
    lead_lane, lead_recipient = _lead_lane_and_recipient()
    referenced = {
        ref
        for item in tracked_items
        if item["created_utc"] <= now and _owner_work(item, lead_lane)
        for field in (("source_ref",) if item["kind"] == "handoff_note" else ("source_ref", "statement"))
        for ref in _OWNER_MSG_ID_RE.findall(item.get(field) or "")
    }

    parsed_messages, files_scanned = _read_owner_messages(messages_dir, now=now)
    verdicts = active_verdicts or {}
    unmatched: list[dict[str, Any]] = []
    for msg in parsed_messages:
        msg_dt: datetime = msg["created_dt"]
        age_hours = (now - msg_dt).total_seconds() / 3600.0
        if age_hours < OWNER_ORDERS_NOT_ENTERED_GRACE_HOURS:
            continue
        if not msg["is_directive"]:
            continue
        ident = msg["id"]
        if ident in referenced:
            continue
        verdict = verdicts.get(ident)
        verdict_kind = verdict.get("verdict") if verdict is not None else None
        if (
            verdict is not None
            and isinstance(verdict_kind, str)
            and verdict_kind in OWNER_ORDERS_MESSAGE_VERDICTS
            and verdict.get("text_sha256") == msg["text_sha256"]
        ):
            continue
        day = msg["day"]
        hm = msg["hm"]
        flags = ["not_entered"]
        if msg["is_standing_step"]:
            flags.append("standing_step_candidate")
        unmatched.append({
            "id": ident,
            "alias": None,
            "kind": "owner_message",
            "category": "not_entered",
            "lane": lead_lane,
            "owner": lead_recipient,
            "status": "not_entered",
            "parent_id": None,
            "created_utc": _format_utc(msg_dt),
            "_created_dt": msg_dt,
            "age_days": round(age_hours / 24.0, 1),
            "target_utc": None,
            "overdue": False,
            "summary": f"Owner message of {day} {hm}Z was not entered in the tracker",
            "summary_withheld": True,
            "issues": [],
            "issue_state": "missing",
            "red_flags": flags,
            "missing": f"not entered in the tracker (check private owner-messages/{day}.md at {hm}Z)",
            "standing_check": None,
            "proof": {"evidence_count": 0, "qualifying_count": 0, "last_evidence_at": None},
            "joined_ids": [],
            "_tier": 1,
            "_fingerprint": "",
            "_text_sha256": msg["text_sha256"],
        })
    return unmatched, files_scanned


def _describe_missing(
    *,
    is_standing_step: bool,
    standing_check: dict[str, Any] | None,
    issues: list[str],
    overdue_target: bool,
    status: str,
    red_flags: list[str],
) -> str:
    parts: list[str] = []
    if is_standing_step:
        if standing_check is not None:
            if standing_check["last_proven_at"] is None:
                parts.append(
                    f"repeating check never proven (check: {standing_check['check']}; every {standing_check['period_hours']:g}h)"
                )
            else:
                parts.append(
                    f"repeating check not proven in the last {standing_check['period_hours']:g}h "
                    f"(last proven {standing_check['age_hours']:.1f}h ago; check: {standing_check['check']})"
                )
        else:
            parts.append(
                f"repeating check has no check command registered and no proof in the last {OWNER_ORDERS_DEFAULT_STANDING_PERIOD_HOURS:g}h"
            )
    else:
        if not issues:
            parts.append("no linked GitHub issue")
        parts.append("no proof that it works yet")
    if overdue_target:
        parts.append("past due date")
    if status == "blocked":
        parts.append("marked blocked")
    if "closed_without_evidence" in red_flags:
        parts.append("linked issue closed without proof that it works")
    return "; ".join(parts)


def _group_order_preview(red_candidates: dict[str, dict[str, Any]]) -> int:
    # Join child items into their active red parent so one program does not consume multiple top-10 slots.
    joined_into: dict[str, str] = {}
    for ident, entry in list(red_candidates.items()):
        ancestor = entry.get("parent_id")
        seen_chain = {ident}
        root: str | None = None
        while isinstance(ancestor, str) and ancestor in red_candidates and ancestor not in seen_chain:
            seen_chain.add(ancestor)
            root = ancestor
            ancestor = red_candidates[ancestor].get("parent_id")
        if root is not None:
            joined_into[ident] = root
    for child_id, root_id in joined_into.items():
        red_candidates[root_id]["joined_ids"].append(child_id)
        del red_candidates[child_id]

    # Join duplicate roots sharing the same primary qualified issue or identical normalized statement.
    by_dedup_key: dict[str, str] = {}
    dup_joined = 0
    for ident in list(red_candidates.keys()):
        entry = red_candidates[ident]
        key = f"issue:{entry['issues'][0]}" if entry["issues"] else (f"fp:{entry['_fingerprint']}" if entry["_fingerprint"] else "")
        if not key:
            continue
        existing_id = by_dedup_key.get(key)
        if existing_id is None:
            by_dedup_key[key] = ident
            continue
        existing = red_candidates[existing_id]
        if (entry["_tier"], entry["_created_dt"], entry["id"]) < (existing["_tier"], existing["_created_dt"], existing["id"]):
            entry["joined_ids"].append(existing_id)
            entry["joined_ids"].extend(existing["joined_ids"])
            del red_candidates[existing_id]
            by_dedup_key[key] = ident
        else:
            existing["joined_ids"].append(ident)
            existing["joined_ids"].extend(entry["joined_ids"])
            del red_candidates[ident]
        dup_joined += 1

    return len(joined_into) + dup_joined


def owner_orders_list(
    conn: psycopg.Connection[DictRow],
    *,
    min_age_days: float = 0,
    limit: int = OWNER_ORDERS_MAX_LINES,
    include_all: bool = False,
    legacy_done: bool = False,
    as_of: datetime | None = None,
    owner_messages_dir: Path | None = None,
    scan_owner_messages: bool = True,
    standing_proofs: dict[str, list[datetime]] | None = None,
) -> dict[str, Any]:
    """Return a grouped Monitor preview or every unproven item in chronological order."""
    from psycopg import IsolationLevel

    from lu_machinery.api.opsec_scan import scan_text

    conn.isolation_level = IsolationLevel.REPEATABLE_READ
    conn.read_only = True
    if as_of is not None:
        now = as_of.astimezone(UTC)
    else:
        as_of_row = conn.execute("SELECT now() AS as_of").fetchone()
        if as_of_row is None:
            raise ValueError("clock query returned no row")
        now = as_of_row["as_of"]

    lead_lane, lead_recipient = _lead_lane_and_recipient()
    tracked = conn.execute(
        "SELECT id, alias, lane, kind, parent_id, statement, source_ref, owner, target_utc, "
        "done_when, status, created_utc, updated_utc "
        "FROM driver_state.item "
        "WHERE created_utc <= %s AND (lane = %s OR kind IN ('operator_order', 'decision', 'standing_order', 'owner_wait') "
        "OR source_ref LIKE '%%MSG-%%' OR statement LIKE '%%MSG-%%') "
        "ORDER BY created_utc ASC, id ASC",
        (now, lead_lane),
    ).fetchall()
    waiting = [
        {"id": row["id"], "since": _format_utc(row["created_utc"])}
        for row in tracked if row["kind"] == "owner_wait" and row["status"] not in {"done", "dropped"}
    ]
    # Re-check earlier closures against the same proof rule as new ones.
    items_rows = [
        row for row in tracked if row["status"] != "dropped" and (
            _owner_work(row, lead_lane) or (row["kind"] == "decision" and row["status"] != "done")
        )
    ]
    item_ids = [row["id"] for row in items_rows]
    links_by_item: dict[str, list[dict[str, Any]]] = {ident: [] for ident in item_ids}
    ev_by_item: dict[str, list[dict[str, Any]]] = {ident: [] for ident in item_ids}
    sc_by_item: dict[str, dict[str, Any]] = {}
    sr_by_item: dict[str, bool] = {}
    done_at_by_item: dict[str, datetime] = {}
    if item_ids:
        for row in conn.execute(
            "SELECT item_id, kind, ref FROM driver_state.link WHERE item_id = ANY(%s) ORDER BY added_utc ASC, ref ASC",
            (item_ids,),
        ).fetchall():
            links_by_item[row["item_id"]].append(row)
        for row in conn.execute(
            "SELECT item_id, claim, command, excerpt, excerpt_sha256, utc FROM driver_state.evidence "
            "WHERE item_id = ANY(%s) ORDER BY utc DESC",
            (item_ids,),
        ).fetchall():
            if as_of is not None and isinstance(row.get("utc"), datetime) and row["utc"] > now:
                continue
            ev_by_item[row["item_id"]].append(row)
        for row in conn.execute(
            "SELECT item_id, what, to_value, utc FROM driver_state.event "
            "WHERE item_id = ANY(%s) AND what IN (%s, %s, %s, %s) ORDER BY utc ASC, ctid ASC",
            (item_ids, STANDING_CHECK_EVENT, STANDING_RULE_EVENT, "status", "created"),
        ).fetchall():
            if as_of is not None and isinstance(row.get("utc"), datetime) and row["utc"] > now:
                continue
            what = row["what"]
            if what == STANDING_CHECK_EVENT:
                parsed = parse_standing_check_event(row)
                if parsed is not None:
                    sc_by_item[row["item_id"]] = parsed
            elif what == STANDING_RULE_EVENT:
                sr_by_item[row["item_id"]] = str(row.get("to_value") or "").strip().lower() == "true"
            elif what in {"status", "created"} and row.get("to_value") == "done" and isinstance(row.get("utc"), datetime):
                done_at_by_item[row["item_id"]] = row["utc"]

    msg_dir = _resolve_owner_messages_dir(owner_messages_dir) if scan_owner_messages else None
    active_verdicts: dict[str, dict[str, Any]] = {}
    if msg_dir is not None:
        all_verdicts = _load_owner_message_verdicts(conn, as_of=now if as_of is not None else None)
        active_verdicts = {mid: v for mid, v in all_verdicts.items() if v["verdict"] != "RETRACTED"}
    not_entered_entries, owner_messages_files = _scan_unentered_owner_messages(
        msg_dir, tracked, now, active_verdicts=active_verdicts
    )

    repo_maps = _fleet_repo_maps()
    public_keys = _public_repo_keys()
    age_buckets = ("<1d", "1-3d", "3-7d", "7-14d", "14-30d", ">=30d")
    by_kind = dict.fromkeys((kind for kind in KINDS if kind != "owner_wait"), 0)
    by_kind_and_age = {k: dict.fromkeys(age_buckets, 0) for k in by_kind}
    dispositions: dict[str, int] = {
        "red_standing_steps": 0,
        "proven_standing_steps": 0,
        "unproven_action_over_3d": 0,
        "recent_under_3d": 0,
        "proven_pending_close": 0,
        "standing_rules_apart": 0,
        "non_actionable_decisions": 0,
        "joined_duplicates_and_children": 0,
        "not_entered_owner_messages": 0,
        "finished_without_later_proof": 0,
    }

    red_candidates: dict[str, dict[str, Any]] = {}
    legacy_done_candidates: list[dict[str, Any]] = []
    for row in items_rows:
        ident = row["id"]
        kind = row["kind"]
        created_utc: datetime = row["created_utc"]
        age_hours = max(0.0, (now - created_utc).total_seconds() / 3600.0)
        age_days = age_hours / 24.0
        if row["status"] != "done":
            by_kind[kind] += 1
            by_kind_and_age[kind][_order_age_bucket(age_days)] += 1

        stmt = row["statement"] or ""
        dw = (row["done_when"] or "").strip()
        target_utc: datetime | None = row["target_utc"]
        overdue_target = target_utc is not None and target_utc < now
        ev_rows = ev_by_item[ident]
        qualifying = [ev for ev in ev_rows if qualifying_order_evidence(ev)]
        if row["status"] == "done" and qualifying:
            continue
        latest_ev_utc: datetime | None = qualifying[0]["utc"] if qualifying else (ev_rows[0]["utc"] if ev_rows else None)
        latest_qual_utc: datetime | None = qualifying[0]["utc"] if qualifying else None

        registered_sc = sc_by_item.get(ident)
        step_by_text = is_standing_step_text(stmt, dw)
        is_standing_step = registered_sc is not None or step_by_text
        if not _owner_work(row, lead_lane) and not is_standing_step and not decision_requires_action(stmt, dw):
            dispositions["non_actionable_decisions"] += 1
            continue

        if row["status"] == "done":
            done_at = done_at_by_item.get(ident)
            if done_at is not None and done_at < ORDER_PROOF_RULE_MERGED_UTC:
                dispositions["finished_without_later_proof"] += 1
                if legacy_done:
                    legacy_issues: list[str] = []
                    seen_legacy_issues: set[str] = set()
                    for link_row in links_by_item[ident]:
                        if link_row["kind"] == "issue":
                            for ref in _extract_qualified_issues(link_row["ref"], repo_maps):
                                if ref not in seen_legacy_issues:
                                    seen_legacy_issues.add(ref)
                                    legacy_issues.append(ref)
                    for source_text in (row.get("source_ref") or "", stmt, dw):
                        for ref in _extract_qualified_issues(source_text, repo_maps):
                            if ref not in seen_legacy_issues:
                                seen_legacy_issues.add(ref)
                                legacy_issues.append(ref)
                    legacy_done_candidates.append({
                        "id": ident,
                        "alias": None,
                        "kind": kind,
                        "category": "decision" if kind == "decision" else "order",
                        "lane": row["lane"],
                        "owner": row["owner"] or row["lane"],
                        "status": row["status"],
                        "parent_id": row.get("parent_id"),
                        "created_utc": _format_utc(created_utc),
                        "_created_dt": created_utc,
                        "age_days": round(age_days, 1),
                        "target_utc": _format_utc(target_utc) if target_utc is not None else None,
                        "overdue": overdue_target,
                        "summary": "",
                        "summary_withheld": True,
                        "issues": legacy_issues,
                        "issue_state": "linked" if legacy_issues else "missing",
                        "red_flags": [],
                        "missing": "finished before the later proof rule without qualifying proof",
                        "standing_check": None,
                        "proof": {
                            "evidence_count": len(ev_rows),
                            "qualifying_count": len(qualifying),
                            "last_evidence_at": _format_utc(latest_ev_utc) if latest_ev_utc is not None else None,
                        },
                        "joined_ids": [],
                        "cost_score": 0,
                        "_statement": "" if kind == "handoff_note" else stmt,
                        "_alias": row.get("alias"),
                    })
                continue

        issues: list[str] = []
        seen_issues: set[str] = set()
        for link_row in links_by_item[ident]:
            if link_row["kind"] == "issue":
                for ref in _extract_qualified_issues(link_row["ref"], repo_maps):
                    if ref not in seen_issues:
                        seen_issues.add(ref)
                        issues.append(ref)
        for source_text in (row.get("source_ref") or "", stmt, dw):
            for ref in _extract_qualified_issues(source_text, repo_maps):
                if ref not in seen_issues:
                    seen_issues.add(ref)
                    issues.append(ref)

        period_h = registered_sc["period_hours"] if registered_sc is not None else OWNER_ORDERS_DEFAULT_STANDING_PERIOD_HOURS
        # A first check still within its period is open, but not overdue.
        if latest_qual_utc is None and age_hours < period_h and not overdue_target:
            is_standing_step = False
        if is_standing_step:
            proof_age_h = (now - latest_qual_utc).total_seconds() / 3600.0 if latest_qual_utc is not None else None
            if proof_age_h is not None and proof_age_h < period_h:
                dispositions["proven_standing_steps"] += 1
                continue
            dispositions["red_standing_steps"] += 1
            if standing_proofs is not None:
                # Digest-only history, excluded from the list and Monitor payloads.
                standing_proofs[ident] = [ev["utc"] for ev in qualifying]
            red_flags: list[str] = []
            if registered_sc is None:
                red_flags.append("standing_check_unregistered")
            red_flags.append("standing_proof_missing" if proof_age_h is None else "standing_proof_stale")
            if overdue_target:
                red_flags.append("overdue_target")
            if row["status"] == "blocked":
                red_flags.append("blocked")
            sc_obj = (
                {
                    "check": registered_sc["check"],
                    "period_hours": period_h,
                    "last_proven_at": _format_utc(latest_qual_utc) if latest_qual_utc is not None else None,
                    "age_hours": round(proof_age_h, 1) if proof_age_h is not None else None,
                    "stale": True,
                }
                if registered_sc is not None
                else None
            )
            category = "standing_step"
            tier = 0
        elif row["status"] != "done" and sr_by_item.get(ident, False):
            dispositions["standing_rules_apart"] += 1
            continue
        elif qualifying:
            dispositions["proven_pending_close"] += 1
            continue
        elif age_days < min_age_days and not overdue_target:
            dispositions["recent_under_3d"] += 1
            continue
        else:
            overdue_age = age_days >= OWNER_ORDERS_OVERDUE_DAYS
            dispositions["unproven_action_over_3d" if overdue_age else "recent_under_3d"] += 1
            red_flags = ["unproven_over_3d"] if overdue_age else []
            if not issues:
                red_flags.append("missing_issue")
            if overdue_target:
                red_flags.append("overdue_target")
            if row["status"] == "blocked":
                red_flags.append("blocked")
            sc_obj = None
            category = "decision" if kind == "decision" else "order"
            tier = 2 if (overdue_target or row["status"] == "blocked") else 3

        if sc_obj and _contains_non_public_repo_ref(sc_obj["check"], public_keys, repo_maps):
            sc_obj["check"] = "check withheld"
        missing_text = _describe_missing(
            is_standing_step=is_standing_step,
            standing_check=sc_obj,
            issues=issues,
            overdue_target=overdue_target,
            status=row["status"],
            red_flags=red_flags,
        )
        red_candidates[ident] = {
            "id": ident,
            "alias": None,  # set below with the summary, for the listed orders only
            "kind": kind,
            "category": category,
            "lane": row["lane"],
            "owner": row["owner"] or row["lane"],
            "status": row["status"],
            "parent_id": row.get("parent_id"),
            "created_utc": _format_utc(created_utc),
            "_created_dt": created_utc,
            "age_days": round(age_days, 1),
            "target_utc": _format_utc(target_utc) if target_utc is not None else None,
            "overdue": overdue_target,
            "summary": "",
            "summary_withheld": True,
            "issues": issues,
            "issue_state": "linked" if issues else "missing",
            "red_flags": red_flags,
            "missing": missing_text,
            "standing_check": sc_obj,
            "proof": {
                "evidence_count": len(ev_rows),
                "qualifying_count": len(qualifying),
                "last_evidence_at": _format_utc(latest_ev_utc) if latest_ev_utc is not None else None,
            },
            "joined_ids": [],
            "_tier": tier,
            "_fingerprint": _order_fingerprint(stmt),
            "_statement": "" if kind == "handoff_note" else stmt,
            "_alias": row.get("alias"),
        }

    # Count unreviewed owner messages apart, never as open orders or ranked items.
    oldest_message = min(
        not_entered_entries,
        key=lambda item: (item["_created_dt"], item["id"]),
        default=None,
    )
    unproven_total = len(red_candidates)
    oldest = min(red_candidates.values(), key=lambda item: (item["_created_dt"], item["id"]), default=None)
    if not include_all:
        dispositions["joined_duplicates_and_children"] = _group_order_preview(red_candidates)

    ranked: list[dict[str, Any]] = []
    for entry in red_candidates.values():
        entry["joined_ids"] = sorted(dict.fromkeys(entry["joined_ids"]))
        cost_score = (
            (5 if entry["standing_check"] is not None else (3 if entry["category"] == "standing_step" else 0))
            + (3 if entry["category"] == "not_entered" else 0)
            + (3 if entry["overdue"] else 0)
            + (2 if entry["status"] == "blocked" else 0)
            + min(5, len(entry["joined_ids"]))
            + min(3, len(entry["issues"]))
            + (1 if entry["lane"] == lead_lane or entry["owner"] == lead_recipient else 0)
            + (1 if entry["age_days"] >= 30.0 else 0)  # not-a-parameter: monthly age tier
        )
        entry["cost_score"] = cost_score
        ranked.append(entry)

    if legacy_done:
        legacy_done_candidates.sort(key=lambda item: (item["_created_dt"], item["id"]))
        selected = legacy_done_candidates
        groups_total = len(ranked)
    else:
        if include_all:
            ranked.sort(key=lambda item: (item["_created_dt"], item["id"]))
        else:
            ranked.sort(key=lambda item: (item["_tier"], -item["cost_score"], item["_created_dt"], len(item["id"]), item["id"]))
        groups_total = len(ranked)
        selected = ranked if include_all else ranked[: max(0, limit)]
    for entry in selected:
        if "_statement" not in entry:  # a message that was not entered comes without its words
            continue
        alias = entry["_alias"]
        entry["summary"], entry["summary_withheld"] = sanitize_public_order_summary(
            entry["_statement"], item_id=entry["id"], alias=alias, public_keys=public_keys, repo_maps=repo_maps,
        )
        if alias and not (entry["summary_withheld"] or _QUOTE_MARKS.intersection(alias) or scan_text(alias)
                          or _contains_non_public_repo_ref(alias, public_keys, repo_maps)):
            entry["alias"] = alias
    cleaned_items = [
        {k: v for k, v in item.items() if not k.startswith("_") and k != "parent_id"}
        for item in selected
    ]
    counts = {
        "total_active": sum(by_kind.values()),
        "waiting": waiting,
        "oldest": {"id": oldest["id"], "since": oldest["created_utc"]} if oldest else None,
        "messages_not_looked_at": {
            "count": len(not_entered_entries),
            "oldest": {"id": oldest_message["id"], "since": oldest_message["created_utc"]} if oldest_message else None,
        },
        "by_kind": by_kind,
        "by_kind_and_age": by_kind_and_age,
        "dispositions": dispositions,
        "unproven_total": unproven_total,
        "groups_total": groups_total,
        "shown": len(cleaned_items),
        "overflow": 0 if legacy_done else max(0, groups_total - len(cleaned_items)),
        "owner_messages_files_scanned": owner_messages_files,
    }
    counts["owner_line"] = owner_orders_line(counts)
    return {
        "schema": OWNER_ORDERS_SCHEMA_VERSION,
        "as_of": _format_utc(now),
        "min_age_days": round(float(min_age_days), 2),
        "limit": limit,
        "counts": counts,
        "reduction_method": (
            "Entries finished before the later proof rule without qualifying proof, oldest first." if legacy_done else
            "All unproven orders, oldest first." if include_all else
            f"Top {limit} groups ranked by urgency, cost and age. Use --all for every order, oldest first."
        ),
        "items": cleaned_items,
    }


def owner_orders_line(counts: Mapping[str, Any]) -> str:
    """Name the oldest order, pending asks, and apart counts without quoting private text."""
    def describe(ref: Mapping[str, str]) -> str:
        return f"{ref['id']} since {ref['since'][:10]}"

    oldest = counts["oldest"]
    waits = ", ".join(describe(ref) for ref in counts["waiting"])
    unproven = counts["unproven_total"]
    parts = [
        f"{unproven} open order{'s' if unproven != 1 else ''}",
        f"oldest {describe(oldest) if oldest else 'none'}",
        f"waiting for your answer {waits or 'none'}",
    ]
    msgs = counts.get("messages_not_looked_at")
    if isinstance(msgs, Mapping):
        msg_count = int(msgs.get("count") or 0)
        msg_oldest = msgs.get("oldest")
        oldest_day = (
            msg_oldest["since"][:10]
            if isinstance(msg_oldest, Mapping) and isinstance(msg_oldest.get("since"), str)
            else "none"
        )
        parts.append(f"messages not looked at for orders: {msg_count}, oldest {oldest_day}")
    disp = counts.get("dispositions")
    if isinstance(disp, Mapping) and "finished_without_later_proof" in disp:
        parts.append(f"finished without the later proof: {int(disp['finished_without_later_proof'])}")
    return " · ".join(parts)


def _digest_overdue(item: Mapping[str, Any]) -> bool:
    return bool(item["overdue"] or item["category"] == "standing_step")


def _digest_changes(
    items: list[dict[str, Any]], since: datetime, standing_proofs: Mapping[str, list[datetime]],
) -> str:
    """Count current items that entered the list or crossed their first due date since the last snapshot."""
    new = newly_overdue = 0
    for item in items:
        created = timestamp(item["created_utc"])
        if item["category"] == "not_entered":
            created += timedelta(hours=OWNER_ORDERS_NOT_ENTERED_GRACE_HOURS)
        if created > since:
            new += 1
        if not _digest_overdue(item):
            continue
        was_proven = False
        if item["category"] == "standing_step":
            check = item["standing_check"] or {}
            proofs = standing_proofs.get(item["id"])
            if proofs is None:
                proof = item["proof"]
                proofs = [timestamp(proof["last_evidence_at"])] if proof["qualifying_count"] else []
            last_proof = next((when for when in proofs if when <= since), None)
            period = check.get("period_hours", OWNER_ORDERS_DEFAULT_STANDING_PERIOD_HOURS)
            if (last_proof or created) + timedelta(hours=period) <= since:
                continue
            # Fresh proof excluded the step from the previous list even with a past target.
            was_proven = last_proof is not None
        if not was_proven and item["overdue"] and timestamp(item["target_utc"]) < since:
            continue
        newly_overdue += 1
    return f"Since {_format_utc(since)[:16]}Z: {new} new, {newly_overdue} newly overdue."


def format_owner_orders_digest(
    report: Mapping[str, Any], *, slot: str | None = None, since: datetime | None = None,
    standing_proofs: Mapping[str, list[datetime]] | None = None,
) -> dict[str, Any]:
    """Summarize the full list once, with overdue items first and oldest first within each group."""
    from lu_machinery.api.opsec_scan import scan_text

    as_of = str(report.get("as_of") or _format_utc(datetime.now(UTC)))
    day = as_of[:10]
    if slot is None:
        hour = int(as_of[11:13]) if len(as_of) >= 13 and as_of[11:13].isdigit() else 0
        slot = "morning" if hour < 12 else "evening"  # not-a-parameter: UTC noon splits morning/evening
    counts = report["counts"]
    disp = counts["dispositions"]
    items = report["items"]
    unproven_total = counts["unproven_total"]
    if len(items) != unproven_total:
        raise ValueError("digest needs the complete ungrouped owner-orders list (--all)")
    overdue = sum(_digest_overdue(item) for item in items)
    waits = counts["waiting"]
    msgs = counts.get("messages_not_looked_at") if isinstance(counts.get("messages_not_looked_at"), Mapping) else {}
    msg_count = int(msgs.get("count") or 0) if msgs else int(disp.get("not_entered_owner_messages") or 0)
    msg_oldest = msgs.get("oldest") if msgs else None
    oldest_msg_day = (
        msg_oldest["since"][:10]
        if isinstance(msg_oldest, Mapping) and isinstance(msg_oldest.get("since"), str)
        else "none"
    )
    legacy_done = int(disp.get("finished_without_later_proof") or 0)
    prefix = f"Owner orders {day} {slot}: {unproven_total} unproven, {overdue} overdue"
    awaiting = f"{len(waits)} awaiting answers"
    headline = (
        f"{prefix} ({disp['red_standing_steps']} checks), {awaiting} · "
        f"messages not looked at for orders: {msg_count}, oldest {oldest_msg_day} · "
        f"finished without the later proof: {legacy_done}"
    )
    lines = []
    if slot == "morning":
        # Preserve the oldest reminder, but bound the list of unanswered questions too.
        reminder = owner_orders_line({**counts, "waiting": waits[:3]})
        lines.append(f"For the owner — {reminder}" + (" …" if len(waits) > 3 else ""))
    lines.append(headline)
    lines.append(_digest_changes(items, since, standing_proofs or {}) if since else "First digest — no previous snapshot.")
    ranked = sorted(items, key=lambda item: (not _digest_overdue(item), timestamp(item["created_utc"]), item["id"]))
    public_keys = _public_repo_keys() or set()
    row_limit = OWNER_ORDERS_MAX_LINES - len(lines) - 1  # Reserve the full-list command.
    for idx, item in enumerate(ranked[:row_limit], start=1):
        issues = item["issues"]
        issue = next((ref for ref in issues if ref.partition("#")[0] in public_keys), "")
        label = issue or ("private issue" if issues else item["category"].replace("_", " "))
        summary = item["summary"]
        if item["summary_withheld"] or _QUOTE_MARKS.intersection(summary) or scan_text(summary):
            summary = "Details withheld"
        flags = ", ".join(flag.replace("_", " ") for flag in item["red_flags"] if flag != "unproven_over_3d")
        line = f"{idx}. {item['id']} {item['created_utc'][:10]} {summary} [{label}{', ' + flags if flags else ''}]"
        lines.append(" ".join(line.splitlines()))

    lines.append("Full list: lu-driver-state owner-orders list --all --json")
    fleet_body = "\n".join(lines)
    return {
        "day": day,
        "slot": slot,
        "idempotency_key": f"owner-orders-digest-{day}",
        "source_key": f"owner-orders-digest:{day}",
        "journal_type": "escalation" if unproven_total > 0 else "note",
        "headline": headline,
        "journal_headline": f"{prefix}, {awaiting}",
        "fleet_body": fleet_body,
        "messages": [fleet_body],
        "journal_body": fleet_body[:2000],
    }


def owner_orders_digest(
    conn: psycopg.Connection[DictRow],
    *,
    publish: bool = False,
    sender: str | None = None,
    slot: str | None = None,
    min_age_days: float = 0,
    limit: int = OWNER_ORDERS_MAX_LINES,
) -> dict[str, Any]:
    """Publish at most once per UTC day, including days with a legacy slot entry."""
    resolved_sender = sender if sender is not None else _default_digest_sender()
    if not resolved_sender or not resolved_sender.strip() or any(not ch.isprintable() for ch in resolved_sender):
        raise ValueError("--sender must be a non-empty printable seat name")
    standing_proofs: dict[str, list[datetime]] = {}
    report = owner_orders_list(
        conn, min_age_days=min_age_days, limit=limit, include_all=True, standing_proofs=standing_proofs,
    )
    previous = conn.execute(
        "SELECT id, occurred_at FROM driver_state.journal_entries "
        "WHERE project = 'fleet' AND source_key LIKE 'owner-orders-digest:%' "
        "ORDER BY occurred_at DESC, id DESC LIMIT 1"
    ).fetchone()
    since = previous["occurred_at"].astimezone(UTC) if previous else None
    digest = format_owner_orders_digest(report, slot=slot, since=since, standing_proofs=standing_proofs)
    result: dict[str, Any] = {
        "schema": "owner_orders_digest.v1",
        "published": False,
        "as_of": report["as_of"],
        "counts": report["counts"],
        "digest": digest,
    }
    if not publish:
        return result
    if previous and since and since.date() == timestamp(report["as_of"]).date():
        result["journal_id"] = previous["id"]
        return result

    journal_args = argparse.Namespace(
        occurred_at=timestamp(report["as_of"]),
        project="fleet",
        type=digest["journal_type"],
        headline=digest["journal_headline"],
        body=digest["journal_body"],
        link=[],
        author_seat=resolved_sender,
        source_key=digest["source_key"],
        source_item=None,
        corrects=None,
    )
    _validate_journal_text(journal_args)

    # Fleet's daily key also covers overlapping runs. A failed send must not consume the day.
    lead_lane, lead_recipient = _lead_lane_and_recipient()
    cmd = [
        sys.executable,
        "-I",
        "-m",
        "lu_machinery.fleet_comms",
        "channel",
        "publish",
        lead_lane,
        "-",
        f"--sender={resolved_sender}",
        "--recipient",
        lead_recipient,
        "--kind",
        "report",
        "--idempotency-key",
        digest["idempotency_key"],
    ]
    try:
        completed = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            cmd,
            input=digest["fleet_body"].encode("utf-8"),
            capture_output=True,
            timeout=60,  # not-a-parameter: CLI egress safety cap
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ValueError("fleet_comms publish timed out") from None
    # Fleet may have accepted the day's first body before an interrupted journal write.
    recovered = (
        completed.returncode == 3
        and completed.stderr.strip() == b"idempotency_key_reused_with_different_payload"
    )
    if completed.returncode != 0 and not recovered:
        raise ValueError(f"fleet_comms publish failed with exit code {completed.returncode}")

    if recovered:
        # The conflict proves delivery, but gives neither its body nor its snapshot time.
        # Use the earliest possible cutoff so the next digest cannot miss intervening work.
        journal_args.occurred_at = timestamp(f"{digest['day']}T00:00:00Z")
        journal_args.headline = f"Owner orders {digest['day']}: earlier delivery recovered"
        journal_args.body = "Fleet already accepted a different digest. Snapshot time unknown, using UTC day start."
        result["recovered"] = True
    with connect() as write_conn:
        journal_id = add_journal(write_conn, journal_args)

    result["published"] = not recovered
    result["journal_id"] = journal_id
    return result


def _normalize_apply_item_id(raw: str) -> str:
    """Normalize short numeric C-<n> IDs to the 4-digit tracker ID shape while leaving aliases intact."""
    cleaned = raw.strip()
    match = _SHORT_ITEM_ID_RE.fullmatch(cleaned)
    if match is not None:
        digits = match.group(1)
        return f"C-{int(digits):04d}" if len(digits) < 4 else f"C-{digits}"
    return cleaned


def _normalize_apply_issue_ref(raw: str, repo_maps: tuple[set[str], dict[str, str]]) -> str:
    """Validate and normalize KEY#N, owner/repo#N, or GitHub issue URL to key#N."""
    cleaned = raw.strip()
    keys, slug_to_key = repo_maps
    url_match = _GITHUB_ISSUE_URL_RE.fullmatch(cleaned)
    if url_match is not None:
        mapped = slug_to_key.get(url_match.group(1).lower())
        if mapped is not None:
            return f"{mapped}#{url_match.group(2)}"
    slug_match = _REPO_SLUG_ISSUE_RE.fullmatch(cleaned)
    if slug_match is not None:
        mapped = slug_to_key.get(slug_match.group(1).lower())
        if mapped is not None:
            return f"{mapped}#{slug_match.group(2)}"
    key_match = _REPO_KEY_ISSUE_RE.fullmatch(cleaned)
    if key_match is not None and key_match.group(1) in keys:
        return f"{key_match.group(1)}#{key_match.group(2)}"
    raise ValueError("issue must be KEY#N, owner/repo#N, or a GitHub issue URL for an installed fleet repository")


def _validate_apply_text(value: str, label: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{label} must not be blank")
    if any(not ch.isprintable() or unicodedata.category(ch) in _LINK_DISALLOWED_UNICODE_CATS for ch in cleaned):
        raise ValueError(f"{label} must be one line of printable text")
    return cleaned


def _validate_apply_operator_ref(operator_ref: str | None) -> str:
    if not isinstance(operator_ref, str):
        raise ValueError("--operator-ref is required when closing entries or marking messages NO_ORDER (REPLACED, DOUBLE, PAST, NO_ORDER)")
    cleaned = _validate_apply_text(operator_ref, "--operator-ref")
    if cleaned.lower() in _ORDER_PLACEHOLDER_EXCERPTS or len(cleaned) < 3:
        raise ValueError("--operator-ref must be a real operator reference, e.g. 'OO-123' or 'yes of 2026-12-28 16:09Z'")
    return cleaned


def _resolve_apply_ref(
    raw_ref: str,
    by_id: Mapping[str, dict[str, Any]],
    by_alias: Mapping[str, dict[str, Any]],
) -> dict[str, Any] | None:
    norm = _normalize_apply_item_id(raw_ref)
    if norm in by_id:
        return by_id[norm]
    if raw_ref in by_id:
        return by_id[raw_ref]
    if raw_ref in by_alias:
        return by_alias[raw_ref]
    if norm in by_alias:
        return by_alias[norm]
    return None


def _safe_error_label(line_no: int, raw_id: str) -> str:
    norm = _normalize_apply_item_id(raw_id)
    if re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", norm):
        return f"line {line_no} ({norm})"
    return f"line {line_no}"


def owner_orders_apply(
    conn: psycopg.Connection[DictRow],
    file_path: Path,
    *,
    apply: bool = False,
    operator_ref: str | None = None,
    owner_messages_dir: Path | None = None,
) -> dict[str, Any]:
    """Validate and optionally apply a TSV batch of order and message verdicts in one transaction."""
    if file_path.is_symlink() or not file_path.is_file():
        raise ValueError("apply file does not exist or is not a regular file")
    try:
        raw_lines = file_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise ValueError("apply file could not be read as UTF-8") from exc

    repo_maps = _fleet_repo_maps()
    errors: list[str] = []
    parsed_rows: list[dict[str, Any]] = []
    saw_data = False
    for line_no, raw_line in enumerate(raw_lines, start=1):
        if not raw_line.strip():
            continue
        cols = raw_line.split("\t")
        if not saw_data and len(cols) >= 2 and cols[0].strip().lower() == "id" and cols[1].strip().lower() == "verdict":
            saw_data = True
            continue
        saw_data = True
        if not 3 <= len(cols) <= 5:
            errors.append(f"line {line_no}: expected 3 to 5 tab-separated columns, got {len(cols)}")
            continue
        padded = [*cols, "", ""]
        raw_id, raw_verdict, raw_reason, raw_repl, raw_issue = (c.strip() for c in padded[:5])
        if not raw_id:
            errors.append(f"line {line_no}: missing item id")
            continue
        if any(not ch.isprintable() or unicodedata.category(ch) in _LINK_DISALLOWED_UNICODE_CATS for ch in raw_id):
            errors.append(f"line {line_no}: invalid characters in item id")
            continue
        is_message = bool(_OWNER_MSG_ID_RE.fullmatch(raw_id))
        norm_id = raw_id if is_message else _normalize_apply_item_id(raw_id)
        label = _safe_error_label(line_no, raw_id)
        if is_message:
            if raw_verdict not in OWNER_ORDERS_MESSAGE_VERDICTS:
                errors.append(
                    f"{label}: invalid verdict for message id "
                    f"(expected one of {', '.join(sorted(OWNER_ORDERS_MESSAGE_VERDICTS))})"
                )
                continue
        elif raw_verdict not in OWNER_ORDERS_ITEM_VERDICTS:
            errors.append(
                f"{label}: invalid verdict (expected one of {', '.join(sorted(OWNER_ORDERS_ITEM_VERDICTS))})"
            )
            continue
        if not raw_reason:
            errors.append(f"{label}: missing reason")
            continue
        if any(not ch.isprintable() or unicodedata.category(ch) in _LINK_DISALLOWED_UNICODE_CATS for ch in raw_reason):
            errors.append(f"{label}: reason must be printable single-line text")
            continue
        if is_message and raw_reason.lower() in _ORDER_PLACEHOLDER_EXCERPTS:
            errors.append(f"{label}: reason must explain why the message got {raw_verdict}")
            continue
        if is_message:
            if raw_verdict == "ENTERED":
                if not raw_repl:
                    errors.append(f"{label}: ENTERED requires an existing tracker entry id in column 4")
                    continue
                if any(not ch.isprintable() or unicodedata.category(ch) in _LINK_DISALLOWED_UNICODE_CATS for ch in raw_repl):
                    errors.append(f"{label}: invalid characters in entry id")
                    continue
            elif raw_repl:
                errors.append(f"{label}: entry id is only allowed for ENTERED")
                continue
            if raw_issue:
                errors.append(f"{label}: issue column is not used for message verdicts")
                continue
            norm_issue = None
        else:
            if raw_repl:
                if raw_verdict not in {"REPLACED", "DOUBLE"}:
                    errors.append(f"{label}: replacement id is only allowed for REPLACED or DOUBLE")
                    continue
                if any(not ch.isprintable() or unicodedata.category(ch) in _LINK_DISALLOWED_UNICODE_CATS for ch in raw_repl):
                    errors.append(f"{label}: invalid characters in replacement id")
                    continue
            norm_issue = None
            if raw_issue:
                try:
                    norm_issue = _normalize_apply_issue_ref(raw_issue, repo_maps)
                except ValueError as exc:
                    errors.append(f"{label}: {exc}")
                    continue
            elif raw_verdict == "OPEN":
                errors.append(f"{label}: OPEN requires an issue")
                continue
        parsed_rows.append({
            "line_no": line_no,
            "is_message": is_message,
            "raw_id": raw_id,
            "norm_id": norm_id,
            "verdict": raw_verdict,
            "reason": raw_reason,
            "raw_repl": raw_repl,
            "norm_repl": _normalize_apply_item_id(raw_repl) if raw_repl else None,
            "issue": norm_issue,
        })

    if not parsed_rows and not errors:
        raise ValueError("apply file contains no entries")

    needs_operator_ref = any(r["verdict"] in OWNER_ORDERS_CLOSE_VERDICTS for r in parsed_rows)
    valid_operator_ref: str | None = None
    if needs_operator_ref or operator_ref is not None:
        try:
            valid_operator_ref = _validate_apply_operator_ref(operator_ref)
        except ValueError as exc:
            errors.append(str(exc))

    has_msg_rows = any(r["is_message"] for r in parsed_rows)
    messages_by_id: dict[str, dict[str, Any]] = {}
    active_verdicts: dict[str, dict[str, Any]] = {}
    if has_msg_rows:
        if apply:
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('driver_state.owner_message_verdicts'), 0)")
        msg_dir = _resolve_owner_messages_dir(owner_messages_dir)
        scanned_messages, _ = _read_owner_messages(msg_dir, now=None)
        messages_by_id = {m["id"]: m for m in scanned_messages}
        all_verdicts = _load_owner_message_verdicts(conn)
        active_verdicts = {mid: v for mid, v in all_verdicts.items() if v["verdict"] != "RETRACTED"}

    # Resolve all referenced tracker IDs in one batch query (locking target rows when applying).
    lookup_tokens = sorted({
        tok
        for r in parsed_rows
        for tok in (
            (r["raw_repl"], r["norm_repl"])
            if r["is_message"]
            else (r["raw_id"], r["norm_id"], r["raw_repl"], r["norm_repl"])
        )
        if tok
    })
    by_id: dict[str, dict[str, Any]] = {}
    by_alias: dict[str, dict[str, Any]] = {}
    if lookup_tokens:
        query = (
            "SELECT id, alias, kind, status FROM driver_state.item "
            "WHERE id = ANY(%s) OR alias = ANY(%s) ORDER BY id FOR UPDATE"
            if apply
            else "SELECT id, alias, kind, status FROM driver_state.item "
            "WHERE id = ANY(%s) OR alias = ANY(%s) ORDER BY id"
        )
        db_rows = conn.execute(query, (lookup_tokens, lookup_tokens)).fetchall()
        for row in db_rows:
            by_id[row["id"]] = row
            if row.get("alias"):
                by_alias[row["alias"]] = row

    resolved_targets: list[str] = []
    seen_ids: set[str] = set()
    seen_msg_ids: set[str] = set()
    plan_rows: list[dict[str, Any]] = []
    for row in parsed_rows:
        label = _safe_error_label(row["line_no"], row["raw_id"])
        if row["is_message"]:
            msg_id = cast(str, row["norm_id"])
            if msg_id in seen_msg_ids:
                errors.append(f"line {row['line_no']} ({msg_id}): duplicate message id in file")
                continue
            seen_msg_ids.add(msg_id)
            msg_info = messages_by_id.get(msg_id)
            if msg_info is None:
                errors.append(f"{label}: unknown message id")
                continue
            resolved_entry: str | None = None
            if row["verdict"] == "ENTERED":
                entry_item = _resolve_apply_ref(row["raw_repl"], by_id, by_alias)
                if entry_item is None:
                    entry_label = row["norm_repl"] if re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", row["norm_repl"] or "") else ""
                    errors.append(
                        f"line {row['line_no']} ({msg_id}): unknown entry id"
                        + (f" {entry_label}" if entry_label else "")
                    )
                    continue
                if entry_item.get("alias") == OWNER_MESSAGE_VERDICTS_ALIAS:
                    errors.append(f"line {row['line_no']} ({msg_id}): cannot link to internal verdict anchor")
                    continue
                resolved_entry = cast(str, entry_item["id"])
            plan_rows.append({
                **row,
                "resolved_id": msg_id,
                "resolved_entry": resolved_entry,
                "text_sha256": msg_info["text_sha256"],
            })
            continue

        item = _resolve_apply_ref(row["raw_id"], by_id, by_alias)
        if item is None:
            errors.append(f"{label}: unknown item id")
            continue
        ident = cast(str, item["id"])
        if ident in seen_ids:
            errors.append(f"line {row['line_no']} ({ident}): duplicate item id in file")
            continue
        seen_ids.add(ident)
        if item.get("alias") == OWNER_MESSAGE_VERDICTS_ALIAS:
            errors.append(f"line {row['line_no']} ({ident}): internal verdict anchor cannot be modified by owner-orders apply")
            continue
        if item["kind"] == "owner_wait":
            errors.append(f"line {row['line_no']} ({ident}): owner_wait items cannot be modified by owner-orders apply")
            continue
        resolved_repl: str | None = None
        if row["raw_repl"]:
            repl_item = _resolve_apply_ref(row["raw_repl"], by_id, by_alias)
            if repl_item is None:
                repl_label = row["norm_repl"] if re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", row["norm_repl"] or "") else ""
                errors.append(
                    f"line {row['line_no']} ({ident}): unknown replacement id"
                    + (f" {repl_label}" if repl_label else "")
                )
                continue
            if repl_item.get("alias") == OWNER_MESSAGE_VERDICTS_ALIAS:
                errors.append(f"line {row['line_no']} ({ident}): cannot replace with internal verdict anchor")
                continue
            resolved_repl = cast(str, repl_item["id"])
            if resolved_repl == ident:
                errors.append(f"line {row['line_no']} ({ident}): item cannot replace itself")
                continue
        resolved_targets.append(ident)
        plan_rows.append({
            **row,
            "resolved_id": ident,
            "current_status": item["status"],
            "current_kind": item["kind"],
            "resolved_repl": resolved_repl,
        })

    if errors:
        raise ValueError(f"owner-orders apply refused ({len(errors)} error{'s' if len(errors) != 1 else ''}): " + "; ".join(errors))

    # Inspect current standing_rule flags and linked issues so trial and apply report exact changes.
    sr_active: dict[str, bool] = {}
    existing_issues: dict[str, set[str]] = {ident: set() for ident in resolved_targets}
    if resolved_targets:
        for ev in conn.execute(
            "SELECT item_id, what, to_value, utc FROM driver_state.event "
            "WHERE item_id = ANY(%s) AND what IN (%s) ORDER BY utc ASC, ctid ASC",
            (resolved_targets, STANDING_RULE_EVENT),
        ).fetchall():
            sr_active[ev["item_id"]] = str(ev.get("to_value") or "").strip().lower() == "true"
        for link in conn.execute(
            "SELECT item_id, kind, ref FROM driver_state.link WHERE item_id = ANY(%s) ORDER BY added_utc ASC, ref ASC",
            (resolved_targets,),
        ).fetchall():
            if link["kind"] == "issue":
                existing_issues[link["item_id"]].add(link["ref"])

    entries_out: list[dict[str, Any]] = []
    counts_by_verdict: dict[str, int] = dict.fromkeys(sorted(OWNER_ORDERS_APPLY_VERDICTS), 0)
    changed_count = 0
    anchor_id: str | None = None

    for plan in plan_rows:
        ident = plan["resolved_id"]
        verdict = plan["verdict"]
        reason = plan["reason"]
        counts_by_verdict[verdict] += 1

        if plan["is_message"]:
            entry_id = plan["resolved_entry"]
            text_sha256 = plan["text_sha256"]
            current = active_verdicts.get(ident)
            if current is None:
                cur_msg_status = "not_entered"
            elif current["text_sha256"] != text_sha256:
                cur_msg_status = "text_changed"
            else:
                cur_msg_status = "no_order" if current["verdict"] == "NO_ORDER" else "entered"
            new_msg_status = "no_order" if verdict == "NO_ORDER" else "entered"
            will_change = not (
                current is not None
                and current["verdict"] == verdict
                and current["entry_id"] == entry_id
                and current["text_sha256"] == text_sha256
            )
            if apply and will_change:
                if verdict == "NO_ORDER":
                    if valid_operator_ref is None:
                        raise ValueError("--operator-ref is required when marking messages NO_ORDER")
                    if anchor_id is None:
                        anchor_id = _ensure_owner_message_verdicts_anchor(conn)
                    target_item_id = anchor_id
                else:
                    if entry_id is None:
                        raise ValueError("ENTERED requires an existing tracker entry id")
                    target_item_id = entry_id
                payload = json.dumps(
                    {
                        "entry_id": entry_id,
                        "message_id": ident,
                        "operator_ref": valid_operator_ref,
                        "text_sha256": text_sha256,
                        "verdict": verdict,
                    },
                    sort_keys=True,
                )
                record_event(conn, target_item_id, OWNER_MESSAGE_VERDICT_EVENT, reason, payload)
            if will_change:
                changed_count += 1
            entries_out.append({
                "line": plan["line_no"],
                "id": ident,
                "verdict": verdict,
                "current_status": cur_msg_status,
                "current_kind": "owner_message",
                "new_status": new_msg_status,
                "new_kind": "owner_message",
                "entry_id": entry_id,
                "text_sha256": text_sha256,
                "changed": will_change,
            })
            continue

        cur_status = plan["current_status"]
        cur_kind = plan["current_kind"]
        repl_id = plan["resolved_repl"]
        issue = plan["issue"]
        is_sr = sr_active.get(ident, False)
        has_issue = issue is not None and issue in existing_issues[ident]

        new_status = cur_status
        new_kind = cur_kind
        will_change = False

        if verdict == "HOLDS":
            new_kind = "standing_order"
            new_status = "open"
            will_change = (
                cur_kind != "standing_order"
                or not is_sr
                or cur_status != "open"
                or (issue is not None and not has_issue)
            )
            if apply and will_change:
                holds_reason = f"owner-orders apply HOLDS: {reason}"
                if cur_status != "open":
                    change_status(conn, ident, "open", holds_reason)
                if cur_kind != "standing_order":
                    conn.execute("SELECT set_config('driver_state.reason', %s, true)", (holds_reason,))
                    conn.execute("UPDATE driver_state.item SET kind='standing_order' WHERE id=%s", (ident,))
                if not is_sr:
                    record_event(conn, ident, STANDING_RULE_EVENT, holds_reason, "true")
                if issue is not None and not has_issue:
                    inserted = conn.execute(
                        "INSERT INTO driver_state.link (item_id,kind,ref) VALUES (%s,'issue',%s) "
                        "ON CONFLICT DO NOTHING RETURNING item_id",
                        (ident, issue),
                    ).fetchone()
                    if inserted:
                        record_event(conn, ident, "link", "", f"issue:{issue}")
        elif verdict == "OPEN":
            if issue is None:
                raise ValueError("OPEN requires an issue")
            if cur_status in {"done", "dropped"}:
                new_status = "open"
            will_change = cur_status in {"done", "dropped"} or is_sr or not has_issue
            if apply and will_change:
                open_reason = f"owner-orders apply OPEN ({issue}): {reason}"
                if cur_status in {"done", "dropped"}:
                    change_status(conn, ident, "open", open_reason)
                elif is_sr:
                    record_event(conn, ident, STANDING_RULE_EVENT, open_reason, "false")
                if not has_issue:
                    inserted = conn.execute(
                        "INSERT INTO driver_state.link (item_id,kind,ref) VALUES (%s,'issue',%s) "
                        "ON CONFLICT DO NOTHING RETURNING item_id",
                        (ident, issue),
                    ).fetchone()
                    if inserted:
                        record_event(conn, ident, "link", "", f"issue:{issue}")
                record_event(conn, ident, "note", open_reason)
        elif verdict in OWNER_ORDERS_CLOSE_VERDICTS:
            if valid_operator_ref is None:
                raise ValueError("--operator-ref is required when closing entries")
            new_status = "dropped"
            will_change = cur_status != "dropped" or (issue is not None and not has_issue)
            if apply and will_change:
                repl_part = f" by {repl_id}" if repl_id else ""
                close_reason = f"owner-orders apply {verdict}{repl_part}: {reason} (operator ref: {valid_operator_ref})"
                if issue is not None and not has_issue:
                    inserted = conn.execute(
                        "INSERT INTO driver_state.link (item_id,kind,ref) VALUES (%s,'issue',%s) "
                        "ON CONFLICT DO NOTHING RETURNING item_id",
                        (ident, issue),
                    ).fetchone()
                    if inserted:
                        record_event(conn, ident, "link", "", f"issue:{issue}")
                if cur_status != "dropped":
                    change_status(conn, ident, "dropped", close_reason)
        else:
            # UNKNOWN changes nothing.
            will_change = False

        if will_change:
            changed_count += 1
        entries_out.append({
            "line": plan["line_no"],
            "id": ident,
            "verdict": verdict,
            "current_status": cur_status,
            "current_kind": cur_kind,
            "new_status": new_status,
            "new_kind": new_kind,
            "replacement_id": repl_id,
            "issue": issue,
            "changed": will_change,
        })

    return {
        "schema": OWNER_ORDERS_APPLY_SCHEMA_VERSION,
        "mode": "apply" if apply else "trial",
        "applied": bool(apply),
        "file": file_path.name,
        "operator_ref": valid_operator_ref,
        "total": len(entries_out),
        "counts": counts_by_verdict,
        "changed": changed_count,
        "unchanged": len(entries_out) - changed_count,
        "entries": entries_out,
    }


def owner_orders_messages(
    conn: psycopg.Connection[DictRow],
    *,
    as_of: datetime | None = None,
    owner_messages_dir: Path | None = None,
) -> dict[str, Any]:
    """List unreviewed owner message IDs and metadata without ever printing message text."""
    from psycopg import IsolationLevel

    conn.isolation_level = IsolationLevel.REPEATABLE_READ
    conn.read_only = True
    if as_of is not None:
        now = as_of.astimezone(UTC)
    else:
        as_of_row = conn.execute("SELECT now() AS as_of").fetchone()
        if as_of_row is None:
            raise ValueError("clock query returned no row")
        now = as_of_row["as_of"]

    lead_lane, _ = _lead_lane_and_recipient()
    tracked = conn.execute(
        "SELECT id, alias, lane, kind, parent_id, statement, source_ref, owner, target_utc, "
        "done_when, status, created_utc, updated_utc "
        "FROM driver_state.item "
        "WHERE created_utc <= %s AND (lane = %s OR kind IN ('operator_order', 'decision', 'standing_order', 'owner_wait') "
        "OR source_ref LIKE '%%MSG-%%' OR statement LIKE '%%MSG-%%') "
        "ORDER BY created_utc ASC, id ASC",
        (now, lead_lane),
    ).fetchall()
    msg_dir = _resolve_owner_messages_dir(owner_messages_dir)
    active_verdicts: dict[str, dict[str, Any]] = {}
    if msg_dir is not None:
        all_verdicts = _load_owner_message_verdicts(conn, as_of=now if as_of is not None else None)
        active_verdicts = {mid: v for mid, v in all_verdicts.items() if v["verdict"] != "RETRACTED"}
    unmatched, files_scanned = _scan_unentered_owner_messages(msg_dir, tracked, now, active_verdicts=active_verdicts)
    unmatched.sort(key=lambda item: (item["_created_dt"], item["id"]))
    messages_out = [
        {
            "id": item["id"],
            "created_utc": item["created_utc"],
            "age_days": item["age_days"],
            "red_flags": list(item["red_flags"]),
            "text_sha256": item["_text_sha256"],
        }
        for item in unmatched
    ]
    return {
        "schema": OWNER_MESSAGES_SCHEMA_VERSION,
        "as_of": _format_utc(now),
        "total": len(messages_out),
        "files_scanned": files_scanned,
        "messages": messages_out,
    }


def owner_orders_verdicts(
    conn: psycopg.Connection[DictRow],
    *,
    include_all: bool = False,
    as_of: datetime | None = None,
    owner_messages_dir: Path | None = None,
) -> dict[str, Any]:
    """List recorded owner-message verdicts and their checksum status without printing message text."""
    from psycopg import IsolationLevel

    conn.isolation_level = IsolationLevel.REPEATABLE_READ
    conn.read_only = True
    if as_of is not None:
        now = as_of.astimezone(UTC)
    else:
        as_of_row = conn.execute("SELECT now() AS as_of").fetchone()
        if as_of_row is None:
            raise ValueError("clock query returned no row")
        now = as_of_row["as_of"]

    latest = _load_owner_message_verdicts(conn, as_of=now if as_of is not None else None)
    msg_dir = _resolve_owner_messages_dir(owner_messages_dir)
    messages_by_id: dict[str, dict[str, Any]] = {}
    if msg_dir is not None:
        scanned, _ = _read_owner_messages(msg_dir, now=now if as_of is not None else None)
        messages_by_id = {m["id"]: m for m in scanned}

    verdicts_out: list[dict[str, Any]] = []
    for msg_id in sorted(latest):
        entry = latest[msg_id]
        if not include_all and entry["verdict"] == "RETRACTED":
            continue
        if entry["verdict"] == "RETRACTED":
            state = "retracted"
        elif msg_dir is None:
            state = "unchecked"
        elif msg_id not in messages_by_id:
            state = "message_missing"
        elif messages_by_id[msg_id]["text_sha256"] != entry["text_sha256"]:
            state = "text_changed"
        else:
            state = "active"
        utc_val = entry.get("utc")
        verdicts_out.append({
            "message_id": msg_id,
            "verdict": entry["verdict"],
            "entry_id": entry["entry_id"],
            "reason": entry["reason"],
            "operator_ref": entry["operator_ref"],
            "actor": entry["actor"],
            "recorded_utc": _format_utc(utc_val) if isinstance(utc_val, datetime) else None,
            "text_sha256": entry["text_sha256"],
            "state": state,
        })
    return {
        "schema": OWNER_MESSAGE_VERDICTS_SCHEMA_VERSION,
        "as_of": _format_utc(now),
        "total": len(verdicts_out),
        "verdicts": verdicts_out,
    }


def owner_orders_retract_verdict(
    conn: psycopg.Connection[DictRow],
    message_id: str,
    reason: str,
) -> dict[str, Any]:
    """Take back the active verdict for one owner message so it counts again."""
    cleaned_id = message_id.strip()
    if _OWNER_MSG_ID_RE.fullmatch(cleaned_id) is None:
        raise ValueError("message id must match MSG-YYYYMMDD-HHMM (with optional -N suffix)")
    cleaned_reason = _validate_apply_text(reason, "--reason")
    conn.execute("SELECT pg_advisory_xact_lock(hashtext('driver_state.owner_message_verdicts'), 0)")
    latest = _load_owner_message_verdicts(conn)
    current = latest.get(cleaned_id)
    if current is None or current["verdict"] == "RETRACTED":
        raise ValueError(f"no active verdict recorded for {cleaned_id}")
    target_item_id = cast(str, current["item_id"])
    payload = json.dumps(
        {
            "entry_id": None,
            "message_id": cleaned_id,
            "verdict": "RETRACTED",
        },
        sort_keys=True,
    )
    record_event(conn, target_item_id, OWNER_MESSAGE_VERDICT_EVENT, cleaned_reason, payload)
    return {
        "schema": OWNER_MESSAGE_VERDICT_RETRACT_SCHEMA_VERSION,
        "message_id": cleaned_id,
        "previous_verdict": current["verdict"],
        "previous_entry_id": current["entry_id"],
        "retracted": True,
    }


def owner_orders_parser(subs: argparse._SubParsersAction) -> None:
    group = subs.add_parser(
        "owner-orders",
        help="List unproven owner orders/decisions, register standing checks, and publish daily digests.",
    )
    commands = group.add_subparsers(dest="owner_orders_verb", required=True)

    def epilog(example: str, outputs: str) -> str:
        return (
            f"Example:\n  .venv/bin/python -m lu_machinery.control_plane.driver_tracker owner-orders {example}\n\n"
            f"Outputs: {outputs}\n"
            "Exit codes: 0 success, 2 invalid or refused input, 3 database operation failed.\n"
            "Related: GET /api/state/owner-orders/v1 reads owner-orders list --json."
        )

    listing = commands.add_parser(
        "list",
        description="Rank unproven orders for Monitor. Use --all to see the full list oldest first.",
        epilog=epilog("list --json", "Print one owner_orders.v1 JSON object to stdout."),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    listing.add_argument("--json", action="store_true", required=True, help="Emit owner_orders.v1 JSON")
    listing.add_argument(
        "--min-age-days",
        type=float,
        default=0,
        help="Filter out newer orders by age in days (default 0, e.g. 3)",
    )
    listing.add_argument(
        "--limit",
        type=int,
        default=OWNER_ORDERS_MAX_LINES,
        help=f"Maximum ranked items to return (default {OWNER_ORDERS_MAX_LINES})",
    )
    listing.add_argument("--all", action="store_true", help="Return every unproven item separately, oldest first")
    listing.add_argument(
        "--legacy-done",
        action="store_true",
        help="Return entries finished before the later proof rule without qualifying proof, oldest first",
    )
    listing.add_argument("--as-of", metavar="UTC", help="Evaluate at an explicit UTC timestamp (for replay tests)")
    listing.add_argument("--owner-messages-dir", type=Path, help="Override private owner-messages directory")

    set_check = commands.add_parser(
        "set-check",
        description="Register or update the recurring check command/endpoint and period for a standing step.",
        epilog=epilog(
            "set-check C-12563 --check 'teacher review check on changed live pages' --period-hours 24",
            "Print id, check, and period_hours as JSON.",
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    set_check.add_argument("id", help="Item ID or alias, e.g. C-12563")
    set_check.add_argument("--check", required=True, help="Call or check command that proves this standing step")
    set_check.add_argument(
        "--period-hours",
        type=float,
        required=True,
        help="Hours before proof expires and turns red (e.g. 24 or 72)",
    )

    digest = commands.add_parser(
        "digest",
        description="Summarize unproven orders in one message with up to ten items. Publish once per UTC day.",
        epilog=epilog("digest --publish --sender devops", "Print owner_orders_digest.v1 JSON (or text without --json)."),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    digest.add_argument("--publish", action="store_true", help="Publish to Fleet Comms (CTO) and journal")
    digest.add_argument("--sender", default=None, help="Fleet sender and journal author seat (defaults from driver_lanes.json)")
    digest.add_argument("--slot", choices=("morning", "evening"), help="Explicit digest slot; defaults from UTC hour")
    digest.add_argument("--json", action="store_true", help="Emit JSON output (default plain digest text when dry-run)")
    digest.add_argument(
        "--min-age-days",
        type=float,
        default=0,
        help="Filter out newer orders by age in days (default 0, e.g. 3)",
    )

    apply_cmd = commands.add_parser(
        "apply",
        description=(
            "Validate and apply a tab-separated verdict file for tracker entries (HOLDS, REPLACED, DOUBLE, PAST, OPEN, UNKNOWN) "
            "and owner message IDs (NO_ORDER, ENTERED) in one transaction. Trial by default; pass --apply to write."
        ),
        epilog=epilog(
            "apply verdicts.tsv --operator-ref 'yes of 2026-12-28 16:09Z' --apply",
            "Print one owner_orders_apply.v1 JSON object to stdout. "
            "Reopen any entry with: status <ID> open --reason '...'. "
            "Take back a message verdict with: owner-orders retract-verdict <MSG-ID> --reason '...'.",
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    apply_cmd.add_argument("file", type=Path, help="Tab-separated file: id, verdict, reason, [replacement_or_entry_id], [issue]")
    apply_cmd.add_argument("--apply", action="store_true", help="Write changes to the database (default: trial only)")
    apply_cmd.add_argument(
        "--operator-ref",
        default=None,
        metavar="REF",
        help="Operator approval reference given once for the file (required for REPLACED, DOUBLE, PAST, NO_ORDER)",
    )
    apply_cmd.add_argument("--owner-messages-dir", type=Path, help="Override private owner-messages directory")

    messages_cmd = commands.add_parser(
        "messages",
        description="List unreviewed owner message IDs and metadata without printing any words of the owner.",
        epilog=epilog("messages --json", "Print owner_messages.v1 JSON (or one ID per line without --json)."),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    messages_cmd.add_argument("--json", action="store_true", help="Emit owner_messages.v1 JSON")
    messages_cmd.add_argument("--as-of", metavar="UTC", help="Evaluate at an explicit UTC timestamp")
    messages_cmd.add_argument("--owner-messages-dir", type=Path, help="Override private owner-messages directory")

    verdicts_cmd = commands.add_parser(
        "verdicts",
        description="List recorded owner-message verdicts and their checksum status without printing message text.",
        epilog=epilog("verdicts --json", "Print owner_message_verdicts.v1 JSON (or one line per verdict without --json)."),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    verdicts_cmd.add_argument("--json", action="store_true", help="Emit owner_message_verdicts.v1 JSON")
    verdicts_cmd.add_argument("--all", action="store_true", help="Include retracted verdicts")
    verdicts_cmd.add_argument("--as-of", metavar="UTC", help="Evaluate at an explicit UTC timestamp")
    verdicts_cmd.add_argument("--owner-messages-dir", type=Path, help="Override private owner-messages directory")

    retract_cmd = commands.add_parser(
        "retract-verdict",
        description="Take back the active verdict for one owner message so it counts again.",
        epilog=epilog(
            "retract-verdict MSG-20261220-0910 --reason 'Re-read as a real order'",
            "Print one owner_message_verdict_retract.v1 JSON object to stdout.",
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    retract_cmd.add_argument("message_id", help="Owner message ID, e.g. MSG-20261220-0910")
    retract_cmd.add_argument("--reason", required=True, help="Why the verdict is being taken back")

    for command in (listing, set_check, digest, apply_cmd, messages_cmd, verdicts_cmd, retract_cmd):
        command.add_argument(
            "--actor",
            default=os.environ.get("LU_INBOX_WORKER") or os.environ.get("LU_DRIVER_STATE_ACTOR") or getpass.getuser(),
            help="Self-reported actor; default LU_INBOX_WORKER, LU_DRIVER_STATE_ACTOR, or OS user",
        )


def news_parser(subs: argparse._SubParsersAction) -> None:
    from lu_machinery.control_plane import news_store

    news = subs.add_parser("news", help="Store, judge, list, ingest, and clean project news and advisories.")
    commands = news.add_subparsers(dest="news_verb", required=True)
    news_store.add_news_subparsers(commands)


def _validate_journal_text(args: argparse.Namespace) -> None:
    if not 1 <= len(args.headline) <= 140:
        raise ValueError("--headline must contain 1 to 140 characters")
    if len(args.body) > 2000:
        raise ValueError("--body must contain at most 2000 characters")


def validate_journal(args: argparse.Namespace) -> None:
    max_bigint = (1 << 63) - 1
    if args.journal_verb == "list":
        if args.since is not None:
            args.since = journal_timestamp(args.since)
        if args.after_id is not None and not 0 <= args.after_id <= max_bigint:
            raise ValueError("--after-id must be a nonnegative bigint")
        if not 1 <= args.limit <= 100:
            raise ValueError("--limit must be between 1 and 100")
        if not 0 <= args.offset <= max_bigint:
            raise ValueError("--offset must be a nonnegative bigint")
        return
    _validate_journal_text(args)
    if len(args.link) > 10:
        raise ValueError("at most 10 --link values are allowed")
    if args.occurred_at is not None:
        args.occurred_at = journal_timestamp(args.occurred_at, utc_only=True)
    if args.source_item is not None and not re.fullmatch(r"C-[0-9]+", args.source_item):
        raise ValueError("--source-item must be a driver-state item ID such as C-0001")
    if args.corrects is not None and (args.type != "correction" or not 1 <= args.corrects <= max_bigint):
        raise ValueError("--corrects must be a positive bigint and requires --type correction")
    args.author_seat = os.environ.get("LU_INBOX_WORKER")
    if not args.author_seat or not args.author_seat.strip():
        raise ValueError("set LU_INBOX_WORKER to the author seat")


def add_journal(conn: psycopg.Connection[DictRow], args: argparse.Namespace) -> int:
    import psycopg
    from psycopg.types.json import Jsonb

    _validate_journal_text(args)
    # In READ COMMITTED, the lookup after a conflict sees the winning insert.
    conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
    try:
        entry = conn.execute(
            """
            INSERT INTO driver_state.journal_entries
                (occurred_at, project, entry_type, headline, body, links, author_seat,
                 source_key, source_item_id, corrects_id)
            VALUES (COALESCE(%s, now()), %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (source_key) DO NOTHING
            RETURNING id
            """,
            (
                args.occurred_at,
                args.project,
                args.type,
                args.headline,
                args.body,
                Jsonb(args.link),
                args.author_seat,
                args.source_key,
                args.source_item,
                args.corrects,
            ),
        ).fetchone()
    except psycopg.errors.ForeignKeyViolation as exc:
        raise ValueError("--corrects entry does not exist") from exc
    except psycopg.errors.CheckViolation as exc:
        if exc.diag.constraint_name == "journal_corrects_earlier_entry":
            raise ValueError("--corrects must identify an earlier entry") from exc
        raise
    if entry is None:
        entry = conn.execute(
            "SELECT id FROM driver_state.journal_entries WHERE source_key = %s", (args.source_key,)
        ).fetchone()
    if entry is None:
        raise ValueError("journal insert returned no ID")
    return cast(int, entry["id"])


def list_journal(conn: psycopg.Connection[DictRow], args: argparse.Namespace) -> dict:
    from psycopg import IsolationLevel

    # Counts and page rows must describe the same snapshot, including empty pages.
    conn.isolation_level = IsolationLevel.REPEATABLE_READ
    conn.read_only = True
    conditions = []
    params = []
    include_telemetry = bool(getattr(args, "include_telemetry", False))
    for condition, value in (
        ("project = %s", args.project),
        ("occurred_at >= %s", args.since),
        ("id > %s", args.after_id),
    ):
        if value is not None:
            conditions.append(condition)
            params.append(value)
    if args.type == COMPACT_RECALL_TYPE:
        # Explicit compact_recall filter returns both tagged rows and legacy claude-compact:* notes.
        conditions.append(_COMPACT_RECALL_SQL)
    else:
        if args.type is not None:
            conditions.append("entry_type = %s")
            params.append(args.type)
        if not include_telemetry:
            conditions.append("NOT " + _COMPACT_RECALL_SQL)
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    counts = conn.execute(
        "SELECT count(*) AS total, max(id) AS latest_id FROM driver_state.journal_entries" + where,
        params,
    ).fetchone()
    assert counts is not None  # Aggregate SELECT always returns a row.
    entries = conn.execute(
        """
        SELECT id, occurred_at, recorded_at, project, entry_type AS type, headline, body,
               links, author_seat, source_key, source_item_id, corrects_id
        FROM driver_state.journal_entries
        """
        + where
        + " ORDER BY occurred_at DESC, id DESC LIMIT %s OFFSET %s",
        [*params, args.limit, args.offset],
    ).fetchall()
    for entry in entries:
        entry["occurred_at"] = _format_utc(entry["occurred_at"])
        entry["recorded_at"] = _format_utc(entry["recorded_at"])
    return {"schema": "journal.v1", **counts, "entries": entries}


def _tasks_dir(value: str) -> Path:
    if not value:
        raise argparse.ArgumentTypeError("DRIVER_STATE_TASKS_DIR_UNSET: pass a nonempty --tasks-dir")
    return Path(value)


def parser() -> argparse.ArgumentParser:
    examples = {
        "add": "add --lane infra --kind goal --owner infra --statement 'Track work' "
        "--done-when 'All items have owners'",
        "link": "link C-0001 task task-example",
        "evidence": "evidence C-0001 --claim 'Tests passed' --command 'gh run view 123' --excerpt 'Tests passed'",
        "status": "status C-0001 in_progress --reason 'Task started'",
        "note": "note C-0001 'Waiting for review'",
        "list": "list --lane infra --overdue --json",
        "show": "show C-0001",
        "check": "check --lane infra --json",
        "render": "render --lane infra",
    }
    purposes = {
        "add": "Create a durable item. A new handoff note supersedes older notes on its lane.",
        "link": "Attach an issue, task, PR, or other reference idempotently.",
        "evidence": "Append evidence, a command, and an excerpt with its full-input SHA-256.",
        "status": "Change status. Done requires evidence; dropping needs an operator reference.",
        "note": "Append a note to item history.",
        "list": "Retrieve items, newest first. Terminal items are hidden by default.",
        "show": "Retrieve an item with every link, evidence row, and event.",
        "check": "Settle explicitly task-linked inflight items, then report tracker flags. CTO text is summarized.",
        "render": "Print startup context, at most 40,000 UTF-8 bytes. CTO text uses an item index by default.",
    }

    def epilog(example: str) -> str:
        return (
            f"Example:\n  .venv/bin/python -m lu_machinery.control_plane.driver_tracker {example}\n\n"
            "Outputs: results on stdout, errors on stderr. Write verbs update driver_state in one transaction.\n"
            "Exit codes: 0 success; 2 invalid/refused/DB unavailable; 3 check flags present.\n"
            "Related: set LU_DRIVER_STATE_DSN for the tracker database and LU_TASKS_DIR for check.\n"
            "With PGOPTIONS or a libpq service, set options explicitly in LU_DRIVER_STATE_DSN."
        )

    p = argparse.ArgumentParser(
        description="Track durable driver work in Postgres.\n"
        "Use for task memory and SessionStart context, never as a dispatch/merge gate.",
        epilog=epilog(examples["list"]),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subs = p.add_subparsers(dest="verb", required=True, help="Tracker operation; VERB --help for usage")
    for name, purpose in purposes.items():
        sub = subs.add_parser(
            name,
            help=purpose,
            description=purpose + "\nUse for driver state, not execution control.",
            epilog=epilog(examples[name]),
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        sub.add_argument(
            "--actor",
            default=os.environ.get("LU_INBOX_WORKER") or os.environ.get("LU_DRIVER_STATE_ACTOR") or getpass.getuser(),
            help="Self-reported actor; default LU_INBOX_WORKER, LU_DRIVER_STATE_ACTOR, or OS user",
        )
        if name in {"link", "evidence", "status", "note", "show"}:
            sub.add_argument("id", help="Item ID or alias, e.g. C-0001")
        if name in {"add", "render"}:
            sub.add_argument("--lane", required=True, help="Owning lane, e.g. infra or cto")
        if name == "add":
            for flag, required, help_text in (
                ("statement", True, "Work to remember, e.g. 'Restore task tracking'"),
                ("owner", True, "Accountable driver, e.g. infra"),
                ("done-when", True, "Acceptance condition, e.g. 'Affected tests pass'"),
                ("alias", False, "Optional unique alias, e.g. sample-order; default none"),
                ("source", False, "Source reference, e.g. MSG-20261224-0800 for an owner message or issue:123; default none"),
                ("parent", False, "Parent item ID or alias, e.g. C-0001; default none"),
                ("target", False, "Due UTC instant, e.g. 2026-10-22T12:00Z; default none"),
            ):
                sub.add_argument(f"--{flag}", required=required, help=help_text)
            sub.add_argument(
                "--kind",
                required=True,
                choices=(*KINDS, "standing_rule"),
                help="Item kind, e.g. goal (standing_rule aliases standing_order)",
            )
            sub.add_argument(
                "--task-id",
                action="append",
                default=[],
                help="Required for inflight items; repeat for each dispatched task",
            )
            sub.add_argument(
                "--issue",
                action="append",
                default=[],
                type=owner_order_issue_ref,
                metavar="KEY#N",
                help="Linked issue ref (e.g. machinery#3024); required for operator_order and actionable decision unless standing",
            )
            sub.add_argument(
                "--standing-rule",
                action="store_true",
                help="Mark an operator_order or decision as a standing rule/step (exempt from --issue)",
            )
            sub.add_argument(
                "--standing-check",
                help="Verification call or command for a standing step (paired with --period-hours)",
            )
            sub.add_argument(
                "--period-hours",
                type=float,
                help=f"Max hours before standing-step proof turns red (default {OWNER_ORDERS_DEFAULT_STANDING_PERIOD_HOURS:g} with --standing-check)",
            )
        if name == "link":
            sub.add_argument("kind", choices=LINKS, help="Reference kind, e.g. task")
            sub.add_argument("ref", help="Reference value, e.g. task-example or issue URL")
        if name == "evidence":
            for flag in ("claim", "command", "excerpt"):
                sub.add_argument(
                    f"--{flag}",
                    required=True,
                    help=(
                        "Order proof needs a single curl URL, gh run view ID or sha256sum FILE observation"
                        if flag == "command" else f"Evidence {flag}. The first 500 excerpt characters are stored and hashed"
                    ),
                )
        if name == "status":
            sub.add_argument("status", choices=STATUSES, help="New status, e.g. in_progress")
            sub.add_argument("--reason", required=True, help="Why; dropped requires operator ref")
        if name == "note":
            sub.add_argument("text", help="History note, e.g. 'Waiting for review'")
        if name in {"list", "check"}:
            sub.add_argument("--lane", help="Exact lane filter, e.g. infra; default all lanes")
            sub.add_argument("--json", action="store_true", help="Emit JSON; default text")
        if name == "list":
            for flag, choices in (("kind", KINDS), ("status", STATUSES), ("owner", None)):
                sub.add_argument(f"--{flag}", choices=choices, help=f"Exact {flag} filter; default no filter")
            sub.add_argument("--all", action="store_true", help="Include terminal items; default false")
            sub.add_argument("--overdue", action="store_true", help="Only overdue active items; default false")
        if name == "render":
            view = sub.add_mutually_exclusive_group()
            view.add_argument("--all", action="store_true", help="Use the full open-item view")
            view.add_argument("--verbose", action="store_true", help="Use the detailed startup view with item previews")
            sub.add_argument(
                "--lane-only",
                action="store_true",
                help="Restrict recent owner answers to --lane (used by peer relay)",
            )
        if name == "check":
            sub.add_argument("--all", action="store_true", help="Print all flag rows in text mode")
            sub.add_argument(
                "--tasks-dir",
                type=_tasks_dir,
                default=os.environ.get("LU_TASKS_DIR") or None,
                help="Task record directory; defaults to LU_TASKS_DIR",
            )
    journal_parser(subs)
    owner_wait_parser(subs)
    owner_orders_parser(subs)
    news_parser(subs)
    return p


def execute(conn: psycopg.Connection[DictRow], args: argparse.Namespace) -> tuple[Any, int]:
    if args.verb == "journal":
        output = add_journal(conn, args) if args.journal_verb == "add" else list_journal(conn, args)
        return output, 0
    if args.verb == "news":
        from lu_machinery.control_plane import news_store

        return news_store.execute_news(conn, args), 0
    if args.verb == "owner-orders":
        if args.owner_orders_verb == "list":
            if not math.isfinite(args.min_age_days) or args.min_age_days < 0:
                raise ValueError("--min-age-days must be a non-negative finite number")
            if not 1 <= args.limit <= 500:  # not-a-parameter: CLI paging upper bound
                raise ValueError("--limit must be between 1 and 500")
            return owner_orders_list(
                conn,
                min_age_days=args.min_age_days,
                limit=args.limit,
                include_all=args.all,
                legacy_done=args.legacy_done,
                as_of=timestamp(args.as_of) if args.as_of else None,
                owner_messages_dir=args.owner_messages_dir,
            ), 0
        if args.owner_orders_verb == "digest":
            if not math.isfinite(args.min_age_days) or args.min_age_days < 0:
                raise ValueError("--min-age-days must be a non-negative finite number")
            result = owner_orders_digest(
                conn,
                publish=args.publish,
                sender=args.sender,
                slot=args.slot,
                min_age_days=args.min_age_days,
            )
            if args.json or args.publish:
                return result, 0
            return result["digest"]["fleet_body"], 0
        if args.owner_orders_verb == "apply":
            context(conn, args.actor)
            return owner_orders_apply(
                conn,
                args.file,
                apply=args.apply,
                operator_ref=args.operator_ref,
                owner_messages_dir=args.owner_messages_dir,
            ), 0
        if args.owner_orders_verb == "messages":
            result = owner_orders_messages(
                conn,
                as_of=timestamp(args.as_of) if args.as_of else None,
                owner_messages_dir=args.owner_messages_dir,
            )
            if args.json:
                return result, 0
            if not result["messages"]:
                return "No unreviewed owner messages.", 0
            return "\n".join(
                f"{m['id']} {m['created_utc']} ({m['age_days']}d) {','.join(m['red_flags'])}"
                for m in result["messages"]
            ), 0
        if args.owner_orders_verb == "verdicts":
            result = owner_orders_verdicts(
                conn,
                include_all=args.all,
                as_of=timestamp(args.as_of) if args.as_of else None,
                owner_messages_dir=args.owner_messages_dir,
            )
            if args.json:
                return result, 0
            if not result["verdicts"]:
                return "No message verdicts recorded.", 0
            return "\n".join(
                f"{v['message_id']} {v['verdict']}"
                + (f" {v['entry_id']}" if v["entry_id"] else "")
                + f" {v['state']} {text(v['recorded_utc'])} {text(v['actor'])} | {text(v['reason'])}"
                for v in result["verdicts"]
            ), 0
        if args.owner_orders_verb == "retract-verdict":
            context(conn, args.actor)
            return owner_orders_retract_verdict(conn, args.message_id, args.reason), 0
        context(conn, args.actor)
        ident = resolve(conn, args.id)
        return owner_orders_set_check(conn, ident, args.check, args.period_hours), 0
    if args.verb == "owner-wait":
        if args.owner_wait_verb == "list":
            return owner_wait_list(conn), 0
        context(conn, args.actor)
        if args.owner_wait_verb == "add":
            return owner_wait_add(conn, args), 0
        ident = resolve(conn, args.id)
        if args.owner_wait_verb == "link":
            return owner_wait_update_links(conn, ident, args.link, replace=args.replace), 0
        if args.owner_wait_verb == "answer":
            return owner_wait_resolve(conn, ident, args.answer, answer=True), 0
        return owner_wait_resolve(conn, ident, args.reason), 0
    if args.verb == "add" and args.kind == "owner_wait":
        raise ValueError("create owner waits with owner-wait add")
    if args.verb in {"add", "note"}:
        # One clock read covers the statement or the note, whichever this call accepts.
        now = datetime.now(UTC)
        prose = args.statement if args.verb == "add" else args.text
        refuse_leading_timestamp(prose, now)
    context(conn, args.actor)
    verb = args.verb
    if verb == "add":
        return add(
            conn,
            alias=args.alias,
            lane=args.lane,
            kind=args.kind,
            parent_id=resolve(conn, args.parent) if args.parent else None,
            statement=args.statement,
            source_ref=args.source,
            owner=args.owner,
            target_utc=timestamp(args.target) if args.target else None,
            done_when=args.done_when,
            task_ids=args.task_id,
            issues=args.issue,
            standing_rule=args.standing_rule,
            standing_check=args.standing_check,
            period_hours=args.period_hours,
        ), 0
    if verb in {"list", "render"}:
        full_view = verb == "render" and args.all
        if verb == "render":
            args.all, args.status, args.kind, args.owner, args.overdue = (
                False,
                None,
                None,
                None,
                False,
            )
        items = list_items(conn, args)
        if verb == "render":
            answer_lane = args.lane if getattr(args, "lane_only", False) else None
            answers = None if full_view else recent_owner_answers(conn, lane=answer_lane)
            return render(items, args.lane, all_items=full_view, verbose=args.verbose, owner_answers=answers), 0
        return items if args.json else "\n".join(
            f"{text(i['id'])} {text(i['alias'])} {text(i['lane'])} {i['kind']} {i['status']} {text(i['owner'])} | {text(i['statement'])}"
            for i in items
        ), 0
    if verb == "check":
        settle_inflight(conn, args.lane, args.tasks_dir)
        flags = check(conn, args.lane)
        return (
            flags
            if args.json
            else check_text(flags, summary=args.lane == "cto" and not args.all)
        ), 3 if flags else 0
    ident = resolve(conn, args.id)
    if verb == "show":
        row = conn.execute("SELECT * FROM driver_state.item WHERE id=%s", (ident,)).fetchone()
        if row is None:
            raise ValueError("item no longer exists")
        for table, order in (("link", "added_utc"), ("evidence", "utc"), ("event", "utc")):
            row[table] = conn.execute(
                f"SELECT * FROM driver_state.{table} WHERE item_id=%s ORDER BY {order}", (ident,)
            ).fetchall()
        return row, 0
    if verb == "link":
        inserted = conn.execute(
            "INSERT INTO driver_state.link (item_id,kind,ref) VALUES (%s,%s,%s) "
            "ON CONFLICT DO NOTHING RETURNING item_id",
            (ident, args.kind, args.ref),
        ).fetchone()
        if inserted:
            record_event(conn, ident, "link", "", f"{args.kind}:{args.ref}")
    elif verb == "evidence":
        record_evidence(conn, ident, args.claim, args.command, args.excerpt)
    elif verb == "status":
        change_status(conn, ident, args.status, args.reason)
    elif verb == "note":
        record_event(conn, ident, "note", args.text)
    return ident, 0


def validate_owner_wait(args: argparse.Namespace) -> None:
    if args.owner_wait_verb == "add":
        if re.fullmatch(r"C-[0-9]{4,}", args.alias):
            raise ValueError(f"alias uses reserved item ID shape: {args.alias}")
        refuse_leading_timestamp(args.summary, datetime.now(UTC))
        if len(list(dict.fromkeys(args.blocks))) > OWNER_WAIT_BLOCKS_MAX:
            raise ValueError(f"at most {OWNER_WAIT_BLOCKS_MAX} --blocks values are allowed")
        links = _dedupe_owner_wait_links(list(getattr(args, "link", None) or []))
        if not links and owner_wait_summary_references_page(args.summary):
            raise ValueError(
                f"{OWNER_WAIT_LINK_REQUIRED_ERROR}: summary references a page, PR, issue, doc, or URL; "
                "pass at least one --link URL (or LABEL=URL)"
            )
    elif args.owner_wait_verb == "link":
        new_links = list(getattr(args, "link", None) or [])
        if not new_links:
            raise ValueError("at least one --link is required")
        _dedupe_owner_wait_links(new_links)


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    from lu_machinery.fleet_comms import peer_relay

    if peer_relay.placed_coordinator():
        if args.verb == "render":
            fields: dict[str, Any] = {"lane": args.lane}
            if args.all:
                fields["all"] = True
            if args.verbose:
                fields["verbose"] = True
            return peer_relay.coordinator_forward("driver-state-render", fields)
        if args.verb == "show":
            return peer_relay.coordinator_forward("driver-state-show", {"item_id": args.id})
        if args.verb == "note":
            return peer_relay.coordinator_forward("driver-state-note", {"item_id": args.id}, args.text)
        if args.verb == "add" and args.kind == "handoff_note":
            if any((args.parent, args.target, args.task_id)):
                print(
                    "driver-state: placed coordinator handoff_note takes no --parent, --target, or --task-id",
                    file=sys.stderr,
                )
                return 2
            fields = {"lane": args.lane, "done_when": args.done_when}
            if args.alias is not None:
                fields["alias"] = args.alias
            if args.source is not None:
                fields["source"] = args.source
            return peer_relay.coordinator_forward("driver-state-handoff", fields, args.statement)
        print(
            f"driver-state: placed coordinator relay supports render, show, note, and add --kind handoff_note "
            f"(got {args.verb})",
            file=sys.stderr,
        )
        return 2
    try:
        import psycopg
    except ModuleNotFoundError as exc:
        if exc.name != "psycopg":
            raise
        print("driver-state: DRIVER_STATE_POSTGRES_EXTRA_REQUIRED: install lu-machinery[postgres]", file=sys.stderr)
        return 2
    try:
        if args.verb == "journal":
            validate_journal(args)
        if args.verb == "news":
            from lu_machinery.control_plane import news_store

            news_store.validate_news_args(args)
            if args.news_verb == "ingest" and args.dry_run:
                output = news_store.execute_news(None, args)
                print(json.dumps(output, default=str, sort_keys=True))
                return 0
        if args.verb == "owner-wait":
            validate_owner_wait(args)
        if args.verb == "check" and args.tasks_dir is None:
            raise ValueError("DRIVER_STATE_TASKS_DIR_UNSET: set LU_TASKS_DIR or pass --tasks-dir")
        with connect() as conn:
            if args.verb == "render" or (
                args.verb == "owner-orders"
                and (
                    (args.owner_orders_verb == "apply" and not args.apply)
                    or args.owner_orders_verb in {"messages", "verdicts"}
                )
            ):
                # Read open asks and answers (or trial/read owner-orders views) from one read-only snapshot.
                conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                if args.verb == "owner-orders":
                    conn.read_only = True
            if (args.verb == "add" and args.kind == "handoff_note") or (
                args.verb == "owner-wait" and args.owner_wait_verb != "list"
            ) or (
                args.verb == "owner-orders"
                and (
                    (args.owner_orders_verb == "apply" and args.apply)
                    or args.owner_orders_verb == "retract-verdict"
                )
            ):
                # Read writes committed by the previous holder of the advisory or row lock.
                conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            output, code = execute(conn, args)
        # Commit (including deferred constraints) must succeed before printing success.
        print(output if isinstance(output, str) else json.dumps(output, default=str, sort_keys=True))
        return code
    except psycopg.Error as exc:
        print(
            f"driver-state: database operation failed (SQLSTATE {exc.sqlstate or 'unavailable'}); continue other work",
            file=sys.stderr,
        )
        return 3 if args.verb in {"journal", "owner-wait", "owner-orders", "news"} else 2
    except (ValueError, OSError, KeyError, TypeError) as exc:
        # Deliberate validation errors contain no connection or file contents.
        # OS/parser exceptions may contain private paths/data; keep those redacted.
        detail = text(exc) if isinstance(exc, ValueError) and not isinstance(exc, UnicodeError) else type(exc).__name__
        print(
            f"driver-state: invalid or refused input ({detail}); see --help; continue other work",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
