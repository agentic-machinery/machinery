"""Idempotent news_store persistence and durable HIGH-impact Fleet Comms CTO alerting."""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from lu_machinery import state_paths
from lu_machinery.common import json_depth
from lu_machinery.control_plane import news_store
from lu_machinery.intake.cli_watch import ReleaseItem, release_report
from lu_machinery.intake.http_safe import resolve_safe_executable, run_checked_command
from lu_machinery.intake.models import IntakeItem, TriageVerdict, safe_summary, scrub_opsec_text

NEWS_STORE_CLI_ENV = "LU_NEWS_STORE_CLI"
NEWS_API_URL_ENV = "LU_NEWS_API_URL"
INTAKE_STATE_DIR_ENV = "LU_INTAKE_STATE_DIR"
ALERT_STATE_SCHEMA_VERSION = "intake-alert-state.v1"
ALERT_STATE_FILENAME = "alerted_keys.json"
DEFAULT_CTO_RECIPIENT = "claude-cto"
DEFAULT_ALERT_CHANNEL = "cto"
DEFAULT_ALERT_SENDER = "daily-intake"
DEFAULT_LOOKUP_PAGE_SIZE = 100
DEFAULT_MAX_LOOKUP_PAGES = 500
_POSTGRES_KEY_BATCH_SIZE = 500
_NEWS_API_MAX_BYTES = 4 * 1024 * 1024
_ALERTED_RETENTION_DAYS = 365

CtoPublisher = Callable[[str, str], dict[str, Any]]
DirectAddFn = Callable[..., dict[str, Any]]


class NewsLookupError(RuntimeError):
    """Typed fail-closed error when reading existing event_keys from news_store fails."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class AlertStateError(RuntimeError):
    """Typed fail-closed error when reading or writing atomic CTO alert state fails."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class PriorNewsState:
    """Stored urgency and human judgment metadata for an already-known news item."""

    urgency: str | None = None
    judged_by: str | None = None
    disposition: str | None = None

    @property
    def dropped(self) -> bool:
        return self.disposition == "dropped" or self.urgency == "dropped"

    @property
    def judged(self) -> bool:
        return bool(self.judged_by) or self.disposition not in (None, "pending")


def _record_prior_state(
    key: str,
    *,
    urgency: Any,
    judged_by: Any,
    disposition: Any,
    urgencies: dict[str, str],
    states: dict[str, PriorNewsState],
) -> None:
    clean_urg = urgency if isinstance(urgency, str) and urgency in news_store.NEWS_URGENCIES else None
    clean_judge = judged_by.strip() if isinstance(judged_by, str) and judged_by.strip() else None
    clean_disp = disposition.strip() if isinstance(disposition, str) and disposition.strip() else None
    if clean_urg is not None:
        urgencies[key] = clean_urg
    if clean_urg is not None or clean_judge is not None or clean_disp is not None:
        states[key] = PriorNewsState(urgency=clean_urg, judged_by=clean_judge, disposition=clean_disp)


def default_state_dir() -> Path:
    """Resolve the default directory for durable intake alert state via state_paths."""
    explicit = (os.environ.get(INTAKE_STATE_DIR_ENV) or "").strip()
    if explicit:
        return Path(explicit)
    raw_root = (os.environ.get("LU_STATE_ROOT") or "").strip()
    if raw_root:
        return state_paths.batch_state_path("intake", root=Path(raw_root))
    return state_paths.batch_state_path("intake")


def _resolve_news_cli(explicit_cli: str | None = None) -> str | None:
    raw = explicit_cli if explicit_cli is not None else os.environ.get(NEWS_STORE_CLI_ENV)
    return resolve_safe_executable(raw)


def _normalize_valid_projects(projects: Sequence[str]) -> list[str]:
    """Ensure every project tag is accepted by news_store.validate_projects, falling back to ['fleet']."""
    valid: list[str] = []
    for raw in projects:
        try:
            checked = news_store.validate_projects([raw])
        except ValueError:
            continue
        for key in checked:
            if key not in valid:
                valid.append(key)
    return valid if valid else ["fleet"]


