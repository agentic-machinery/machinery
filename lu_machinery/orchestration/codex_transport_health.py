"""Bounded fresh-process health probe for the native Codex transport.

The probe deliberately launches a new ``codex exec`` process through the native runtime adapter.
Static config checks cannot detect server-side reserved-tool schema rejection.
The resulting receipt is sanitized, TTL-cached runtime state; it never stores
the prompt, model response, or raw error text.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import tomllib
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # run as a file: put the repository root on sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from lu_machinery.agent_runtime.errors import (
    AgentRuntimeError,
    AgentStalledError,
    AgentTimeoutError,
    AgentUnavailableError,
    RateLimitedError,
)
from lu_machinery.agent_runtime.result import Result
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import MachineryConfigError, state_root

SCHEMA_VERSION = "codex-transport-health.v2"
HEALTHY = "healthy"
DEGRADED = "degraded"
UNKNOWN = "unknown"
RESERVED_SCHEMA_FAILURE = "reserved_collaboration_schema"
EXPECTED_TOOL_NAMESPACE = "agents"
CONFIG_NOT_CONFIGURED = "config_not_configured"
INVALID_TOOL_NAMESPACE = "invalid_tool_namespace"
DEFAULT_TTL_SECONDS = 900
DEFAULT_TIMEOUT_SECONDS = 120
DEFAULT_MODEL = "gpt-6.2-sol"
# The cheapest effort models.gpt-6.2-sol.efforts offers; the launcher refuses low for Sol 6.2.
DEFAULT_EFFORT = "medium"

NativeInvoker = Callable[..., Result]


def _invoke_native(*args: Any, **kwargs: Any) -> Result:
    # Keep read-only receipt queries independent of the execution machinery.
    from lu_machinery.agent_runtime.runner import invoke

    return invoke(*args, **kwargs)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _isoformat_z(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def default_config_path() -> Path:
    """Locate the deployed Codex config using the native CLI's home selection."""
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"


def _tool_namespace_config(config_path: Path | None) -> tuple[str | None, str | None]:
    """Return the configured namespace and a typed failure if it cannot be used."""
    if config_path is None:
        config_path = default_config_path()
    try:
        config = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, CONFIG_NOT_CONFIGURED
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None, INVALID_TOOL_NAMESPACE
    features = config.get("features")
    if not isinstance(features, dict):
        return None, INVALID_TOOL_NAMESPACE
    multi_agent_v2 = features.get("multi_agent_v2")
    if not isinstance(multi_agent_v2, dict):
        return None, INVALID_TOOL_NAMESPACE
    value = multi_agent_v2.get("tool_namespace")
    namespace = str(value) if value else None
    return namespace, None if namespace == EXPECTED_TOOL_NAMESPACE else INVALID_TOOL_NAMESPACE


def _sanitized_namespace(namespace: str | None) -> str | None:
    if namespace in {EXPECTED_TOOL_NAMESPACE, "collaboration"}:
        return namespace
    return "other" if namespace else None


def load_receipt(receipt_path: Path | None = None) -> dict[str, Any] | None:
    if receipt_path is None:
        receipt_path = state_root() / "batch_state" / "runtime" / "codex-transport-health.json"
    try:
        payload = json_depth.loads(receipt_path.read_text(encoding="utf-8"), max_depth=512)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        return None
    return payload


