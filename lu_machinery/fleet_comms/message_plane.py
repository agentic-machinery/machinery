"""Message-plane mode resolution, authority-cutover verification, and status.

Modes (env ``FLEET_COMMS_MESSAGE_PLANE`` or config ``message_plane.default_mode``):

- ``off`` — legacy bridge unchanged
- ``shadow`` — shadow mode
- ``dual_write`` — dual-write mode
- ``authority`` — Fleet Comms SQLite/artifacts are the source of truth

Resolution: explicit raw → env → config default → off.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Literal

from lu_machinery.common import json_depth
from lu_machinery.common.jsonl import jsonl_lines as split_jsonl_lines
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.control_plane.storage import (
    Authority,
    ControlPlaneError,
    StoreId,
    assert_component_supported,
    resolve_authority,
)
from lu_machinery.control_plane.storage import connect as cp_connect
from lu_machinery.fleet_comms.artifacts import validate_plane_root
from lu_machinery.fleet_comms.opsec_store import COMMS_RESPONSE_SCHEMA_VERSION, store_descriptor
from lu_machinery.fleet_comms.paths import (
    DEFAULT_ROOT_REL,  # noqa: F401  # re-exported for compatibility
    ENV_ROOT,  # noqa: F401  # re-exported for compatibility
    default_plane_root,
)

logger = logging.getLogger(__name__)

PlaneMode = Literal["off", "shadow", "dual_write", "authority"]
ENV_MODE = "FLEET_COMMS_MESSAGE_PLANE"
ENV_TELEMETRY = "FLEET_COMMS_PLANE_TELEMETRY"
DEFAULT_TELEMETRY_NAME = Path("telemetry") / "plane-parity.jsonl"
_TELEMETRY_SUMMARY_LIMIT = 50

# M5: these components all participate in serving the authority plane.  The
# byte-plane alone is insufficient: accepting an authority flip while any of
# these seams is unavailable would only move the failure to a later request.
_AUTHORITY_CUTOVER_CAPABILITIES = (
    "artifact_store",
    "authority_service",
    "request_executor",
    "message_plane",
)

_CUTOVER_SCHEMA_VERSION_MISMATCH = "cutover_schema_version_mismatch"
_CUTOVER_SCHEMA_CHECKSUM_MISMATCH = "cutover_schema_checksum_mismatch"
_CUTOVER_CAPABILITY_MISSING = "cutover_required_capability_missing"


class AuthorityCutoverRefusedError(ControlPlaneError):
    """Fail-closed, OPSEC-safe refusal of an authority transfer.

    ``reason_code`` is the only value callers may surface.  The underlying
    database exception and target path remain chained for local diagnostics,
    never embedded in an operator-facing response.
    """

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


class InvalidPlaneModeError(ValueError):
    """An explicit or ``FLEET_COMMS_MESSAGE_PLANE`` mode value that names no plane mode."""


def plane_mode_failure(exc: ValueError) -> str:
    """Log line for a :func:`resolve_plane_mode` failure, naming its cause but never the value.

    Only :class:`InvalidPlaneModeError` means the mode value is wrong; any other
    ``ValueError`` comes from locating the configured default (``machinery_path``).
    """
    if isinstance(exc, InvalidPlaneModeError):
        return "invalid FLEET_COMMS_MESSAGE_PLANE value; reporting mode=invalid"
    return f"message plane default mode config unavailable ({type(exc).__name__}); reporting mode=invalid"


def _configured_default_plane_mode() -> PlaneMode:
    """Read message_plane.default_mode from fleet_communications.yaml (fail-open off).

    Uses this checkout's config path (not primary-only) so worktree PRs that
    change the default are testable before merge.
    """
    try:
        import yaml
    except ImportError:  # pragma: no cover
        return "off"

    cfg_path = machinery_path("config/fleet_communications.yaml")
    if not cfg_path.is_file():
        return "off"
    from lu_machinery.config_layer.loader import read_runtime_yaml

    try:
        data = read_runtime_yaml(cfg_path) or {}
    except (OSError, yaml.YAMLError, UnicodeError):
        # Fail-open to off: never crash plane-status on bad config.
        return "off"
    if not isinstance(data, dict):
        return "off"
    plane = data.get("message_plane") or {}
    if not isinstance(plane, dict):
        return "off"
    raw = plane.get("default_mode", "off")
    if raw is None:
        return "off"
    value = str(raw).strip().lower()
    if value in {"", "0", "false", "off", "disabled"}:
        return "off"
    if value in {"shadow", "dual_write", "authority"}:
        return value  # type: ignore[return-value]
    if value in {"dual-write", "dualwrite"}:
        return "dual_write"
    # Unknown config value: fail closed to off (do not invent modes).
    return "off"


def resolve_plane_mode(raw: str | None = None) -> PlaneMode:
    """Resolve plane mode: explicit raw → env → configured default → off."""
    if raw is not None:
        value = raw.strip().lower()
    else:
        env = os.environ.get(ENV_MODE)
        if env is None or not str(env).strip():
            return _configured_default_plane_mode()
        value = str(env).strip().lower()
    if value in {"", "0", "false", "off", "disabled"}:
        return "off"
    if value in {"shadow", "dual_write", "authority", "off"}:
        return value  # type: ignore[return-value]
    if value in {"dual-write", "dualwrite"}:
        return "dual_write"
    raise InvalidPlaneModeError(
        f"invalid FLEET_COMMS_MESSAGE_PLANE={value!r} "
        "(use off|shadow|dual_write|authority)"
    )


def default_parity_telemetry_path(root: Path | None = None) -> Path:
    """Optional parity JSONL path under the plane root (or env override)."""
    env = os.environ.get(ENV_TELEMETRY)
    if env:
        return Path(env).expanduser()
    base = root if root is not None else default_plane_root()
    return Path(base) / DEFAULT_TELEMETRY_NAME


def verify_authority_cutover(*, root: Path | None = None) -> None:
    """Verify the target schema and required seams before an authority flip.

    This is deliberately separate from liveness and cluster readiness: it is a
    one-shot, read-only admission check on the authority-transition path.  It
    never creates a database, applies migrations, or exposes target paths.
    """
    for component in _AUTHORITY_CUTOVER_CAPABILITIES:
        try:
            assert_component_supported(StoreId.FLEET_COMMS, component)
        except ControlPlaneError as exc:
            raise AuthorityCutoverRefusedError(_CUTOVER_CAPABILITY_MISSING) from exc

    # The present authority plane is SQLite-only.  Guard it explicitly before
    # constructing a URI so a per-store pg flip cannot be mistaken for a local
    # SQLite cutover target.
    if resolve_authority(StoreId.FLEET_COMMS) not in {Authority.SQLITE, Authority.SHADOW}:
        raise AuthorityCutoverRefusedError(_CUTOVER_CAPABILITY_MISSING)

    plane_root = validate_plane_root(root if root is not None else default_plane_root())
    db_path = plane_root / "comms.sqlite3"
    if not db_path.is_file():
        raise AuthorityCutoverRefusedError(_CUTOVER_SCHEMA_VERSION_MISMATCH)

    from lu_machinery.fleet_comms.migrations import CommsMigrationError, verify_applied_migrations

    try:
        # URI mode=ro both proves the target exists and prevents this gate from
        # becoming a schema initializer.
        conn = cp_connect(StoreId.FLEET_COMMS, path=db_path, read_only=True)
        try:
            verify_applied_migrations(conn)
        finally:
            conn.close()
    except CommsMigrationError as exc:
        reason = (
            _CUTOVER_SCHEMA_CHECKSUM_MISMATCH
            if "checksum" in str(exc)
            else _CUTOVER_SCHEMA_VERSION_MISMATCH
        )
        raise AuthorityCutoverRefusedError(reason) from exc
    except (OSError, sqlite3.Error, ControlPlaneError) as exc:
        raise AuthorityCutoverRefusedError(_CUTOVER_SCHEMA_VERSION_MISMATCH) from exc


def _read_applied_schema_version(db_path: Path) -> dict[str, Any]:
    """Read and validate the resolved authority's bounded migration receipts.

    File existence is not a successful read. PG never inspects the SQLite
    target; unknown existence stays null until a connection succeeds. No
    migration initializer or writer is used by this diagnostic.
    """
    from lu_machinery.control_plane.health import read_failure_code
    from lu_machinery.fleet_comms import migrations, pg_schema

    authority = resolve_authority(StoreId.FLEET_COMMS)
    schema_read_errors: tuple[type[Exception], ...] = (sqlite3.DatabaseError,)
    if authority is Authority.PG:
        import psycopg

        schema_read_errors += (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn)

    ledger = pg_schema if authority is Authority.PG else migrations
    known = {migration.version: migration for migration in ledger.MIGRATIONS}
    version = max(known, default=0)
    payload: dict[str, Any] = {
        "known_version": version,
        "applied_version": None,
        "applied_name": None,
        "db_exists": None,
        "authority": authority.value,
        "store": {
            **store_descriptor(
                kind="comms-plane",
                reachable=False,
                schema_versions={"known": version, "applied": None},
            ),
            "authority": authority.value,
        },
    }
    conn = None
    try:
        assert_component_supported(StoreId.FLEET_COMMS, "plane_status")
        if authority is not Authority.PG:
            payload["db_exists"] = db_path.is_file()
            if not payload["db_exists"]:
                payload["db_error"] = "sqlite_database_missing"
                return payload
        conn = cp_connect(StoreId.FLEET_COMMS, path=db_path, read_only=True, timeout=0.25)
        payload["db_exists"] = True
        if authority is Authority.PG:
            conn.execute("SET statement_timeout = 2000")
            table = pg_schema.PG_MIGRATION_TABLE
        else:
            deadline = time.monotonic() + 2.0
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            table = "comms_schema_migrations"
        # One extra row detects a future schema without loading an unbounded
        # ledger. Names/checksums in responses come only from validated code.
        rows = conn.execute(
            f"SELECT version, name, checksum FROM {table} ORDER BY version LIMIT {len(known) + 1}"
        ).fetchall()
        payload["store"]["reachable"] = True
        applied = {int(row[0]): (str(row[1]), str(row[2])) for row in rows}
        ledger._validate_applied_migrations(applied, known)
        if set(applied) != set(known) or len(rows) != len(known):
            payload["db_error"] = "schema_incompatible"
        else:
            payload["applied_version"] = version
            payload["applied_name"] = known[version].name if known else None
            payload["store"]["schema_versions"]["applied"] = version
    except (migrations.CommsMigrationError, pg_schema.PgSchemaError, ValueError, TypeError):
        payload["db_error"] = "schema_incompatible"
    except schema_read_errors:
        payload["db_error"] = "schema_read_failed"
    except Exception as exc:
        payload["db_error"] = read_failure_code(exc, authority)
        if payload["db_error"] == "authority_unsupported_component":
            payload["store"]["reachable"] = None
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                payload["store"]["reachable"] = False
                payload["db_error"] = "pg_probe_failed" if authority is Authority.PG else "sqlite_probe_failed"
    return payload


def _summarize_parity_telemetry(
    path: Path,
    *,
    limit: int = _TELEMETRY_SUMMARY_LIMIT,
) -> dict[str, Any]:
    """Read-only tail summary of plane parity JSONL (missing file is fine)."""
    telemetry_exists = path.is_file()
    summary: dict[str, Any] = {
        "store": store_descriptor(kind="parity-telemetry", reachable=telemetry_exists),
        "exists": telemetry_exists,
        "event_count": 0,
        "parity_ok_count": 0,
        "parity_fail_count": 0,
        "recent": [],
        "summary_window": limit,
    }
    if not path.is_file():
        return summary
    try:
        lines = split_jsonl_lines(path.read_text(encoding="utf-8"))
    except OSError:
        logger.exception("parity telemetry unreadable: %s", path)
        summary["read_error"] = "telemetry_read_failed"
        return summary
    events: list[dict[str, Any]] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            loaded = json_depth.loads(stripped, max_depth=512)
        except json.JSONDecodeError:
            continue
        if isinstance(loaded, dict):
            events.append(loaded)
    summary["event_count"] = len(events)
    ok = 0
    fail = 0
    for event in events:
        flag = event.get("parity_ok")
        if flag is True:
            ok += 1
        elif flag is False:
            fail += 1
    summary["parity_ok_count"] = ok
    summary["parity_fail_count"] = fail
    summary["recent"] = events[-limit:]
    return summary


def read_plane_status(
    *,
    repo_root: Path | None = None,
    root: Path | None = None,
    telemetry_path: Path | None = None,
    recent_limit: int = _TELEMETRY_SUMMARY_LIMIT,
) -> dict[str, Any]:
    """Read-only message-plane status for Monitor API (no writer side effects).

    Returns mode from ``FLEET_COMMS_MESSAGE_PLANE`` (default ``off``), schema
    migration version when the plane DB exists, and an optional parity telemetry
    summary when the JSONL file is present under batch_state (or env override).
    """
    mode_error: str | None = None
    try:
        mode: PlaneMode | str = resolve_plane_mode()
    except ValueError as exc:
        # Opaque code — do not echo exception / env value to HTTP clients.
        logger.warning(plane_mode_failure(exc))
        mode = "invalid"
        mode_error = "invalid_mode"

    plane_root = validate_plane_root(
        root if root is not None else default_plane_root(repo_root=repo_root)
    )
    db_path = plane_root / "comms.sqlite3"
    tele_path = (
        Path(telemetry_path)
        if telemetry_path is not None
        else default_parity_telemetry_path(plane_root)
    )

    schema = _read_applied_schema_version(db_path)
    payload: dict[str, Any] = {
        "response_schema_version": COMMS_RESPONSE_SCHEMA_VERSION,
        "mode": mode,
        "enabled": mode not in {"off", "invalid"},
        "read_only": True,
        "authority": schema["authority"],
        "store": schema["store"],
        "schema": schema,
        "parity_telemetry": _summarize_parity_telemetry(tele_path, limit=recent_limit),
    }
    if mode_error is not None:
        payload["mode_error"] = mode_error
    return payload