def _urgency_from_verdict(item: IntakeItem, verdict: TriageVerdict | None) -> str:
    if item.in_kev or item.active_exposure:
        return "urgent"
    if verdict is None:
        return item.urgency if item.urgency in news_store.NEWS_URGENCIES else "daily"
    return "urgent" if verdict.impact == "HIGH" else "daily"


def _summary_with_verdict(item: IntakeItem, verdict: TriageVerdict | None) -> str:
    summary = release_report(item, verdict) if isinstance(item, ReleaseItem) else item.summary
    if verdict is None:
        return safe_summary(summary)
    combined = (
        f"[{verdict.impact} | affects_us={verdict.affects_us} | via {verdict.model}] "
        f"{verdict.one_line_summary} | Next: {verdict.suggested_action}"
    )
    if summary:
        combined = f"{combined}\n{summary}"
    return safe_summary(combined)


def _extract_row_event_key(row: Any) -> str | None:
    if isinstance(row, Mapping):
        val = row.get("event_key")
        return val if isinstance(val, str) and val else None
    if isinstance(row, Sequence) and not isinstance(row, (str, bytes)) and len(row) >= 1:
        val = row[0] if len(row) == 1 else row[1]
        return val if isinstance(val, str) and val else None
    return None


def _extract_row_id_and_key(row: Any) -> tuple[int, str] | None:
    if isinstance(row, Mapping):
        row_id = row.get("id")
        key = row.get("event_key")
    elif isinstance(row, Sequence) and not isinstance(row, (str, bytes)) and len(row) >= 2:
        row_id, key = row[0], row[1]
    else:
        return None
    if isinstance(row_id, int) and not isinstance(row_id, bool) and isinstance(key, str) and key:
        return row_id, key
    return None


def _fetch_keys_via_postgres(
    conn: Any,
    *,
    candidate_keys: Sequence[str] | None,
    urgencies: dict[str, str],
    states: dict[str, PriorNewsState],
    max_pages: int,
) -> set[str]:
    found: set[str] = set()
    try:
        if candidate_keys is not None:
            unique_keys = list(dict.fromkeys(k for k in candidate_keys if isinstance(k, str) and k))
            if not unique_keys:
                return set()
            for start in range(0, len(unique_keys), _POSTGRES_KEY_BATCH_SIZE):
                chunk = unique_keys[start : start + _POSTGRES_KEY_BATCH_SIZE]
                rows = conn.execute(
                    "SELECT id, event_key, urgency, judged_by, disposition "
                    "FROM driver_state.news_items WHERE event_key = ANY(%s)",
                    (chunk,),
                ).fetchall()
                for row in rows:
                    key = _extract_row_event_key(row)
                    if key is not None:
                        found.add(key)
                        if isinstance(row, Mapping):
                            urgency = row.get("urgency")
                            judged_by = row.get("judged_by")
                            disposition = row.get("disposition")
                        else:
                            urgency = row[2] if len(row) > 2 else None
                            judged_by = row[3] if len(row) > 3 else None
                            disposition = row[4] if len(row) > 4 else None
                        _record_prior_state(
                            key,
                            urgency=urgency,
                            judged_by=judged_by,
                            disposition=disposition,
                            urgencies=urgencies,
                            states=states,
                        )
            return found

        last_id = 0
        page_size = _POSTGRES_KEY_BATCH_SIZE
        for _ in range(max_pages):
            rows = conn.execute(
                "SELECT id, event_key FROM driver_state.news_items WHERE id > %s ORDER BY id ASC LIMIT %s",
                (last_id, page_size),
            ).fetchall()
            if not rows:
                return found
            max_seen_id = last_id
            for row in rows:
                parsed = _extract_row_id_and_key(row)
                if parsed is None:
                    raise NewsLookupError("postgres_invalid_row")
                row_id, key = parsed
                found.add(key)
                if row_id > max_seen_id:
                    max_seen_id = row_id
            if len(rows) < page_size:
                return found
            if max_seen_id <= last_id:
                raise NewsLookupError("postgres_pagination_stalled")
            last_id = max_seen_id
        raise NewsLookupError("postgres_pagination_limit_exceeded")
    except NewsLookupError:
        raise
    except Exception as exc:
        raise NewsLookupError(f"postgres_lookup_failed:{type(exc).__name__}") from exc


