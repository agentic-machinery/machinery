"""Operator model pauses and plan-headroom stops for new dispatches.

The operator policy lives in ``model-pause.json`` in the home directory's machinery user config
directory (``lu_machinery.common.user_config``; override with ``LU_MODEL_PAUSE_FILE``). It applies to NEW dispatches and
review selections only; running work is never touched.

    {
      "pauses": [
        {"pattern": "claude-opus-*", "until": "2026-10-12T07:00:00Z",
         "reason": "operator: no Opus until the weekly reset"}
      ],
      "headroom": [
        {"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 87}
      ],
      "prefers": [
        {"pattern": "gpt-6.2-sol", "until": "2026-10-12T07:00:00Z", "reason": "spend this pool first"}
      ]
    }

``pauses``: a model matching ``pattern`` (fnmatch, on the requested id and its
catalog id) is refused until ``until`` (explicit-UTC ISO). After that time the
entry is inert, so the pause lifts by itself at the reset.

``headroom``: a model matching ``pattern`` is refused while the lane's weekly
plan usage (routing-budget) is at or above ``max_weekly_used_pct``. The
``claude`` lane's usage is the meter of the account the claude seat runs as,
which every reader names (``account_used_pct``, #10619, #10630). An AGY seat
also stops ``claude-*`` models on ``agents.gemini.claude_gpt_windows`` (the
five-hour window and the weekly window). Unknown or stale usage refuses
models matching a headroom entry.

``prefers``: until ``until``, the reviewer resolver takes a matching candidate
first among candidates of equal fit and quality tier. It never admits one.

A missing file means no pauses. A malformed one (every pause and preference
needs a ``pattern`` and an ``until``) keeps the last good policy and sends one
Fleet Comms alert per rejected version; with no last good policy it refuses.
``python -m lu_machinery.agent_runtime.model_pause`` prints the policy in force.
"""

from __future__ import annotations

import argparse
import fnmatch
import functools
import http.client
import json
import math
import os
import re
import time
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lu_machinery.agent_runtime.mechanical_admission import MechanicalAdmissionRefused
from lu_machinery.common import json_depth, user_config
from lu_machinery.orchestration.task_record_store import REVIEW_TASK_FLAG_FIELDS

if TYPE_CHECKING:
    from lu_machinery.fleet.claude_account_lane import ClaudeAccount

POLICY_FILE_NAME = "model-pause.json"
ROLE_POLICY_FILE_NAME = "model-roles.json"


def _home_config_path(name: str) -> Path:
    """``name`` in the home directory's user config directory, never ``$XDG_CONFIG_HOME``.

    These policies have always lived under the home directory, so a process with a private config root
    (a provider's own ``XDG_CONFIG_HOME``) still sees the operator's pauses and role bans.
    """
    return user_config.config_path(name, {"HOME": str(Path.home())})


def _moved_home_entry(path: Path, name: str) -> Path | None:
    """The new entry when ``path`` is the old one and a host move has just renamed it (user_config)."""
    return user_config.moved_entry(path, name, {"HOME": str(Path.home())})


def _overridden(*names: str) -> bool:
    """True when one of these variables chose the file: an explicit file is never redirected to another one."""
    return any(os.environ.get(name) for name in names)


class ModelPausedRefused(MechanicalAdmissionRefused):
    """A requested model is paused by operator policy or out of plan headroom."""


class ModelRoleRefused(ModelPausedRefused):
    """A role ban, unpaired trial or invalid CTO role policy refused admission."""


def role_policy_path() -> Path:
    """``LU_MODEL_ROLES_FILE``, else beside an overridden pause policy, else the user config file."""
    if override := os.environ.get("LU_MODEL_ROLES_FILE"):
        return Path(override).expanduser()
    if pause := os.environ.get("LU_MODEL_PAUSE_FILE"):
        return Path(pause).expanduser().with_name(ROLE_POLICY_FILE_NAME)
    return _home_config_path(ROLE_POLICY_FILE_NAME)


def normalize_role(role: str) -> str:
    value = role.strip().lower()
    return {
        "implementation": "authoring", "author": "authoring", "coding": "authoring",
        "driver": "driving", "orchestration": "driving", "orchestrator": "driving",
        "advisory": "advice", "advisor": "advice", "consult": "advice",
        "reviewer": "review", "critique": "review",
    }.get(value, value)


def dispatch_roles(record: Mapping[str, Any], *, review: bool = False) -> frozenset[str]:
    """Infer activity as well as keeping the explicitly named role."""
    roles = {normalize_role(str(record["research_role"]))} if record.get("research_role") else set()
    if review or record.get("type") == "review" or any(record.get(field) for field in (
        *REVIEW_TASK_FLAG_FIELDS, "review_mode", "risk", "language_lane", "subject_seat", "subject_family",
        "review_subject_seats", "review_subject_families",
    )):
        roles.add("review")
    if record.get("advisory_role"):
        roles.add("advice")
    if record.get("mode") == "workspace-write":
        roles.add("authoring")
    return frozenset(roles)


