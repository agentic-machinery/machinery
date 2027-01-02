"""Fleet alert channel and stream lease-holder lookup."""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from pathlib import Path

from lu_machinery import agent_identity
from lu_machinery.fleet_comms.authority import _registered_recipients
from lu_machinery.orchestration.issue_stream_audit import load_registry
from lu_machinery.orchestration.launcher_aliases import load_launcher_bindings
from lu_machinery.session_streams.db import SessionStreamDatabase
from lu_machinery.session_streams.model import parse_timestamp

logger = logging.getLogger(__name__)

ALERT_CHANNEL = "fleet-comms"


def _active_lease_holder(stream_epic: str, *, session_db: Path, now: datetime) -> str | None:
    """Return the non-expired stream holder, without creating a session DB."""
    if not session_db.is_file():
        return None
    try:
        database = SessionStreamDatabase(session_db)
        with database.connect(read_only=True) as conn:
            row = conn.execute(
                """
                SELECT l.holder_agent, l.expires_at
                FROM stream_leases AS l
                JOIN sessions AS s ON s.stream_id = l.stream_id
                    AND s.session_id = l.session_id
                WHERE l.stream_id = ?
                  AND l.state = 'active'
                  AND s.state IN ('open', 'rolling')
                """,
                (f"epic:{stream_epic}",),
            ).fetchone()
    except (OSError, sqlite3.Error, ValueError) as exc:
        logger.error("bottleneck alerts: lease lookup failed for epic %s: %s", stream_epic, exc)
        return None
    if row is None:
        return None
    try:
        expires_at = parse_timestamp(str(row["expires_at"]))
    except ValueError:
        logger.error("bottleneck alerts: invalid lease expiry for epic %s", stream_epic)
        return None
    holder = str(row["holder_agent"] or "")
    if expires_at <= now:
        return None
    registered = _registered_recipients()
    if holder in registered:
        return holder
    if holder not in agent_identity.STATIC_VALID_AGENTS:
        return None
    try:
        streams = {name for name, epics in load_registry().items() if int(stream_epic) in epics}
        lanes = {lane for stream, lane in load_launcher_bindings().values() if stream in streams}
        candidates = {f"{holder}-{lane}" for lane in (lanes or streams)} & registered
    except Exception as exc:
        logger.error("bottleneck alerts: holder recipient lookup failed for epic %s: %s", stream_epic, exc)
        return None
    return next(iter(candidates)) if len(candidates) == 1 else None