def _fetch_keys_via_cli(
    cli: str,
    *,
    timeout: float,
    max_pages: int,
    urgencies: dict[str, str],
    states: dict[str, PriorNewsState],
) -> set[str]:
    found: set[str] = set()
    offset = 0
    for _ in range(max_pages):
        try:
            proc = run_checked_command(
                cli,
                [
                    "list",
                    "--json",
                    "--limit",
                    str(DEFAULT_LOOKUP_PAGE_SIZE),
                    "--offset",
                    str(offset),
                ],
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise NewsLookupError("news_cli_timeout") from None
        except (OSError, ValueError) as exc:
            raise NewsLookupError(f"news_cli_error:{type(exc).__name__}") from None
        if proc.returncode != 0:
            raise NewsLookupError(f"news_cli_exit_{proc.returncode}")
        if not proc.stdout.strip():
            raise NewsLookupError("news_cli_empty_output")
        try:
            payload = json_depth.loads(proc.stdout, max_depth=16)
        except (ValueError, RecursionError, TypeError) as exc:
            raise NewsLookupError("news_cli_invalid_json") from exc
        if not isinstance(payload, Mapping) or not isinstance(payload.get("entries"), list):
            raise NewsLookupError("news_cli_invalid_payload")

        entries = payload["entries"]
        for entry in entries:
            if isinstance(entry, Mapping) and isinstance(entry.get("event_key"), str) and entry["event_key"]:
                key = entry["event_key"]
                found.add(key)
                _record_prior_state(
                    key,
                    urgency=entry.get("urgency"),
                    judged_by=entry.get("judged_by"),
                    disposition=entry.get("disposition"),
                    urgencies=urgencies,
                    states=states,
                )

        if "next_offset" in payload:
            next_off = payload["next_offset"]
            if next_off is None:
                return found
            if not isinstance(next_off, int) or isinstance(next_off, bool) or next_off <= offset:
                raise NewsLookupError("news_cli_pagination_stalled")
            offset = next_off
            continue

        if not entries:
            return found
        total = payload.get("total")
        if isinstance(total, int) and not isinstance(total, bool):
            if offset + len(entries) >= total:
                return found
            offset += len(entries)
            continue
        if len(entries) < DEFAULT_LOOKUP_PAGE_SIZE:
            return found
        offset += len(entries)
    raise NewsLookupError("news_cli_pagination_limit_exceeded")


def _fetch_keys_via_http(
    news_api_url: str,
    *,
    timeout: float,
    max_pages: int,
    urgencies: dict[str, str],
    states: dict[str, PriorNewsState],
) -> set[str]:
    parsed = urlsplit(news_api_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "http" or host not in {"127.0.0.1", "localhost", "::1"}:
        raise NewsLookupError("news_api_non_loopback")
    port = parsed.port or 8765
    base_path = parsed.path or "/api/news"

    found: set[str] = set()
    offset = 0
    for _ in range(max_pages):
        query = urlencode({"since": "all", "limit": str(DEFAULT_LOOKUP_PAGE_SIZE), "offset": str(offset)})
        target = f"{base_path}?{query}"
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.request("GET", target, headers={"Accept": "application/json"})
            resp = conn.getresponse()
            body = resp.read(_NEWS_API_MAX_BYTES + 1)
            if resp.status != 200:
                raise NewsLookupError(f"news_api_http_{resp.status}")
            if len(body) > _NEWS_API_MAX_BYTES:
                raise NewsLookupError("news_api_response_too_large")
            payload = json_depth.loads(body.decode("utf-8"), max_depth=16)
        except NewsLookupError:
            raise
        except (OSError, http.client.HTTPException, ValueError, RecursionError, TypeError) as exc:
            raise NewsLookupError(f"news_api_error:{type(exc).__name__}") from exc
        finally:
            conn.close()

        if not isinstance(payload, Mapping):
            raise NewsLookupError("news_api_invalid_payload")
        if payload.get("availability") != "available":
            raise NewsLookupError(f"news_api_unavailable:{payload.get('availability') or 'unknown'}")
        entries = payload.get("entries")
        if not isinstance(entries, list):
            raise NewsLookupError("news_api_invalid_entries")
        for entry in entries:
            if isinstance(entry, Mapping) and isinstance(entry.get("event_key"), str) and entry["event_key"]:
                key = entry["event_key"]
                found.add(key)
                _record_prior_state(
                    key,
                    urgency=entry.get("urgency"),
                    judged_by=entry.get("judged_by"),
                    disposition=entry.get("disposition"),
                    urgencies=urgencies,
                    states=states,
                )

        next_off = payload.get("next_offset")
        if next_off is None:
            return found
        if not isinstance(next_off, int) or isinstance(next_off, bool) or next_off <= offset:
            raise NewsLookupError("news_api_pagination_stalled")
        offset = next_off
    raise NewsLookupError("news_api_pagination_limit_exceeded")


def fetch_existing_event_keys(
    *,
    candidate_keys: Sequence[str] | None = None,
    prior_urgencies: dict[str, str] | None = None,
    prior_states: dict[str, PriorNewsState] | None = None,
    conn: Any | None = None,
    news_cli: str | None = None,
    news_api_url: str | None = None,
    timeout: float = 10.0,
    max_pages: int = DEFAULT_MAX_LOOKUP_PAGES,
) -> set[str]:
    """Read existing news_store event_keys completely and fail closed on lookup failure."""
    # The daily runner also needs the prior urgency and judgment for known candidates. Old
    # key-only listings carry no evidence of a change and must not re-alert.
    urgencies = prior_urgencies if prior_urgencies is not None else {}
    states = prior_states if prior_states is not None else {}
    if max_pages < 1:
        raise NewsLookupError("invalid_max_pages")

    if conn is not None:
        return _fetch_keys_via_postgres(
            conn, candidate_keys=candidate_keys, max_pages=max_pages, urgencies=urgencies, states=states,
        )

    explicit_cli_env = os.environ.get(NEWS_STORE_CLI_ENV)
    if news_cli is not None or explicit_cli_env is not None:
        cli = _resolve_news_cli(news_cli)
        if cli is None:
            raise NewsLookupError("news_cli_unavailable")
        return _fetch_keys_via_cli(cli, timeout=timeout, max_pages=max_pages, urgencies=urgencies, states=states)

    api_url = news_api_url if news_api_url is not None else (os.environ.get(NEWS_API_URL_ENV) or "").strip() or None
    if api_url is not None:
        return _fetch_keys_via_http(api_url, timeout=timeout, max_pages=max_pages, urgencies=urgencies, states=states)

    try:
        opened = news_store.connect()
    except Exception as exc:
        raise NewsLookupError(f"news_store_unavailable:{type(exc).__name__}") from exc
    try:
        return _fetch_keys_via_postgres(
            opened, candidate_keys=candidate_keys, max_pages=max_pages, urgencies=urgencies, states=states,
        )
    finally:
        opened.close()


def _persist_via_cli(
    cli: str,
    *,
    event_key: str,
    title: str,
    link: str,
    extra_links: Sequence[str],
    source: str,
    topic: str,
    projects: Sequence[str],
    urgency: str,
    summary: str,
    published_at: datetime | None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    argv = [
        cli,
        "add",
        "--event-key",
        event_key,
        "--title",
        title,
        "--link",
        link,
        "--source",
        source,
        "--topic",
        topic,
        "--urgency",
        urgency,
        "--summary",
        summary,
    ]
    for proj in projects:
        argv.extend(["--project", proj])
    for extra in extra_links[: news_store.MAX_EXTRA_LINKS]:
        argv.extend(["--extra-link", extra])
    if published_at is not None:
        argv.extend(["--published-at", published_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")])

    proc = run_checked_command(argv[0], argv[1:], timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"news_cli_exit_{proc.returncode}")
    parsed = json_depth.loads(proc.stdout, max_depth=16)
    if not isinstance(parsed, dict):
        raise RuntimeError("news_cli_non_object_json")
    return parsed


def persist_items(
    items: Sequence[IntakeItem],
    verdicts: Mapping[str, TriageVerdict],
    *,
    dry_run: bool = False,
    conn: Any | None = None,
    news_cli: str | None = None,
    direct_add_fn: DirectAddFn | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Idempotently persist triaged IntakeItems via LU_NEWS_STORE_CLI or news_store.add_news."""
    created = 0
    updated = 0
    skipped = 0
    errors: list[str] = []
    persisted: list[dict[str, Any]] = []

    resolved_cli = _resolve_news_cli(news_cli)

    opened_conn: Any | None = None
    active_conn = conn
    if items and not dry_run and active_conn is None and resolved_cli is None and direct_add_fn is None:
        try:
            opened_conn = news_store.connect()
            active_conn = opened_conn
        except Exception as exc:
            return {
                "dry_run": False,
                "backend": "unavailable",
                "created": 0,
                "updated": 0,
                "skipped": len(items),
                "errors": [f"news_store_unavailable:{type(exc).__name__}"],
                "items": [],
            }

    backend = (
        "dry-run"
        if dry_run
        else (
            "direct-seam"
            if direct_add_fn is not None
            else ("news-cli" if resolved_cli is not None and active_conn is None else "postgres")
        )
    )

    try:
        for item in items:
            verdict = verdicts.get(item.event_key)
            projects = _normalize_valid_projects(item.projects)
            urgency = _urgency_from_verdict(item, verdict)
            summary = _summary_with_verdict(item, verdict)
            title = scrub_opsec_text(item.title, field_path="title")
            topic = item.topic if item.topic in news_store.NEWS_TOPICS else "security"

            try:
                validated = news_store._validate_add_fields(
                    event_key=item.event_key,
                    title=title,
                    link=item.link,
                    extra_links=item.extra_links,
                    source=item.source,
                    topic=topic,
                    projects=projects,
                    urgency=urgency,
                    summary=summary,
                    archived_quote="",
                    judged_by=None,
                    disposition="pending",
                )
            except ValueError as exc:
                skipped += 1
                errors.append(f"{item.event_key}:validation:{exc}")
                continue

            if dry_run:
                persisted.append(
                    {
                        "event_key": validated["event_key"],
                        "topic": validated["topic"],
                        "projects": validated["projects"],
                        "urgency": validated["urgency"],
                        "title": validated["title"],
                        "link": validated["link"],
                        "created": None,
                    }
                )
                continue

            try:
                if direct_add_fn is not None:
                    res = direct_add_fn(
                        active_conn,
                        event_key=validated["event_key"],
                        title=validated["title"],
                        link=validated["link"],
                        extra_links=validated["extra_links"],
                        source=validated["source"],
                        topic=validated["topic"],
                        projects=validated["projects"],
                        urgency=validated["urgency"],
                        summary=validated["summary"],
                        published_at=item.published_at,
                        disposition="pending",
                    )
                elif active_conn is not None:
                    tx_factory = getattr(active_conn, "transaction", None)
                    tx_ctx = tx_factory() if callable(tx_factory) else contextlib.nullcontext()
                    with tx_ctx:
                        res = news_store.add_news(
                            active_conn,
                            event_key=validated["event_key"],
                            title=validated["title"],
                            link=validated["link"],
                            extra_links=validated["extra_links"],
                            source=validated["source"],
                            topic=validated["topic"],
                            projects=validated["projects"],
                            urgency=validated["urgency"],
                            summary=validated["summary"],
                            published_at=item.published_at,
                            disposition="pending",
                        )
                else:
                    assert resolved_cli is not None
                    res = _persist_via_cli(
                        resolved_cli,
                        event_key=validated["event_key"],
                        title=validated["title"],
                        link=validated["link"],
                        extra_links=validated["extra_links"],
                        source=validated["source"],
                        topic=validated["topic"],
                        projects=validated["projects"],
                        urgency=validated["urgency"],
                        summary=validated["summary"],
                        published_at=item.published_at,
                        timeout=timeout,
                    )
                was_created = bool(res.get("created", False))
                if was_created:
                    created += 1
                else:
                    updated += 1
                persisted.append(
                    {
                        "event_key": validated["event_key"],
                        "topic": validated["topic"],
                        "projects": validated["projects"],
                        "urgency": validated["urgency"],
                        "created": was_created,
                        "id": (res.get("item") or {}).get("id") if isinstance(res.get("item"), Mapping) else None,
                    }
                )
            except Exception as exc:
                skipped += 1
                errors.append(f"{item.event_key}:persist:{type(exc).__name__}")
        if opened_conn is not None and not callable(getattr(opened_conn, "transaction", None)):
            opened_conn.commit()
    finally:
        if opened_conn is not None:
            opened_conn.close()

    return {
        "dry_run": dry_run,
        "backend": backend,
        "created": created,
        "updated": updated,
        "skipped": skipped,
        "errors": errors,
        "items": persisted,
    }


def publish_fleet_message(
    body: str, idempotency_key: str, *, recipient: str = DEFAULT_CTO_RECIPIENT,
) -> dict[str, Any]:
    """Publish one concise message via the Fleet Comms CLI. The same key and body are delivered once."""
    argv = [
        sys.executable,
        "-I",
        "-m",
        "lu_machinery.fleet_comms",
        "channel",
        "publish",
        DEFAULT_ALERT_CHANNEL,
        "-",
        "--sender",
        DEFAULT_ALERT_SENDER,
        "--source",
        "intake",
        "--recipient",
        recipient,
        "--idempotency-key",
        idempotency_key,
    ]
    proc = run_checked_command(argv[0], argv[1:], input_text=body, timeout=20.0)
    if proc.returncode != 0:
        raise RuntimeError(f"fleet_comms_exit_{proc.returncode}")
    if not proc.stdout.strip():
        return {"published": True}
    parsed = json_depth.loads(proc.stdout, max_depth=16)
    return parsed if isinstance(parsed, dict) else {"published": True}


def select_high_impact_items(
    items: Sequence[IntakeItem],
    verdicts: Mapping[str, TriageVerdict],
) -> list[tuple[IntakeItem, TriageVerdict | None]]:
    """Return items warranting a CTO alert: HIGH triage impact, active exposure, or urgent drift."""
    high: list[tuple[IntakeItem, TriageVerdict | None]] = []
    for item in items:
        verdict = verdicts.get(item.event_key)
        if _urgency_from_verdict(item, verdict) == "urgent" and (
            verdict is not None or item.in_kev or item.active_exposure or item.collector == "drift"
        ):
            high.append((item, verdict))
    return high


def load_alert_state(state_dir: Path) -> dict[str, Any]:
    """Load atomic CTO alert state from ``<state_dir>/alerted_keys.json`` (fail-closed on corruption)."""
    state_path = state_dir / ALERT_STATE_FILENAME
    if not state_path.exists():
        return {
            "schema": ALERT_STATE_SCHEMA_VERSION,
            "alerted_keys": {},
            "pending_high": {},
        }
    try:
        raw = state_path.read_text(encoding="utf-8")
        data = json_depth.loads(raw, max_depth=12)
    except (OSError, ValueError, RecursionError, TypeError) as exc:
        raise AlertStateError(f"alert_state_unreadable:{type(exc).__name__}") from exc
    if not isinstance(data, Mapping):
        raise AlertStateError("alert_state_invalid_root")
    alerted_raw = data.get("alerted_keys")
    pending_raw = data.get("pending_high")
    if not isinstance(alerted_raw, Mapping) or not isinstance(pending_raw, Mapping):
        raise AlertStateError("alert_state_invalid_schema")
    alerted: dict[str, str] = {
        str(k): str(v) for k, v in alerted_raw.items() if isinstance(k, str) and k and isinstance(v, str)
    }
    pending: dict[str, dict[str, str]] = {}
    for k, entry in pending_raw.items():
        if not isinstance(k, str) or not k or not isinstance(entry, Mapping):
            continue
        pending[k] = {
            "event_key": str(entry.get("event_key") or k),
            "collector": str(entry.get("collector") or "intake"),
            "title": str(entry.get("title") or k),
            "link": str(entry.get("link") or ""),
            "summary": str(entry.get("summary") or k),
            "suggested_action": str(
                entry.get("suggested_action") or "Review in news store [proposal - awaiting security review]."
            ),
            "queued_at": str(entry.get("queued_at") or ""),
        }
        if entry.get("in_kev") == "true":
            pending[k]["in_kev"] = "true"
    return {
        "schema": ALERT_STATE_SCHEMA_VERSION,
        "alerted_keys": alerted,
        "pending_high": pending,
    }


def save_alert_state_atomic(state_dir: Path, state: Mapping[str, Any]) -> Path:
    """Atomically persist CTO alert state with fsync and 0600 permissions."""
    state_path = state_dir / ALERT_STATE_FILENAME
    tmp_path: Path | None = None
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        serialized = json.dumps(state, sort_keys=True, indent=2) + "\n"
        fd, raw_tmp = tempfile.mkstemp(prefix=".alerted_keys.", suffix=".tmp", dir=str(state_dir))
        tmp_path = Path(raw_tmp)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, state_path)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
    except OSError as exc:
        raise AlertStateError(f"alert_state_write_failed:{type(exc).__name__}") from exc
    return state_path


def _prune_old_alerted_keys(alerted_keys: Mapping[str, str], *, now: datetime) -> dict[str, str]:
    cutoff = now - timedelta(days=_ALERTED_RETENTION_DAYS)
    kept: dict[str, str] = {}
    for key, ts in alerted_keys.items():
        try:
            iso = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
            parsed = datetime.fromisoformat(iso)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            if parsed.astimezone(UTC) >= cutoff:
                kept[key] = ts
        except ValueError:
            kept[key] = ts
    return kept


def _build_pending_entry(
    item: IntakeItem,
    verdict: TriageVerdict | None,
    *,
    now_iso: str,
    prior: PriorNewsState | None = None,
) -> dict[str, str]:
    summary = verdict.one_line_summary if verdict else item.title
    if item.in_kev and prior is not None and (prior.dropped or prior.judged):
        who = f" by {prior.judged_by}" if prior.judged_by else ""
        if prior.dropped:
            summary = f"New CISA KEV listing (previously judged dropped{who}; entry stays dropped): {summary}"
        else:
            prior_label = prior.urgency or prior.disposition or "reviewed"
            summary = f"New CISA KEV listing (previously judged {prior_label}{who}): {summary}"
    action = verdict.suggested_action if verdict else "Review in news store [proposal - awaiting security review]."
    entry: dict[str, str] = {
        "event_key": item.event_key,
        "collector": item.collector,
        "title": scrub_opsec_text(item.title, field_path="title"),
        "link": item.link,
        "summary": scrub_opsec_text(summary, field_path="summary"),
        "suggested_action": scrub_opsec_text(action, field_path="suggested_action"),
        "queued_at": now_iso,
    }
    if item.in_kev:
        entry["in_kev"] = "true"
    return entry


def alert_cto_if_high(
    items: Sequence[IntakeItem],
    verdicts: Mapping[str, TriageVerdict],
    *,
    dry_run: bool = False,
    publisher: CtoPublisher | None = None,
    state_dir: Path | None = None,
    now: datetime | None = None,
    prior_states: Mapping[str, PriorNewsState] | None = None,
) -> dict[str, Any]:
    """Send ONE concise Fleet Comms alert to claude-cto ONLY when unalerted HIGH-impact items exist.

    When ``state_dir`` is provided, unalerted HIGH payloads are atomically recorded in
    ``alerted_keys.json`` (``pending_high``) before publishing and moved to ``alerted_keys``
    only AFTER ``publisher`` succeeds, so publish failures are cleanly retried without
    duplicating already-alerted items.
    """
    current_now = (now or datetime.now(UTC)).astimezone(UTC)
    now_iso = current_now.isoformat().replace("+00:00", "Z")
    high_items = select_high_impact_items(items, verdicts)

    state: dict[str, Any] | None = None
    alerted_keys: dict[str, str] = {}
    pending_entries: dict[str, dict[str, str]] = {}

    if state_dir is not None:
        state = load_alert_state(state_dir)
        alerted_keys = dict(state["alerted_keys"])
        for key, entry in state["pending_high"].items():
            if key not in alerted_keys:
                pending_entries[key] = dict(entry)

    for item, verdict in high_items:
        prior = prior_states.get(item.event_key) if prior_states else None
        is_kev_reraise = item.in_kev and prior is not None and (prior.dropped or prior.judged)
        state_key = f"kev:{item.event_key}" if is_kev_reraise else item.event_key
        if state_key in alerted_keys or (item.in_kev and f"kev:{item.event_key}" in alerted_keys):
            continue
        pending_entries[state_key] = _build_pending_entry(item, verdict, now_iso=now_iso, prior=prior)

    if not pending_entries:
        return {"sent": False, "reason": "no_high_impact_items", "high_count": 0}

    day_stamp = current_now.strftime("%Y%m%d")
    keys_sorted = sorted(pending_entries.keys())
    display_keys = [pending_entries[k]["event_key"] for k in keys_sorted]
    digest = hashlib.sha256(",".join(keys_sorted).encode("utf-8")).hexdigest()[:12]
    idempotency_key = f"intake-high-{day_stamp}-{digest}"

    ordered_entries = [pending_entries[k] for k in keys_sorted]
    lines = [
        f"Daily intake HIGH-impact alert ({len(ordered_entries)} item(s), {day_stamp}):",
    ]
    for entry in ordered_entries[:10]:
        lines.append(
            f"- [{entry['collector']}] {entry['event_key']}: {scrub_opsec_text(entry['summary'])} "
            f"(action: {scrub_opsec_text(entry['suggested_action'])}) {entry['link']}"
        )
    if len(ordered_entries) > 10:
        lines.append(f"... plus {len(ordered_entries) - 10} more HIGH-impact item(s) in /api/news.")
    body = "\n".join(lines) + "\n"

    if dry_run:
        return {
            "sent": False,
            "reason": "dry_run",
            "high_count": len(ordered_entries),
            "event_keys": display_keys,
            "idempotency_key": idempotency_key,
            "preview": body,
        }

    # Durably record pending HIGH alerts BEFORE publish so a publish error or crash never drops them.
    if state_dir is not None:
        save_alert_state_atomic(
            state_dir,
            {
                "schema": ALERT_STATE_SCHEMA_VERSION,
                "alerted_keys": alerted_keys,
                "pending_high": pending_entries,
            },
        )

    pub = publisher or publish_fleet_message
    try:
        receipt = pub(body, idempotency_key)
    except Exception as exc:
        return {
            "sent": False,
            "reason": f"publish_failed:{type(exc).__name__}",
            "high_count": len(ordered_entries),
            "event_keys": display_keys,
            "idempotency_key": idempotency_key,
        }

    # Mark keys alerted ONLY AFTER publish succeeds.
    if state_dir is not None:
        for key in keys_sorted:
            alerted_keys[key] = now_iso
            if pending_entries[key].get("in_kev") == "true":
                alerted_keys[f"kev:{pending_entries[key]['event_key']}"] = now_iso
        pruned_alerted = _prune_old_alerted_keys(alerted_keys, now=current_now)
        save_alert_state_atomic(
            state_dir,
            {
                "schema": ALERT_STATE_SCHEMA_VERSION,
                "alerted_keys": pruned_alerted,
                "pending_high": {},
            },
        )

    return {
        "sent": True,
        "recipient": DEFAULT_CTO_RECIPIENT,
        "high_count": len(ordered_entries),
        "event_keys": display_keys,
        "idempotency_key": idempotency_key,
        "receipt": receipt,
    }
