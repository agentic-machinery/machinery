"""Short-transaction Postgres driver tracker for Python 3.14 and newer."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import shlex
import sys
import unicodedata
from collections import Counter
from datetime import UTC, datetime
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
    task_ids = values.get("task_ids") or []
    if values.get("kind") == "inflight":
        if not task_ids:
            raise ValueError("--kind inflight requires --task-id")
    elif task_ids:
        raise ValueError("--task-id requires --kind inflight")
    for task_id in task_ids:
        validate_task_id(task_id)
    handoff = values.get("kind") == "handoff_note"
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
            change_status(conn, old["id"], "done", reason)
    for task_id in dict.fromkeys(task_ids):
        conn.execute(
            "INSERT INTO driver_state.link (item_id,kind,ref) VALUES (%s,'task',%s)",
            (ident, task_id),
        )
        record_event(conn, ident, "link", "", f"task:{task_id}")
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
                change_status(conn, row["id"], "done", reason)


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
    conn.execute(
        "INSERT INTO driver_state.evidence (item_id,claim,command,excerpt,excerpt_sha256) VALUES (%s,%s,%s,%s,%s)",
        (ident, claim, command, excerpt[:500], hashlib.sha256(excerpt.encode()).hexdigest()),
    )
    record_event(conn, ident, "evidence", "", claim)


def change_status(conn: psycopg.Connection[DictRow], ident: str, status: str, reason: str) -> None:
    if status == "dropped" and not re.search(r"\boperator\b.*\S|\bOO-\d+\b", reason, re.IGNORECASE):
        raise ValueError("dropping requires an operator reference in --reason")
    conn.execute("SELECT set_config('driver_state.reason', %s, true)", (reason,))
    if status in {"done", "dropped"}:
        conn.execute("UPDATE driver_state.item SET status=%s WHERE id=%s", (status, ident))
        return
    updated = conn.execute(
        "UPDATE driver_state.item SET status=%s WHERE id=%s AND NOT "
        "(kind='owner_wait' AND status IN ('done','dropped'))",
        (status, ident),
    )
    if updated.rowcount == 0:
        raise ValueError("item no longer exists or cannot reopen a closed owner wait")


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
            "link C-0001 --link 'PR #2939=https://github.com/agentic-machinery/machinery/pull/2939'",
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


def news_parser(subs: argparse._SubParsersAction) -> None:
    from lu_machinery.control_plane import news_store

    news = subs.add_parser("news", help="Store, judge, list, ingest, and clean project news and advisories.")
    commands = news.add_subparsers(dest="news_verb", required=True)
    news_store.add_news_subparsers(commands)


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
    if not 1 <= len(args.headline) <= 140:
        raise ValueError("--headline must contain 1 to 140 characters")
    if len(args.body) > 2000:
        raise ValueError("--body must contain at most 2000 characters")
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
        "evidence": "evidence C-0001 --claim 'Test passed' --command 'pytest -q test_example.py' --excerpt '1 passed'",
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
                ("source", False, "Source reference, e.g. issue:123; default none"),
                ("parent", False, "Parent item ID or alias, e.g. C-0001; default none"),
                ("target", False, "Due UTC instant, e.g. 2026-10-22T12:00Z; default none"),
            ):
                sub.add_argument(f"--{flag}", required=required, help=help_text)
            sub.add_argument("--kind", required=True, choices=KINDS, help="Item kind, e.g. goal")
            sub.add_argument(
                "--task-id",
                action="append",
                default=[],
                help="Required for inflight items; repeat for each dispatched task",
            )
        if name == "link":
            sub.add_argument("kind", choices=LINKS, help="Reference kind, e.g. task")
            sub.add_argument("ref", help="Reference value, e.g. task-example or issue URL")
        if name == "evidence":
            for flag in ("claim", "command", "excerpt"):
                sub.add_argument(
                    f"--{flag}",
                    required=True,
                    help=f"Evidence {flag}; excerpt stores first 500 characters",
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
    news_parser(subs)
    return p


def execute(conn: psycopg.Connection[DictRow], args: argparse.Namespace) -> tuple[Any, int]:
    if args.verb == "journal":
        output = add_journal(conn, args) if args.journal_verb == "add" else list_journal(conn, args)
        return output, 0
    if args.verb == "news":
        from lu_machinery.control_plane import news_store

        return news_store.execute_news(conn, args), 0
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
            if args.verb == "render":
                # Read open asks and answers from the same snapshot.
                conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            if (args.verb == "add" and args.kind == "handoff_note") or (
                args.verb == "owner-wait" and args.owner_wait_verb != "list"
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
        return 3 if args.verb in {"journal", "owner-wait", "news"} else 2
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