def load_role_policy(path: Path | None = None) -> dict[str, Any]:
    """Missing means no role controls; unreadable (a dangling link too) or malformed fails closed."""
    target = path or role_policy_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        if path is None and not _overridden("LU_MODEL_ROLES_FILE", "LU_MODEL_PAUSE_FILE") and (
            moved := _moved_home_entry(target, ROLE_POLICY_FILE_NAME)
        ) is not None:
            return load_role_policy(moved)
        if not user_config.absent(target):
            raise ModelRoleRefused("MODEL_ROLE_POLICY_INVALID: role policy cannot be read") from None
        return {"bans": [], "trials": []}
    except OSError:
        raise ModelRoleRefused("MODEL_ROLE_POLICY_INVALID: role policy cannot be read") from None
    try:
        return _validate_role_policy(json_depth.loads(raw, max_depth=512))
    except (OSError, ValueError, TypeError, KeyError):
        raise ModelRoleRefused("MODEL_ROLE_POLICY_INVALID: role policy cannot be validated") from None


def _validate_role_policy(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or set(data) != {"bans", "trials"}:
        raise ValueError("invalid role policy")
    for kind in ("bans", "trials"):
        if not isinstance(data[kind], list):
            raise ValueError("invalid role entries")
        for entry in data[kind]:
            _validate_role_entry(entry)
    return data


def _validate_role_entry(entry: Any) -> None:
    from lu_machinery.review.model_catalog import canonical_model_id

    if not isinstance(entry, dict):
        raise ValueError("invalid role entry")
    for key in ("model", "reason", "decided_by"):
        if not isinstance(entry.get(key), str) or not entry[key].strip():
            raise ValueError("missing role decision field")
    if any(char in entry["model"] for char in "*?[]"):
        raise ValueError("role decisions name concrete models")
    if canonical_model_id(entry["model"]) != entry["model"]:
        raise ValueError("role decisions name concrete catalog identities")
    roles = entry.get("roles")
    if not isinstance(roles, list) or not roles or any(
        not isinstance(role, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", role) for role in roles
    ):
        raise ValueError("invalid roles")
    start, review = _utc(entry.get("start")), _utc(entry.get("review_date"))
    if start is None or review is None or start >= review:
        raise ValueError("invalid role decision dates")
    evidence = entry.get("evidence")
    if not isinstance(evidence, dict):
        raise ValueError("missing dispatch evidence")
    begin, end = _utc(evidence.get("window_start")), _utc(evidence.get("window_end"))
    if begin is None or end is None or begin > end or end > start:
        raise ValueError("invalid evidence window")
    runs = evidence.get("dispatch_records")
    if not isinstance(runs, list):
        raise ValueError("missing dispatch records")
    for run in runs:
        if not isinstance(run, dict) or not isinstance(run.get("task_id"), str) or not run["task_id"]:
            raise ValueError("invalid dispatch reference")
        if run["task_id"] not in entry["reason"]:
            raise ValueError("reason must cite dispatch records")
        if run.get("status") not in {
            "done", "failed", "timeout", "rate_limited", "cancelled", "crashed", "no_deliverable",
        }:
            raise ValueError("invalid dispatch status")
        duration = run.get("duration_s")
        if isinstance(duration, bool) or not isinstance(duration, int | float) or not math.isfinite(duration) or duration < 0:
            raise ValueError("invalid dispatch duration")
        if run.get("timeout_source") not in {"caller", "watchdog", "provider", "none", "unknown"}:
            raise ValueError("missing timeout source")
        if not isinstance(run.get("cause"), str) or not run["cause"].strip():
            raise ValueError("missing dispatch cause")
        if not isinstance(run.get("model_failure"), bool):
            raise ValueError("missing failure attribution")
        if run["model_failure"] and run["timeout_source"] in {"caller", "unknown"}:
            raise ValueError("caller limits and unknown causes do not establish model failure")
        recorded = role_dispatch_evidence(run["task_id"])
        if any(run.get(key) != recorded[key] for key in recorded):
            raise ValueError("dispatch evidence differs from its record")
        from lu_machinery.dispatcher import store

        task = store.read(run["task_id"])
        started = _utc(task.get("started_at"))
        if (not _names(entry["model"]).intersection(_names(str(task.get("model") or "")))
                or started is None or not begin <= started <= end):
            raise ValueError("dispatch evidence is outside this model's window")


def role_dispatch_evidence(task_id: str) -> dict[str, Any]:
    """Build evidence from the canonical dispatch record, including archived runs."""
    from lu_machinery.dispatcher import store

    task = store.read(task_id)
    source = "none"
    if task.get("status") == "timeout":
        source = {"hard_timeout": "caller", "stdout_silence_timeout": "watchdog",
                  "initial_response_timeout": "watchdog"}.get(task.get("kill_reason"), "unknown")
        if task.get("error") == "process deadline exceeded":
            source = "caller"
    elif task.get("status") == "cancelled":
        source = "caller"
    return {"task_id": task_id, "status": task.get("status"), "duration_s": task.get("duration_s"),
            "timeout_source": source, "cause": task.get("error") or str(task.get("status"))}


def role_refusal_reason(
    model: str | None, roles: Iterable[str], *, policy: Mapping[str, Any] | None = None,
    now: datetime | None = None, shadow: bool = False,
) -> str | None:
    """Role controls only restrict; a shadow never acquires gate authority."""
    try:
        policy = load_role_policy() if policy is None else _validate_role_policy(policy)
    except (OSError, ModelRoleRefused, ValueError, TypeError, KeyError):
        return "MODEL_ROLE_POLICY_INVALID: role policy cannot be validated"
    now = now or datetime.now(UTC)
    wanted = {normalize_role(role) for role in roles}
    for kind in ("bans", "trials"):
        for entry in policy[kind]:
            if (model and _names(model).intersection(_names(entry["model"]))
                    and _utc(entry["start"]) <= now < _utc(entry["review_date"])):
                if not wanted:
                    return f"MODEL_ROLE_REQUIRED: {model} needs an explicit dispatch role"
                matching = wanted.intersection(normalize_role(role) for role in entry["roles"])
                if matching and (kind == "bans" or not shadow):
                    code = "MODEL_ROLE_BANNED" if kind == "bans" else "MODEL_ROLE_TRIAL_SHADOW_REQUIRED"
                    return f"{code}: {model} is restricted for {','.join(sorted(matching))}"
    return None


def refuse_model_roles(model: str | None, roles: Iterable[str], *, shadow: bool = False) -> None:
    if reason := role_refusal_reason(model, roles, shadow=shadow):
        raise ModelRoleRefused(reason)


def policy_path() -> Path:
    """``LU_MODEL_PAUSE_FILE``, else the user config file."""
    if override := os.environ.get("LU_MODEL_PAUSE_FILE"):
        return Path(override).expanduser()
    return _home_config_path(POLICY_FILE_NAME)


def load_policy(path: Path | None = None) -> dict[str, Any]:
    """Missing means no pauses; a present file that cannot be read (a dangling link too) refuses.

    A malformed file keeps the last good policy and alerts; without one it refuses.
    """
    from lu_machinery.orchestration import dispatch_admission as settings

    target = path or policy_path()
    last_good = settings.last_good_path("model-pause", target, None)
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        if path is None and not _overridden("LU_MODEL_PAUSE_FILE") and (
            moved := _moved_home_entry(target, POLICY_FILE_NAME)
        ) is not None:
            return load_policy(moved)
        if not user_config.absent(target):
            raise ModelPausedRefused("MODEL_PAUSE_POLICY_UNREADABLE: pause policy cannot be read") from None
        if last_good is not None:  # the operator removed the policy: an older one must not come back
            settings.keep_last_good(last_good, None, lambda: user_config.absent(target))
        return {}
    except OSError:
        raise ModelPausedRefused("MODEL_PAUSE_POLICY_UNREADABLE: pause policy cannot be read") from None
    try:
        policy = _validate_policy(raw)
    except (ValueError, RecursionError) as exc:
        invalid = ModelPausedRefused(f"MODEL_PAUSE_POLICY_INVALID: {_policy_fault(exc)}")
        if last_good is None:
            raise invalid from None
        settings.report_rejected_settings(
            last_good, raw,
            f"{POLICY_FILE_NAME} was rejected: {_policy_fault(exc)}. The last good policy stays in force; "
            "without one every dispatch refuses. Fix the file.")
        try:
            return _validate_policy(last_good.read_bytes())
        except (OSError, ValueError, RecursionError):
            raise invalid from None
    if last_good is not None:
        settings.keep_last_good(last_good, raw, lambda: target.read_bytes() == raw)
    return policy


class _PolicyFault(ValueError):
    """The field that makes the pause policy malformed, without its value."""


def _policy_fault(exc: Exception) -> str:
    return str(exc) if isinstance(exc, _PolicyFault) else "it is not a readable JSON document"


def _validate_policy(raw: bytes) -> dict[str, Any]:
    """The policy in ``raw``. An entry may carry more fields than the ones read here."""
    data = json_depth.loads(raw.decode("utf-8"), max_depth=512)
    if not isinstance(data, dict) or not set(data) <= {"pauses", "headroom", "prefers"}:
        raise _PolicyFault("only the lists pauses, headroom and prefers are allowed")
    for kind, entries in data.items():
        if not isinstance(entries, list):
            raise _PolicyFault(f"{kind} is not a list")
        for index, entry in enumerate(entries):
            where = f"{kind}[{index}]"
            if not isinstance(entry, dict) or not isinstance(entry.get("pattern"), str) or not entry["pattern"]:
                raise _PolicyFault(f"{where} needs a pattern")
            if kind != "headroom":
                if _utc(entry.get("until")) is None:
                    raise _PolicyFault(f"{where} needs until, a UTC time")
                continue
            cap = _finite_pct(entry.get("max_weekly_used_pct"))
            if not isinstance(entry.get("lane"), str) or cap is None or not 0 <= cap <= 100:  # not-a-parameter: percent
                raise _PolicyFault(f"{where} needs a lane and max_weekly_used_pct from 0 to 100")
    return data


def _utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(None):
        return None
    return parsed


_NATIVE_CLAUDE_ALIASES = ("opus", "sonnet", "haiku", "fable")


def _newest_claude(family: str) -> str | None:
    """The concrete model a native Claude alias runs: the newest catalog id of that family."""
    try:
        from lu_machinery.review.model_catalog import load_model_catalog

        models = load_model_catalog().get("models") or {}
    except Exception:  # no catalog: the alias is matched by family name only
        return None
    prefix = f"claude-{family}-"

    def version(model_id: str) -> tuple[int, ...]:
        return tuple(int(part) for part in model_id[len(prefix) :].split("-") if part.isdigit())

    ids = [
        mid
        for mid, info in models.items()
        if isinstance(mid, str)
        and mid.startswith(prefix)
        and isinstance(info, dict)
        and info.get("family") == "anthropic"
    ]
    return max(ids, key=version) if ids else None


def _names(model: str) -> set[str]:
    names = {model}
    # Native Claude aliases ("opus", "sonnet[1m]") run that family's current
    # model: match them as such, so a family pause cannot be sidestepped.
    family = model.strip().lower().split("[", 1)[0]
    if family in _NATIVE_CLAUDE_ALIASES:
        names.add(f"claude-{family}-latest")
        concrete = _newest_claude(family)
        if concrete:
            names.add(concrete)
    try:
        from lu_machinery.review.model_catalog import canonical_model_id

        canonical = canonical_model_id(model)
        if canonical:
            names.add(str(canonical))
    except Exception:  # an unknown id is matched as given
        pass
    return names


def _matches(pattern: str, model: str) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for name in _names(model))


def _entries(policy: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    """The mapping entries of ``policy[key]``; any other shape is inert."""
    value = policy.get(key) if isinstance(policy, Mapping) else None
    if not isinstance(value, list):
        return []
    return [entry for entry in value if isinstance(entry, Mapping)]


def active_pause(
    model: str | None, policy: Mapping[str, Any], now: datetime, *, kind: str = "pauses",
) -> dict[str, Any] | None:
    """The unexpired pause (or, with ``kind="prefers"``, preference) that names ``model``."""
    if not model:
        return None
    for entry in _entries(policy, kind):
        if not isinstance(entry.get("pattern"), str):
            continue
        until = _utc(entry.get("until"))
        if until is None or now >= until:
            continue
        if _matches(entry["pattern"], model):
            return dict(entry)
    return None


def _monitor_base() -> str:
    """The Monitor base URL: DELEGATE_MONITOR_API, else the bridge client's default."""
    from lu_machinery.ai_agent_bridge.monitor_client import DEFAULT_BASE_URL

    return (os.environ.get("DELEGATE_MONITOR_API") or DEFAULT_BASE_URL).rstrip("/")


# AGY publishes on the gemini lane. Claude models on that seat draw
# claude_gpt_windows, not Gemini's own weekly percent and not the native plan.
AGY_CLAUDE_WINDOW_LANE = "agy_claude"
_AGY_CLAUDE_PROBE_LANE = "gemini"
_AGY_CLAUDE_WINDOW_KEYS = ("five_hour", "weekly")
_AGY_CLAUDE_WINDOW_CAP = 100
# AGY account b's Gemini meter: the routing budget's ``agy_accounts`` row (agy_accounts.AGY_ACCOUNT_POOLS),
# present only while the fleet has two AGY accounts.
AGY_B_GEMINI_LANE = "gemini:b"
_AGY_B_POOL = "agy:gemini:b"
# Account b's Claude/GPT windows: their own ``agy_accounts`` row (agy_accounts.AGY_CLAUDE_GPT_POOLS and
# AGY_CLAUDE_GPT_LANES), read from b's /usage probe, never account a's windows.
AGY_B_CLAUDE_WINDOW_LANE = "agy_claude:b"
_AGY_B_CLAUDE_POOL = "agy:claude_gpt:b"
_AGY_CLAUDE_LANES = frozenset({AGY_CLAUDE_WINDOW_LANE, AGY_B_CLAUDE_WINDOW_LANE})


def _agy_b_record(view: Mapping[str, Any], pool: str = _AGY_B_POOL) -> Mapping[str, Any]:
    accounts = view.get("agy_accounts")
    row = accounts.get(pool) if isinstance(accounts, Mapping) else None
    return row if isinstance(row, Mapping) else {}


def _agy_claude_record(view: Mapping[str, Any], lane: str) -> Mapping[str, Any]:
    """The record holding ``lane``'s Claude/GPT windows: account a's Gemini lane, or b's own Claude/GPT row."""
    from lu_machinery.fleet import claude_account_lane

    if lane == AGY_B_CLAUDE_WINDOW_LANE:
        return _agy_b_record(view, _AGY_B_CLAUDE_POOL)
    return claude_account_lane.other_lane_record(view, _AGY_CLAUDE_PROBE_LANE)


def _has_agy_claude_probe(view: Mapping[str, Any], lane: str) -> bool:
    """Whether ``view`` supplies AGY Claude/GPT window data (for either account), vs a minimal non-AGY stub."""
    for check_lane in (lane, AGY_CLAUDE_WINDOW_LANE, AGY_B_CLAUDE_WINDOW_LANE):
        info = _agy_claude_record(view, check_lane)
        if not info:
            continue
        if isinstance(info.get("claude_gpt_windows"), Mapping):
            return True
        probe = info.get("codexbar")
        if isinstance(probe, Mapping) and isinstance(probe.get("claude_gpt_windows"), Mapping):
            return True
    return False


def probe_timestamp_fresh(
    info: Mapping[str, Any] | None,
    *,
    now: datetime | None = None,
    max_age_s: float | None = None,
) -> bool:
    """Whether ``info``'s probe timestamp/age is still within ``max_age_s`` at ``now``.

    Revalidates a recorded ``fetched_at`` against the current clock so a saved routing-budget
    snapshot (e.g. ``--routing-snapshot-file``) cannot stay fresh past ``credit_max_age_s``
    even when its stored ``age_s`` was small at capture time.
    """
    from lu_machinery.fleet import credit_lane

    if not isinstance(info, Mapping):
        return False
    codexbar = info.get("codexbar")
    probe = codexbar if isinstance(codexbar, Mapping) else {}
    limit = max_age_s if max_age_s is not None else credit_lane.probe_max_age_s()
    current = now or datetime.now(UTC)
    raw_fetched = probe.get("fetched_at")
    if raw_fetched is None:
        raw_fetched = info.get("fetched_at")
    if raw_fetched is not None:
        parsed = credit_lane.utc_datetime(raw_fetched)
        if parsed is None:
            return False
        age = (current - parsed).total_seconds()
        return 0.0 <= age < limit
    raw_age = probe.get("age_s") if "age_s" in probe else info.get("age_s")
    if raw_age is not None:
        age_val = _finite_pct(raw_age)
        if age_val is None or not 0.0 <= age_val < limit:
            return False
    return True


def _fresh_probe_record(
    info: Mapping[str, Any] | None, *, now: datetime | None = None,
) -> Mapping[str, Any] | None:
    """The lane's codexbar block when the probe is fresh, else None.

    Missing, unknown, stale, over-age, or any freshness other than fresh is not a usable
    meter. This is the same rule as the weekly plan reading.
    """
    if not info or info.get("status") == "unknown":
        return None
    codexbar = info.get("codexbar")
    if not isinstance(codexbar, Mapping):
        return None
    if codexbar.get("stale") is not False or codexbar.get("freshness") != "fresh":
        return None
    if not probe_timestamp_fresh(info, now=now):
        return None
    return codexbar


def _finite_pct(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _window_used_pct(block: object) -> float | None:
    """Used percent for one window, or None when that window has no fresh number.

    A remaining percent at or below zero is exhaustion. A present ``used_pct``
    that is not a finite number makes the window unusable; remaining does not
    replace it. A present freshness value other than the string ``fresh`` does
    the same, as does a present ``remaining_pct`` that is not a finite number.
    A window that carries its own stale flag uses the fresh-probe rule: only
    ``stale`` exactly ``False`` is fresh.
    """
    if not isinstance(block, Mapping):
        return None
    if "stale" in block and block.get("stale") is not False:
        return None
    if "freshness" in block and block.get("freshness") != "fresh":
        return None
    remaining = _finite_pct(block.get("remaining_pct"))
    if "remaining_pct" in block and remaining is None:
        return None
    if "used_pct" in block:
        used = _finite_pct(block.get("used_pct"))
        if used is None:
            return None
        if remaining is not None and remaining <= 0:
            return 100.0
        return used
    if remaining is None:
        return None
    if remaining <= 0:
        return 100.0
    return 100.0 - remaining


def _agy_claude_windows_used_pct(
    view: Mapping[str, Any],
    keys: tuple[str, ...] = _AGY_CLAUDE_WINDOW_KEYS,
    lane: str = AGY_CLAUDE_WINDOW_LANE,
    *,
    now: datetime | None = None,
) -> float | None:
    """The stricter fresh AGY Claude window of ``keys`` on ``lane``'s account, or None when the reading is unusable.

    Every window read must be a fresh number. Admission reads both the five-hour
    and the weekly window; the headroom stop then compares that used percent with its cap.
    """
    info = _agy_claude_record(view, lane)
    if _fresh_probe_record(info, now=now) is None:
        return None
    windows = info.get("claude_gpt_windows")
    if not isinstance(windows, Mapping):
        probe = info.get("codexbar")
        windows = probe.get("claude_gpt_windows") if isinstance(probe, Mapping) else None
    if not isinstance(windows, Mapping):
        return None
    readings = [_window_used_pct(windows.get(key)) for key in keys]
    if any(reading is None for reading in readings):
        return None
    return max(readings)


_UNIX_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _reset_instant(value: object) -> datetime | None:
    """A window ``resets_at`` as an instant, or None.

    Accepts what the Monitor producers emit (``subscription_usage._parse_resets_at_any``):
    an ISO-8601 string (no offset means UTC) or epoch seconds or milliseconds.
    Timestamps at or before the Unix epoch (e.g. protobuf zero ``1970-01-01T00:00:00Z``
    or ``0``) mean no reset was reported and return ``None``.
    """
    if isinstance(value, bool):
        return None
    parsed: datetime | None = None
    if isinstance(value, int | float):
        try:
            seconds = float(value)
        except OverflowError:
            return None
        if not math.isfinite(seconds) or seconds <= 0:
            return None
        if seconds > 1e12:
            seconds /= 1000.0
        try:
            parsed = datetime.fromtimestamp(seconds, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str):
        try:
            raw = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            parsed = raw.replace(tzinfo=UTC) if raw.tzinfo is None else raw.astimezone(UTC)
        except (OverflowError, ValueError):
            return None
    if parsed is None or parsed <= _UNIX_EPOCH:
        return None
    return parsed


def _window_reset_passed(block: object, now: datetime) -> bool:
    """True when this window's ``resets_at`` is earlier than ``now``.

    A reading taken before its window reset describes the old window (#12467):
    it stays "fresh" for the probe's whole TTL, so freshness alone cannot retire
    it. A window with no usable ``resets_at`` carries no such evidence.
    """
    reset = _reset_instant(block.get("resets_at") if isinstance(block, Mapping) else None)
    return reset is not None and reset < now


def _reading_window_passed(
    view: Mapping[str, Any],
    lane: str,
    account: ClaudeAccount | None,
    now: datetime,
    agy_keys: tuple[str, ...] = _AGY_CLAUDE_WINDOW_KEYS,
) -> bool:
    """True when a window that ``routing_budget_used_pct`` would read has reset before ``now``."""
    from lu_machinery.fleet import claude_account_lane

    if lane in _AGY_CLAUDE_LANES:
        info = _agy_claude_record(view, lane)
        windows = info.get("claude_gpt_windows")
        if not isinstance(windows, Mapping):
            probe = info.get("codexbar")
            windows = probe.get("claude_gpt_windows") if isinstance(probe, Mapping) else None
        if not isinstance(windows, Mapping):
            return False
        return any(_window_reset_passed(windows.get(key), now) for key in agy_keys)
    if lane == "claude" and account is not None:
        from lu_machinery.agent_runtime.attempt_boundary import DEFAULT_CLAUDE_ACCOUNT

        rows = view.get("claude_accounts")
        key = f"claude:{account.label}"
        # Only an absent default row can use the lane's percentage and reset.
        if isinstance(rows, Mapping) and key in rows:
            row = rows[key]
            return isinstance(row, Mapping) and _window_reset_passed(row.get("weekly"), now)
        if account.label != DEFAULT_CLAUDE_ACCOUNT:
            return False
        agents = view.get("agents")
        info = agents.get(lane) if isinstance(agents, Mapping) else None
    elif lane in {"codex:a", "codex:b"}:
        accounts = view.get("codex_accounts")
        info = accounts.get(lane, {}) if isinstance(accounts, Mapping) else {}
    elif lane == AGY_B_GEMINI_LANE:
        info = _agy_b_record(view)
    else:
        info = claude_account_lane.other_lane_record(view, lane)
    probe = info.get("codexbar") if isinstance(info, Mapping) else None
    if not isinstance(probe, Mapping):
        return False
    return _window_reset_passed({"resets_at": probe.get("weekly_resets_at")}, now)


_MONITOR_READ_TIMEOUT_S = 5.0
# Covers a whole restart: stop to first routing-budget answer measured 32-68 s over 13 restarts
# (2026-11-14/15; drain, start, cold fill), plus one attempt so the attempt in flight at the fill lands.
_MONITOR_READY_WAIT_S = 75.0
_MONITOR_RETRY_PAUSE_S = 1.0
_MONITOR_DOWN_MEMO_S = 30.0  # after one spent wait, later reads in this process do one 3 s attempt, not another wait
TELEMETRY_READ_TIMEOUT_S = 2.0  # a telemetry read is one attempt: it never waits for readiness
_monitor_wait_spent_at: float | None = None


class MonitorUnavailable(Exception):
    """The Monitor routing-budget did not answer: a transport failure, not a missing usage reading."""


def _bound_routing_view(account: ClaudeAccount | None, *, ready_wait: bool = True) -> Mapping[str, Any] | None:
    """The routing-budget bound to ``account``; None when the answer has no readable snapshot.

    Raises :class:`MonitorUnavailable` when the Monitor is unreachable, times
    out, fails the request or truncates its answer. ``ready_wait=False`` is a
    telemetry read: one attempt bounded by ``TELEMETRY_READ_TIMEOUT_S``, and
    the admission down memo is neither read nor written.
    """
    from lu_machinery.fleet import claude_account_lane

    base = _monitor_base()
    # A Monitor that has just restarted may refuse, time out or answer 5xx while its first
    # routing-budget snapshot fills (#12512). Wait a bounded time for readiness; past the
    # bound the read is still MonitorUnavailable, so an unknown reading never admits.
    # One resolver walk reads once per candidate: a wait already spent on a dead Monitor is not repeated.
    global _monitor_wait_spent_at
    spent = _monitor_wait_spent_at
    waited_recently = spent is not None and time.monotonic() - spent < _MONITOR_DOWN_MEMO_S
    deadline = time.monotonic() + (0.0 if waited_recently or not ready_wait else _MONITOR_READY_WAIT_S)
    timeout = TELEMETRY_READ_TIMEOUT_S if not ready_wait else 3.0 if waited_recently else _MONITOR_READ_TIMEOUT_S
    while True:
        try:
            with urllib.request.urlopen(f"{base}/api/state/routing-budget", timeout=timeout) as resp:
                data = json_depth.load(resp, max_depth=512)
            if ready_wait:
                _monitor_wait_spent_at = None
            break
        except (OSError, http.client.HTTPException):
            if time.monotonic() + _MONITOR_RETRY_PAUSE_S >= deadline:
                if ready_wait and not waited_recently:
                    _monitor_wait_spent_at = time.monotonic()
                raise MonitorUnavailable from None
            time.sleep(_MONITOR_RETRY_PAUSE_S)
        except ValueError:
            return None  # answered, but not a readable snapshot: no usable reading
    if not isinstance(data, dict):
        return None
    # Bound where it enters (#10770): the claude lane is only ever ``account``'s meter; with no account, none.
    return claude_account_lane.bind_snapshot(data, account=account or claude_account_lane.no_claude_account())


def _routing_budget_used_pct_from_view(
    lane: str,
    *,
    account: ClaudeAccount | None,
    view: Mapping[str, Any],
    now: datetime | None = None,
) -> float | None:
    """Read ``lane``'s usage directly from an already-fetched routing-budget ``view``."""
    from lu_machinery.fleet import claude_account_lane

    if account is not None:
        claude_account_lane.require_account(account)
    elif lane == "claude":
        return None
    bound_view = claude_account_lane.bind_snapshot(
        view, account=account or claude_account_lane.no_claude_account()
    )
    return _used_pct_from_view(bound_view, lane, account, now or datetime.now(UTC))


def _is_revalidating_claude_row(view: Mapping[str, Any], account: ClaudeAccount | None) -> bool:
    """True when ``account``'s row is temporarily withheld as ``not_probed`` while Monitor revalidates."""
    if account is None or not account.resolved:
        return False
    rows = view.get("claude_accounts")
    row = rows.get(f"claude:{account.label}") if isinstance(rows, Mapping) else None
    if not isinstance(row, Mapping) or row.get("status") != "unknown":
        return False
    return row.get("reason_code") == "not_probed" or row.get("reason") == "not_probed"


def routing_budget_used_pct(
    lane: str,
    *,
    account: ClaudeAccount | None,
    now: datetime | None = None,
    view: Mapping[str, Any] | None = None,
) -> float | None:
    """Weekly plan usage for ``lane`` from the Monitor routing-budget (or an already-fetched ``view``), or None.

    ``account`` is required: the ``claude`` lane is that account's meter
    (``claude_account_lane.account_weekly_used_pct``), and None (no account
    named, for a structural check) reads the ``claude`` lane as unknown. Other
    lanes ignore it. ``agy_claude`` reads the fresh AGY Claude windows on the
    gemini lane; ``agy_claude:b`` reads account b's ``agy:claude_gpt:b`` row.
    Only a fresh probe reading counts, and a reading whose window
    ``resets_at`` is earlier than ``now`` (default: the current time) is the
    old window's and reads as unknown (#12467). A Monitor that does not
    answer raises :class:`MonitorUnavailable` instead of reading as unknown.
    """
    from lu_machinery.fleet import claude_account_lane

    if view is not None:
        return _routing_budget_used_pct_from_view(lane, account=account, view=view, now=now)
    if account is not None:
        claude_account_lane.require_account(account)
    elif lane == "claude":
        return None
    bound_view = _bound_routing_view(account)
    if bound_view is None:
        return None
    used = _used_pct_from_view(bound_view, lane, account, now or datetime.now(UTC))
    if used is None and lane == "claude" and _is_revalidating_claude_row(bound_view, account):
        # A warm routing-budget read withholds a label whose login or credential file just changed
        # as ``not_probed`` while Monitor revalidates in the background. Wait briefly for that
        # revalidation to settle before refusing a dispatch as unknown.
        deadline = time.monotonic() + _MONITOR_RETRY_PAUSE_S
        pause = _MONITOR_RETRY_PAUSE_S / 4.0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(pause, remaining))
            bound_view = _bound_routing_view(account)
            if bound_view is None:
                return None
            used = _used_pct_from_view(bound_view, lane, account, now or datetime.now(UTC))
            if used is not None or not _is_revalidating_claude_row(bound_view, account):
                break
    return used


_DEFAULT_ROUTING_BUDGET_USED_PCT = routing_budget_used_pct


def _used_pct_from_view(
    view: Mapping[str, Any],
    lane: str,
    account: ClaudeAccount | None,
    now: datetime,
    agy_keys: tuple[str, ...] = _AGY_CLAUDE_WINDOW_KEYS,
) -> float | None:
    """``lane``'s used percent from a routing-budget view already bound to ``account``, or None.

    ``agy_keys`` names the AGY Claude windows read; the stricter of them counts.
    """
    from lu_machinery.fleet import claude_account_lane

    if _reading_window_passed(view, lane, account, now, agy_keys):
        return None
    if lane == "claude" and account is not None:
        return claude_account_lane.account_weekly_used_pct(view, account=account)
    if lane in _AGY_CLAUDE_LANES:
        return _agy_claude_windows_used_pct(view, agy_keys, lane, now=now)
    if lane in {"codex:a", "codex:b"}:
        accounts = view.get("codex_accounts")
        info = accounts.get(lane, {}) if isinstance(accounts, Mapping) else {}
    elif lane == AGY_B_GEMINI_LANE:
        info = _agy_b_record(view)
    else:
        info = claude_account_lane.other_lane_record(view, lane)
    probe = _fresh_probe_record(info, now=now)
    if probe is None:
        return None
    value = probe.get("weekly_used_pct")
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    return None


def weekly_used_pct_reading(lane: str, *, account: ClaudeAccount | None) -> float | None:
    """Telemetry, never admission: ``lane``'s weekly plan usage from one Monitor read, or None.

    One request bounded by ``TELEMETRY_READ_TIMEOUT_S``, with no readiness wait, no retry and no write to the
    admission reader's down memo, so a reading never delays the work it describes. ``agy_claude`` reads only
    its weekly window. Every failure, including an unreachable Monitor, is None.
    """
    from lu_machinery.fleet import claude_account_lane

    if account is not None:
        claude_account_lane.require_account(account)
    elif lane == "claude":
        return None
    try:
        view = _bound_routing_view(account, ready_wait=False)
    except MonitorUnavailable:
        return None
    if view is None:
        return None
    return _used_pct_from_view(view, lane, account, datetime.now(UTC), agy_keys=("weekly",))


def account_used_pct(
    account: ClaudeAccount | None,
    *,
    view: Mapping[str, Any] | None = None,
) -> Callable[[str], float | None]:
    """The usage reader for work whose claude seat runs as ``account`` (#10619, #10630).

    Required: None names no account, so the claude lane then reads as unknown.
    When ``view`` is supplied (an already-fetched routing-budget snapshot),
    reads that snapshot directly instead of performing a live Monitor request,
    while preserving 2-arg ``routing_budget_used_pct(lane, account=...)``
    compatibility for downstream test stubs that wrap ``routing_budget_used_pct``.
    """
    if account is not None:
        from lu_machinery.fleet.claude_account_lane import require_account

        require_account(account)
    if view is None:
        return functools.partial(routing_budget_used_pct, account=account)

    def _read(lane: str, *, now: datetime | None = None) -> float | None:
        if routing_budget_used_pct is _DEFAULT_ROUTING_BUDGET_USED_PCT:
            return _routing_budget_used_pct_from_view(lane, account=account, view=view, now=now)
        if lane in _AGY_CLAUDE_LANES and _has_agy_claude_probe(view, lane):
            return _routing_budget_used_pct_from_view(lane, account=account, view=view, now=now)
        return routing_budget_used_pct(lane, account=account)

    return _read


def policy_for_seat(
    seat: str, *, review: bool = False, check_headroom: bool = True, plan_metered: bool = True,
    codex_account: str | None = None, agy_account: str | None = None,
) -> dict[str, Any]:
    """Keep pauses and only the headroom entries that fund this seat.

    Review admission protects the native Claude plan only. An AGY seat also
    stops ``claude-*`` models on that seat's Claude windows. Structural
    qualification and checks of unselected models omit headroom explicitly.
    ``plan_metered=False`` (a claude seat on an API-key account, which has no
    plan meter) omits the ``claude`` plan entries; its spend cap guards it.
    An AGY seat on account ``b`` meets every ``gemini`` entry on its own meter (``gemini:b``) and stops
    ``claude-*`` models on its own Claude windows (``agy_claude:b``).
    """
    from lu_machinery.agent_runtime.codex_accounts import resolve_codex_account_label

    codex_lane = ({"sub": "codex:a", "b-sub": "codex:b"}.get(resolve_codex_account_label(codex_account))
                  if seat == "codex" else None)
    policy = load_policy()
    headroom = [
        entry for entry in _entries(policy, "headroom")
        if check_headroom
        and (not review or entry.get("lane") == "claude")
        and (seat == "claude" or entry.get("lane") != "claude")
        and (plan_metered or entry.get("lane") != "claude")
        and (entry.get("lane") not in {"codex", "codex:a", "codex:b"}
             or (codex_lane is not None
                 and ("codex:a" if entry.get("lane") == "codex" else entry.get("lane")) == codex_lane))
    ]
    claude_lane = AGY_CLAUDE_WINDOW_LANE
    if seat == "agy" and agy_account is not None:
        from lu_machinery.agent_runtime.agy_accounts import resolve_agy_account_label

        if resolve_agy_account_label(agy_account) == "b":
            headroom = [{**entry, "lane": AGY_B_GEMINI_LANE} if entry.get("lane") == "gemini" else entry
                        for entry in headroom]
            claude_lane = AGY_B_CLAUDE_WINDOW_LANE
    if check_headroom and seat == "agy":
        headroom.append({
            "lane": claude_lane,
            "pattern": "claude-*",
            "max_weekly_used_pct": _AGY_CLAUDE_WINDOW_CAP,
        })
    return {**policy, "headroom": headroom}


def headroom_stop(
    model: str | None,
    policy: Mapping[str, Any],
    used_pct: Callable[[str], float | None],
) -> dict[str, Any] | None:
    if not model:
        return None
    for entry in _entries(policy, "headroom"):
        lane, pattern, cap = entry.get("lane"), entry.get("pattern"), entry.get("max_weekly_used_pct")
        if not (isinstance(lane, str) and isinstance(pattern, str) and isinstance(cap, int | float)):
            continue
        if not _matches(pattern, model):
            continue
        used = used_pct(lane)
        if used is None or not math.isfinite(used) or not 0 <= used <= 100:
            return {**entry, "used_pct": None}
        if used >= float(cap):
            return {**entry, "used_pct": used}
    return None


def refusal_reason(
    model: str | None,
    *,
    policy: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    used_pct: Callable[[str], float | None],
) -> str | None:
    policy = load_policy() if policy is None else policy
    if not policy or not model:
        return None
    now = now or datetime.now(UTC)
    # Public-safe codes only: reasons, times and usage stay in the private policy.
    if active_pause(model, policy, now):
        return f"MODEL_PAUSED: {model} is paused by operator policy"
    try:
        stop = headroom_stop(model, policy, used_pct)
    except MonitorUnavailable:
        return f"MODEL_HEADROOM_MONITOR_UNAVAILABLE: {model} usage was not read because the Monitor did not answer"
    if stop is not None and stop["used_pct"] is None:
        return f"MODEL_HEADROOM_USAGE_UNKNOWN: {model} has no fresh plan usage reading"
    if stop is not None:
        return f"MODEL_HEADROOM: {model} is held for plan headroom"
    return None


def refuse_paused_models(
    models: Iterable[str | None],
    *,
    policy: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    used_pct: Callable[[str], float | None],
) -> None:
    """Raise ``ModelPausedRefused`` for the first paused or out-of-headroom model.

    ``used_pct`` is required: :func:`account_used_pct` of the account the work's claude seat runs as.
    """
    wanted = [m for m in models if m]
    if not wanted:
        return
    policy = load_policy() if policy is None else policy
    if not policy:
        return
    for model in wanted:
        reason = refusal_reason(model, policy=policy, now=now, used_pct=used_pct)
        if reason:
            raise ModelPausedRefused(reason)


def main(argv: list[str] | None = None) -> int:
    """Print the pause policy in force, with the entries that apply now."""
    argparse.ArgumentParser(
        prog="python -m lu_machinery.agent_runtime.model_pause",
        description="Print the model pauses, headroom stops and preferences in force, as JSON.",
        epilog=f"Reads {POLICY_FILE_NAME}. Exit codes: 0 printed, 2 no usable policy. Related: #2798.",
    ).parse_args(argv)
    try:
        policy = load_policy()
    except ModelPausedRefused as exc:
        print(exc)
        return 2
    now = datetime.now(UTC)
    shown = {
        kind: [
            {**entry, "active": kind == "headroom" or now < (_utc(entry["until"]) or now)}
            for entry in _entries(policy, kind)
        ]
        for kind in ("pauses", "headroom", "prefers")
    }
    print(json.dumps(shown, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