def _write_receipt(receipt: dict[str, Any], receipt_path: Path) -> None:
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=receipt_path.parent,
            prefix=f".{receipt_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            json.dump(receipt, handle, indent=2, sort_keys=True)
            handle.write("\n")
            temporary_path = Path(handle.name)
        os.replace(temporary_path, receipt_path)
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def current_transport_health(
    *,
    receipt_path: Path | None = None,
    config_path: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return a sanitized read-only health snapshot; never launch a model."""
    checked_now = now or _utc_now()
    namespace, config_failure = _tool_namespace_config(config_path)
    config_status = DEGRADED if config_failure == INVALID_TOOL_NAMESPACE else UNKNOWN
    receipt = None if config_failure == CONFIG_NOT_CONFIGURED else load_receipt(receipt_path)
    if receipt is None:
        return {
            "schema_version": SCHEMA_VERSION,
            "status": config_status,
            "fresh": False,
            "failure_class": config_failure or "no_probe_receipt",
            "tool_namespace": _sanitized_namespace(namespace),
            "namespace_valid": namespace == EXPECTED_TOOL_NAMESPACE,
            "checked_at": None,
            "expires_at": None,
            "age_seconds": None,
            "source": "receipt",
        }

    checked_at = _parse_datetime(receipt.get("checked_at"))
    expires_at = _parse_datetime(receipt.get("expires_at"))
    fresh = bool(expires_at and checked_now <= expires_at)
    status = str(receipt.get("status") or UNKNOWN)
    if status not in {HEALTHY, DEGRADED, UNKNOWN}:
        status = UNKNOWN
    if not fresh:
        status = UNKNOWN
    if config_failure:
        status = config_status

    age_seconds = None
    if checked_at is not None:
        age_seconds = max(0, int((checked_now - checked_at).total_seconds()))

    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "fresh": fresh,
        "failure_class": config_failure or (receipt.get("failure_class") if fresh else "stale_probe_receipt"),
        "tool_namespace": _sanitized_namespace(namespace),
        "namespace_valid": namespace == EXPECTED_TOOL_NAMESPACE,
        "checked_at": receipt.get("checked_at"),
        "expires_at": receipt.get("expires_at"),
        "age_seconds": age_seconds,
        "model": receipt.get("model"),
        "effort": receipt.get("effort"),
        "source": "receipt",
    }


def _classify_failure(output: str) -> str:
    combined = output.lower()
    if "collaboration.spawn_agent" in combined and "reserved for use by this model" in combined:
        return RESERVED_SCHEMA_FAILURE
    if "rate limited" in combined or "usage limit" in combined:
        return "codex_rate_limited"
    if "timeout" in combined or "timed out" in combined or "stalled" in combined:
        return "fresh_codex_probe_timeout"
    if "unavailable" in combined or "not found" in combined:
        return "codex_cli_unavailable"
    return "fresh_codex_probe_failed"


def _receipt(
    *,
    status: str,
    checked_at: datetime,
    ttl_seconds: int,
    model: str,
    effort: str,
    task_id: str,
    failure_class: str | None,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "status": status,
        "checked_at": _isoformat_z(checked_at),
        "expires_at": _isoformat_z(checked_at + timedelta(seconds=ttl_seconds)),
        "model": model,
        "effort": effort,
        "task_id": task_id,
        "failure_class": failure_class,
        "source": "fresh_native_probe",
    }


def probe_codex_transport(
    *,
    receipt_path: Path | None = None,
    config_path: Path | None = None,
    runtime_repo_root: Path | None = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    model: str = DEFAULT_MODEL,
    effort: str = DEFAULT_EFFORT,
    force_fresh: bool = False,
    now: datetime | None = None,
    invoker: NativeInvoker = _invoke_native,
) -> dict[str, Any]:
    """Probe one genuinely fresh Codex worker or reuse an unexpired receipt."""
    if receipt_path is None:
        receipt_path = state_root() / "batch_state" / "runtime" / "codex-transport-health.json"
    checked_now = now or _utc_now()
    if not force_fresh:
        cached = current_transport_health(
            receipt_path=receipt_path,
            config_path=config_path,
            now=checked_now,
        )
        if cached["fresh"] and cached.get("model") == model and cached.get("effort") == effort:
            return cached

    _, config_failure = _tool_namespace_config(config_path)
    task_id = f"codex-transport-probe-{uuid.uuid4().hex[:12]}"
    if config_failure:
        if config_failure != CONFIG_NOT_CONFIGURED:
            receipt = _receipt(
                status=DEGRADED,
                checked_at=checked_now,
                ttl_seconds=ttl_seconds,
                model=model,
                effort=effort,
                task_id=task_id,
                failure_class=config_failure,
            )
            _write_receipt(receipt, receipt_path)
        return current_transport_health(
            receipt_path=receipt_path,
            config_path=config_path,
            now=checked_now,
        )

    sentinel = f"CODEX-TRANSPORT-OK-{uuid.uuid4().hex}"
    prompt = f"Transport health probe. Return exactly this sentinel and nothing else: {sentinel}"
    if runtime_repo_root is None:
        runtime_repo_root = state_root()
    try:
        result = invoker(
            "codex",
            prompt,
            mode="read-only",
            cwd=runtime_repo_root,
            model=model,
            effort=effort,
            task_id=task_id,
            session_id=None,
            tool_config=None,
            entrypoint="codex-transport-health",
            hard_timeout=timeout_seconds,
        )
        # Native recovery is legitimate only when the adapter proves terminal
        # completion for this invocation. Never treat a partial file or prompt
        # echo as success; rely on Result.ok, then verify the exact final nonce.
        identity_matches = (
            result.agent == "codex"
            and result.model == model
            and result.effort == effort
            and not (result.substitution or {}).get("substituted")
        )
        if (
            result.ok
            and not result.rate_limited
            and not result.stalled
            and identity_matches
            and result.response.strip() == sentinel
        ):
            status = HEALTHY
            failure_class = None
        else:
            status = DEGRADED
            if result.rate_limited:
                failure_class = "codex_rate_limited"
            elif result.stalled:
                failure_class = "fresh_codex_probe_timeout"
            elif not identity_matches:
                failure_class = "native_probe_identity_mismatch"
            else:
                failure_class = _classify_failure(result.stderr_excerpt or "")
    except (AgentTimeoutError, AgentStalledError):
        status = DEGRADED
        failure_class = "fresh_codex_probe_timeout"
    except RateLimitedError:
        status = DEGRADED
        failure_class = "codex_rate_limited"
    except (AgentUnavailableError, OSError):
        status = DEGRADED
        failure_class = "codex_cli_unavailable"
    except ValueError:
        status = DEGRADED
        failure_class = "invalid_native_probe_configuration"
    except AgentRuntimeError as error:
        status = DEGRADED
        failure_class = _classify_failure(str(error))

    receipt = _receipt(
        status=status,
        checked_at=checked_now,
        ttl_seconds=ttl_seconds,
        model=model,
        effort=effort,
        task_id=task_id,
        failure_class=failure_class,
    )
    _write_receipt(receipt, receipt_path)
    return current_transport_health(
        receipt_path=receipt_path,
        config_path=config_path,
        now=checked_now,
    )


def _exit_code(status: str) -> int:
    if status == HEALTHY:
        return 0
    if status == DEGRADED:
        return 3
    return 4


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    status = subparsers.add_parser("status", help="Read the cached probe receipt")
    status.add_argument("--receipt", type=Path, default=None)
    status.add_argument("--config", type=Path, default=None, help="default: the deployed Codex config")
    status.add_argument("--json", action="store_true")

    probe = subparsers.add_parser("probe", help="Run or reuse a fresh-process probe")
    probe.add_argument("--receipt", type=Path, default=None)
    probe.add_argument("--config", type=Path, default=None, help="default: the deployed Codex config")
    probe.add_argument("--ttl-seconds", type=int, default=DEFAULT_TTL_SECONDS)
    probe.add_argument("--timeout-seconds", type=int, default=DEFAULT_TIMEOUT_SECONDS)
    probe.add_argument("--model", default=DEFAULT_MODEL)
    probe.add_argument("--effort", default=DEFAULT_EFFORT)
    probe.add_argument("--fresh", action="store_true")
    probe.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        args.config = args.config or default_config_path()
        if args.receipt is None:
            args.receipt = state_root() / "batch_state" / "runtime" / "codex-transport-health.json"
    except MachineryConfigError as exc:
        raise SystemExit(f"codex transport health: {exc}") from None
    if args.command == "status":
        result = current_transport_health(
            receipt_path=args.receipt,
            config_path=args.config,
        )
    else:
        if args.ttl_seconds < 1 or args.timeout_seconds < 1:
            raise SystemExit("ttl-seconds and timeout-seconds must be positive")
        result = probe_codex_transport(
            receipt_path=args.receipt,
            config_path=args.config,
            ttl_seconds=args.ttl_seconds,
            timeout_seconds=args.timeout_seconds,
            model=args.model,
            effort=args.effort,
            force_fresh=args.fresh,
        )

    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print(
            f"status={result['status']} fresh={str(result['fresh']).lower()} "
            f"failure_class={result.get('failure_class') or 'none'}"
        )
    return _exit_code(str(result["status"]))


if __name__ == "__main__":
    raise SystemExit(main())
