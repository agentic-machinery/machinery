"""Advance the newest cut lu-machinery release through review, merge queue, and follow-up.

One invocation inspects the newest promoted release and performs at most one due step:
- record a settled, attested review of the exact present PR head through ``record_cf_verdict``;
- queue an approved, green PR through ``lu_machinery.publish pr-merge --match-head --expect-queue``;
- start ``release_cut post-release`` once the product adoption PR is merged;
- notify ``claude-cto`` once when both release PRs are merged ("ready to install") or when
  advancement stops on a blocking condition ("stopped").

Every step first requires release provenance: the tag's commit is on ``main``'s first-parent history
and equals the commit in the release notes, and the notes carry the asset digests. "Ready" also
requires the adopted product ``uv.lock`` to pin that wheel.

Every gate calls the existing machinery implementation rather than copying gate logic.
Any ambiguity, moved head, rejected or unreadable review, red check, or queue ejection stops
advancement for that release version and sends one message. A review start that admission defers, or a
review checkout that cannot be read, is tried again on the next runs first, up to a limit. A window cut that
admission refuses for now (``release_cut.EXIT_NOT_ADMITTED``) is tried again until its window closes.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import importlib.metadata
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from lu_machinery import release_cut, state_paths
from lu_machinery.common import json_depth, user_config
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.common.repo_root import configured_state_root, primary_root, project_interpreter
from lu_machinery.common.safe_open import UnsafeEntryError, safe_open_below
from lu_machinery.common.safe_unit_install import InstallError, open_unit_dir

if TYPE_CHECKING:
    from lu_machinery.review.review_lineage import ReviewRun

STATE_SCHEMA = "release-advance-state.v1"
CONFIG_FILE_NAME = "release_advance.json"
CONFIG_ENV = "LU_RELEASE_ADVANCE_CONFIG"
STATE_DIR_ENV = "LU_RELEASE_ADVANCE_STATE_DIR"
ALERT_SENDER = "release-advance"
ALERT_SOURCE = "release"
ALERT_RECIPIENT = release_cut.ALERT_RECIPIENT
HOLD_LABELS = frozenset({"needs-operator-go", "hold", "do-not-merge", "blocked"})
HOLD_TITLE_RE = re.compile(r"\[(?:needs operator go|hold)\]", re.IGNORECASE)

_CONFIG_MAX_BYTES = 64 * 1024
_STATE_MAX_BYTES = 2 * 1024 * 1024
_JSON_MAX_DEPTH = 64
_TAG_VERSION_RE = re.compile(r"^v((?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2})$")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA64_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_LINE_RE = re.compile(r"(?m)^- Commit: `([0-9a-f]{40})`\s*$")
_IDENTITY_LINE_RE = re.compile(r"(?m)^([0-9a-f]{64})  (\S+)\s*$")
_X_AGENT_TRAILER_RE = re.compile(r"(?m)^X-Agent:\s*(\S+)\s*$")
_SEMVER_RE = re.compile(r"^(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_PLACEHOLDER_RE = re.compile(r"\{([a-z0-9_]+)\}")
# release_cut.execute prints this line (through Cut.say) when its preflight skips and it exits 0.
_CUT_SKIP_LINE_RE = re.compile(r"(?m)^\[\d{2,}:\d{2}\] preflight: skip: (.*)$")
# release_cut._finish_cut prints this record (through Cut.say) when a cut stops; --no-alert then repeats it.
_CUT_STOP_RECORD_RE = re.compile(
    r"(?ms)^\[\d{2,}:\d{2}\] ((?:FAILED|DEFERRED) at .*?)(?=^\[\d{2,}:\d{2}\] alert suppressed |\Z)"
)
_ALLOWED_CONFIG_KEYS = frozenset({
    "enabled", "x_agent", "scheduled_cut", "windows_utc", "window_grace_minutes", "rollout",
})
_ALLOWED_ROLLOUT_KEYS = frozenset({"enabled", "canary", "main"})
_ALLOWED_TARGET_KEYS = frozenset({
    "name", "install_command", "health_command", "version_command", "rollback_command",
})
_INSTALL_PLACEHOLDERS = frozenset({"version", "previous_version", "wheel_sha256", "commit_sha"})
# verify_target and rollback_target only know the two versions; refuse the rest at load time.
_CHECK_PLACEHOLDERS = frozenset({"version", "previous_version"})
STAGE_CANARY = "canary"
STAGE_MAIN = "main"
_ACTIVE_REVIEW_STATUSES = frozenset({"spawning", "running"})
_SUPPORTED_TIERS = frozenset({"trivial", "low", "medium", "high", "critical"})
_READY_MERGE_STATES = frozenset({"CLEAN", "HAS_HOOKS"})
_PR_HEAD_KEYS = ("head", "red_ci_head", "review_dispatched_head", "review_retry_head", "queued_head", "merge_state_waiting_head")
# record_cf_verdict's refusal when it cannot read the reviewed repository's checkout.
_CHECKOUT_UNREADABLE = "review repository checkout unavailable"
_REQUIRED_ENV_CHECK = "LEARN_UKRAINIAN_DISPATCH_TASK_ID"


class AdvanceError(RuntimeError):
    """Base error for release advancement."""


class AdvanceConfigError(AdvanceError):
    """Configuration file is unreadable or invalid (fail closed)."""


class AdvanceStateError(AdvanceError):
    """Durable advancement state or lock failed safety/integrity checks."""


class AdvanceProbeError(AdvanceError):
    """Transient or environmental read error; caller should retry on the next tick."""


class AdvanceStopError(AdvanceError):
    """Blocking release condition: halt this version and notify the seat once."""

    def __init__(self, step: str, reason: str, *, rollback_status: str | None = None) -> None:
        super().__init__(f"{step}: {reason}")
        self.step = step
        self.reason = reason
        self.rollback_status = rollback_status


class AdvanceRetryError(AdvanceStopError):
    """A stop that may clear by itself: nothing was started or recorded, so the next run may try the step again."""

    def __init__(self, step: str, reason: str, *, cause: str) -> None:
        super().__init__(step, reason)
        self.cause = cause  # admission | checkout


@dataclass(frozen=True)
class RolloutTargetConfig:
    role: str
    name: str
    install_command: tuple[str, ...]
    health_command: tuple[str, ...]
    version_command: tuple[str, ...]
    rollback_command: tuple[str, ...]


@dataclass(frozen=True)
class RolloutConfig:
    enabled: bool = False
    canary: RolloutTargetConfig | None = None
    main: RolloutTargetConfig | None = None


_DISABLED_ROLLOUT = RolloutConfig()


@dataclass(frozen=True)
class AdvanceSettings:
    enabled: bool = True
    x_agent: str | None = None
    scheduled_cut: bool = False
    windows_utc: tuple[tuple[int, int], ...] = release_cut.SCHEDULED_RELEASE_WINDOWS_UTC
    window_grace_minutes: int = release_cut.SCHEDULED_WINDOW_GRACE_MINUTES
    rollout: RolloutConfig = _DISABLED_ROLLOUT


@dataclass(frozen=True)
class TargetHealthResult:
    healthy: bool
    observed_version: str | None
    detail: str = ""


@dataclass(frozen=True)
class RollbackOutcome:
    attempted: bool
    targets: tuple[str, ...]
    succeeded: bool
    previous_version: str
    detail: str


@dataclass(frozen=True)
class RolloutResult:
    status: str  # rolled_out | stopped
    stopped_step: str | None
    version: str
    previous_version: str
    canary_verified: bool
    main_verified: bool
    rollback: RollbackOutcome | None
    detail: str


@dataclass(frozen=True)
class ScheduledCutCandidate:
    head: str
    last_tag: str
    last_tag_commit: str
    baseline: str
    titles: tuple[str, ...]
    changed_paths: tuple[str, ...]
    versions: Mapping[str, str]
    tags: tuple[str, ...]
    runs: tuple[Mapping[str, object], ...]
    changelog: str


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    digest: str
    state: str = "uploaded"


@dataclass(frozen=True)
class ReleaseInfo:
    version: str
    tag: str
    prerelease: bool
    draft: bool
    body: str
    assets: tuple[ReleaseAsset, ...]


@dataclass(frozen=True)
class ReleaseDigests:
    version: str
    commit_sha: str
    wheel_sha256: str
    sdist_sha256: str
    sums_sha256: str


@dataclass(frozen=True)
class PullRequestInfo:
    number: int
    title: str
    state: str
    draft: bool
    head_ref_name: str
    head_sha: str
    base_ref_name: str
    cross_repository: bool
    labels: tuple[str, ...] = ()
    url: str = ""
    commit_bodies: tuple[str, ...] = ()
    merge_commit_sha: str | None = None


@dataclass(frozen=True)
class QueueStatus:
    state: str
    merged: bool
    head_sha: str
    in_merge_queue: bool
    merge_queue_enabled: bool | None
    merge_state_status: str


@dataclass(frozen=True)
class AdvanceReport:
    status: str  # disabled | busy | idle | waiting | advanced | ready | stopped
    step: str
    detail: str
    version: str | None = None
    notified: bool = False
    rollback_status: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def summary_line(self) -> str:
        ver = f" version={self.version}" if self.version else ""
        note = " notified=true" if self.notified else ""
        rb = f" rollback={self.rollback_status}" if self.rollback_status else ""
        return f"release-advance: status={self.status} step={self.step}{ver}{note}{rb} detail={self.detail}"


class RolloutPorts(Protocol):
    """Canary-first target installation, health/version verification, and rollback hooks."""

    def previous_verified_version(self) -> str | None: ...
    def install_target(self, stage: str, digests: ReleaseDigests, *, previous_version: str) -> None: ...
    def verify_target(self, stage: str, expected_version: str) -> TargetHealthResult: ...
    def rollback_target(
        self, stage: str, previous_version: str, *, failed_version: str,
    ) -> TargetHealthResult: ...


class ScheduledCutPorts(Protocol):
    """Read-only main eligibility probe and scheduled release cut launcher."""

    def scheduled_cut_candidate(self) -> ScheduledCutCandidate: ...
    def start_scheduled_cut(self, x_agent: str, *, window_slot: str) -> str | None:
        """Run the cut for ``window_slot``; return its skip reason when it skipped, else ``None``."""
        ...


class AdvancePorts(Protocol):
    """External reads and existing-tool mutations needed to advance one cut release."""

    machinery_repo: str
    product_repo: str

    def release_cut_busy(self) -> bool: ...
    def installed_version(self) -> str | None: ...
    def latest_release(self, machinery_repo: str) -> ReleaseInfo | None: ...
    def release_tag_commit(self, tag: str) -> str: ...
    def product_uv_lock(self, ref: str = "main") -> str: ...
    def list_prs(self, repository: str, branch: str) -> list[PullRequestInfo]: ...
    def queue_status(self, repository: str, pr_number: int, branch: str) -> QueueStatus: ...
    def review_tier(self, repository: str, pr_number: int) -> str: ...
    def pr_comments(self, repository: str, pr_number: int) -> tuple[str, list[dict[str, Any]]]: ...
    def list_review_runs(self, repository: str, pr_number: int, branch: str) -> list[ReviewRun]: ...
    def dispatch_review(self, fleet_repo: str, pr_number: int, kind: str, head_sha: str) -> bool: ...
    def record_verdict(
        self,
        task_id: str,
        run_nonce: str | None,
        pr_number: int,
        repository: str,
        head_sha: str,
        branch: str,
        result_sha256: str | None,
    ) -> dict[str, Any]: ...
    def pr_checks_rollup(
        self, repository: str, pr_number: int
    ) -> tuple[dict[str, Any], Callable[[str], object]]: ...
    def queue_pr(self, repository: str, pr_number: int, head_sha: str, *, expect_queue: bool) -> None: ...
    def start_post_release(self, x_agent: str, *, product_commit: str, adopt_pr: int) -> None: ...
    # False means the operator requested print-only output. Delivery is still due.
    def notify(self, body: str, idempotency_key: str) -> bool: ...


def _single_line(text: str, limit: int = 300) -> str:
    cleaned = " ".join((text or "").split())
    return cleaned[:limit] if len(cleaned) > limit else cleaned


# Fifty failed test names, the most a cut lists, fit whole.
_FAILURE_OUTPUT_CHARS = 8000  # not-a-parameter: display bound of one failure message
_STOP_REASON_CHARS = _FAILURE_OUTPUT_CHARS + 300  # not-a-parameter: the output plus the text around it
_KEPT_WINDOWS = 60  # not-a-parameter: a month of window records, far below _STATE_MAX_BYTES


def _cut_failure(proc: subprocess.CompletedProcess[str]) -> str:
    """What stopped a cut, on one line: its own last stop record, or else the end of its output."""
    records = _CUT_STOP_RECORD_RE.findall(proc.stdout or "")
    if records:
        return _single_line(records[-1], _FAILURE_OUTPUT_CHARS)
    return " ".join(f"{proc.stdout or ''}\n{proc.stderr or ''}".split())[-_FAILURE_OUTPUT_CHARS:]


def default_state_dir(environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    if override := env.get(STATE_DIR_ENV):
        return Path(override)
    if (root := configured_state_root()) is not None:
        return state_paths.batch_state_path("release_advance", root=root)
    base = env.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "learn-ukrainian" / "release-advance"


def _require_private(info: os.stat_result) -> None:
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise AdvanceStateError("unsafe state path ownership or permissions")


def _open_state_dir(state_dir: Path) -> int:
    try:
        dir_fd = open_unit_dir(state_dir, create=True, directory_mode=0o700)
    except InstallError as exc:
        raise AdvanceStateError(f"unsafe state directory: {exc}") from None
    if dir_fd is None:
        raise AdvanceStateError("state directory unavailable")
    try:
        _require_private(os.fstat(dir_fd))
    except Exception:
        os.close(dir_fd)
        raise
    return dir_fd


@contextlib.contextmanager
def _advance_lock(state_dir: Path) -> Iterator[bool]:
    """Acquire non-blocking exclusive lock for release_advance; yields False if busy."""
    dir_fd = _open_state_dir(state_dir)
    try:
        lock_fd = safe_open_below(dir_fd, "release-advance.lock", os.O_RDWR | os.O_CREAT, 0o600)
    except UnsafeEntryError as exc:
        raise AdvanceStateError(f"unsafe lock file: {exc}") from None
    finally:
        os.close(dir_fd)
    with os.fdopen(lock_fd, "r+b") as handle:
        _require_private(os.fstat(handle.fileno()))
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _read_bounded_regular_file(path: Path, *, max_bytes: int, error_cls: type[AdvanceError]) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise error_cls(f"cannot open {path.name}: {exc}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise error_cls(f"{path.name} is not a regular file")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise error_cls(f"{path.name} exceeds {max_bytes} bytes")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _parse_command_argv(raw: object, *, label: str, allowed: frozenset[str]) -> tuple[str, ...]:
    """Validate an argv command list for a rollout target (no shell, strict placeholder allowlist)."""
    if not isinstance(raw, list) or not raw:
        raise AdvanceConfigError(f"{CONFIG_FILE_NAME} {label} must be a non-empty list of strings")
    result: list[str] = []
    for index, token in enumerate(raw):
        if not isinstance(token, str) or not token or _CONTROL_CHAR_RE.search(token):
            raise AdvanceConfigError(f"{CONFIG_FILE_NAME} {label}[{index}] must be a printable non-empty string")
        # Reject unmatched braces or unknown placeholders so config mistakes fail closed at load time.
        stripped = _PLACEHOLDER_RE.sub("", token)
        if "{" in stripped or "}" in stripped:
            raise AdvanceConfigError(f"{CONFIG_FILE_NAME} {label}[{index}] has malformed placeholder syntax")
        for placeholder in _PLACEHOLDER_RE.findall(token):
            if placeholder not in allowed:
                raise AdvanceConfigError(
                    f"{CONFIG_FILE_NAME} {label}[{index}] uses unknown placeholder {{{placeholder}}} "
                    f"(allowed: {', '.join('{' + name + '}' for name in sorted(allowed))})"
                )
        result.append(token)
    return tuple(result)


def _parse_window_slot(window_slot: str) -> dt.datetime:
    """Parse a ``YYYY-MM-DDTHH:MMZ`` slot from ``release_cut.active_release_window`` into its UTC start."""
    try:
        return dt.datetime.strptime(window_slot, "%Y-%m-%dT%H:%MZ").replace(tzinfo=dt.UTC)
    except ValueError:
        raise AdvanceStopError("scheduled_cut_start", f"invalid window slot {window_slot!r}") from None


def _render_command_argv(argv: Sequence[str], *, values: Mapping[str, str]) -> list[str]:
    """Substitute allowlisted release placeholders per argument without shell interpolation."""

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in values:
            raise AdvanceStopError("rollout_config", f"missing placeholder value for {{{key}}}")
        return values[key]

    return [_PLACEHOLDER_RE.sub(_replace, token) for token in argv]


def _parse_observed_version(stdout: str) -> str | None:
    """Parse a single semantic version token from a target version check command."""
    lines = [line.strip() for line in (stdout or "").splitlines() if line.strip()]
    if len(lines) != 1:
        return None
    candidate = lines[0].removeprefix("v")
    return candidate if _SEMVER_RE.fullmatch(candidate) else None


def _parse_rollout_target(raw: object, *, role: str) -> RolloutTargetConfig:
    if not isinstance(raw, dict):
        raise AdvanceConfigError(f"{CONFIG_FILE_NAME} rollout.{role} must be a JSON object")
    unknown = set(raw) - _ALLOWED_TARGET_KEYS
    if unknown:
        raise AdvanceConfigError(
            f"unknown key(s) in {CONFIG_FILE_NAME} rollout.{role}: {', '.join(sorted(unknown))}"
        )
    name = raw.get("name", role)
    if not isinstance(name, str) or not name.strip() or _CONTROL_CHAR_RE.search(name):
        raise AdvanceConfigError(f"{CONFIG_FILE_NAME} rollout.{role}.name must be a non-empty string")
    return RolloutTargetConfig(
        role=role,
        name=name.strip(),
        install_command=_parse_command_argv(
            raw.get("install_command"), label=f"rollout.{role}.install_command", allowed=_INSTALL_PLACEHOLDERS,
        ),
        health_command=_parse_command_argv(
            raw.get("health_command"), label=f"rollout.{role}.health_command", allowed=_CHECK_PLACEHOLDERS,
        ),
        version_command=_parse_command_argv(
            raw.get("version_command"), label=f"rollout.{role}.version_command", allowed=_CHECK_PLACEHOLDERS,
        ),
        rollback_command=_parse_command_argv(
            raw.get("rollback_command"), label=f"rollout.{role}.rollback_command", allowed=_CHECK_PLACEHOLDERS,
        ),
    )


def _parse_rollout_config(raw: object) -> RolloutConfig:
    if raw is None:
        return RolloutConfig(enabled=False)
    if not isinstance(raw, dict):
        raise AdvanceConfigError(f"{CONFIG_FILE_NAME} 'rollout' must be a JSON object")
    unknown = set(raw) - _ALLOWED_ROLLOUT_KEYS
    if unknown:
        raise AdvanceConfigError(f"unknown key(s) in {CONFIG_FILE_NAME} rollout: {', '.join(sorted(unknown))}")
    enabled = raw.get("enabled", False)
    if type(enabled) is not bool:
        raise AdvanceConfigError(f"{CONFIG_FILE_NAME} rollout.enabled must be a boolean")
    canary_raw = raw.get("canary")
    main_raw = raw.get("main")
    canary = _parse_rollout_target(canary_raw, role=STAGE_CANARY) if canary_raw is not None else None
    main = _parse_rollout_target(main_raw, role=STAGE_MAIN) if main_raw is not None else None
    if enabled and (canary is None or main is None):
        raise AdvanceConfigError(
            f"{CONFIG_FILE_NAME} rollout.enabled requires both 'canary' and 'main' target configurations"
        )
    return RolloutConfig(enabled=enabled, canary=canary, main=main)


def load_settings(environ: Mapping[str, str] | None = None) -> AdvanceSettings:
    """Read release-advance settings; absent means enabled with defaults, malformed fails closed."""
    env = os.environ if environ is None else environ
    path = user_config.config_file(env, CONFIG_ENV, CONFIG_FILE_NAME)
    if path is None:
        return AdvanceSettings(enabled=True)
    try:
        raw = _read_bounded_regular_file(path, max_bytes=_CONFIG_MAX_BYTES, error_cls=AdvanceConfigError)
    except FileNotFoundError:
        moved = user_config.moved_entry(path, CONFIG_FILE_NAME, env)
        if moved is not None:
            try:
                raw = _read_bounded_regular_file(moved, max_bytes=_CONFIG_MAX_BYTES, error_cls=AdvanceConfigError)
            except FileNotFoundError:
                return AdvanceSettings(enabled=True)
        else:
            return AdvanceSettings(enabled=True)
    try:
        data = json_depth.loads(raw.decode("utf-8"), max_depth=16)
    except (UnicodeDecodeError, ValueError) as exc:
        raise AdvanceConfigError(f"invalid JSON in {CONFIG_FILE_NAME}: {exc}") from None
    if not isinstance(data, dict):
        raise AdvanceConfigError(f"{CONFIG_FILE_NAME} must contain a JSON object")
    unknown = set(data) - _ALLOWED_CONFIG_KEYS
    if unknown:
        raise AdvanceConfigError(f"unknown key(s) in {CONFIG_FILE_NAME}: {', '.join(sorted(unknown))}")
    enabled = data.get("enabled", True)
    if type(enabled) is not bool:
        raise AdvanceConfigError(f"{CONFIG_FILE_NAME} 'enabled' must be a boolean")
    x_agent_raw = data.get("x_agent")
    if x_agent_raw is not None and (
        not isinstance(x_agent_raw, str) or not release_cut._X_AGENT.fullmatch(x_agent_raw)
    ):
        raise AdvanceConfigError(f"{CONFIG_FILE_NAME} 'x_agent' must match <agent>/<task-or-seat>")
    scheduled_cut = data.get("scheduled_cut", False)
    if type(scheduled_cut) is not bool:
        raise AdvanceConfigError(f"{CONFIG_FILE_NAME} 'scheduled_cut' must be a boolean")
    raw_windows = data.get("windows_utc")
    if raw_windows is None:
        windows_utc = release_cut.SCHEDULED_RELEASE_WINDOWS_UTC
    else:
        if not isinstance(raw_windows, list) or not raw_windows:
            raise AdvanceConfigError(f"{CONFIG_FILE_NAME} 'windows_utc' must be a non-empty list of HH:MM strings")
        try:
            windows_utc = tuple(release_cut.parse_utc_window_spec(item) for item in raw_windows)
        except ValueError as exc:
            raise AdvanceConfigError(f"{CONFIG_FILE_NAME} 'windows_utc' invalid: {exc}") from None
    grace = data.get("window_grace_minutes", release_cut.SCHEDULED_WINDOW_GRACE_MINUTES)
    if type(grace) is not int or not (1 <= grace <= 180):
        raise AdvanceConfigError(f"{CONFIG_FILE_NAME} 'window_grace_minutes' must be an integer between 1 and 180")
    rollout = _parse_rollout_config(data.get("rollout"))
    return AdvanceSettings(
        enabled=enabled,
        x_agent=x_agent_raw,
        scheduled_cut=scheduled_cut,
        windows_utc=windows_utc,
        window_grace_minutes=grace,
        rollout=rollout,
    )


def _load_state(state_dir: Path) -> dict[str, Any]:
    dir_fd = _open_state_dir(state_dir)
    try:
        try:
            fd = safe_open_below(dir_fd, "state.json", os.O_RDONLY)
        except FileNotFoundError:
            return {"schema": STATE_SCHEMA, "releases": {}}
        except UnsafeEntryError as exc:
            raise AdvanceStateError(f"unsafe state file: {exc}") from None
        try:
            info = os.fstat(fd)
            _require_private(info)
            if not stat.S_ISREG(info.st_mode):
                raise AdvanceStateError("state.json is not a regular file")
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > _STATE_MAX_BYTES:
                    raise AdvanceStateError("state.json exceeds maximum size")
                chunks.append(chunk)
            raw = b"".join(chunks)
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)
    try:
        parsed = json_depth.loads(raw.decode("utf-8"), max_depth=_JSON_MAX_DEPTH)
    except (UnicodeDecodeError, ValueError) as exc:
        raise AdvanceStateError(f"corrupt state.json: {exc}") from None
    if (
        not isinstance(parsed, dict)
        or parsed.get("schema") != STATE_SCHEMA
        or not isinstance(parsed.get("releases"), dict)
    ):
        raise AdvanceStateError("state.json has invalid schema")
    return parsed


def _save_state(state_dir: Path, state: Mapping[str, Any]) -> None:
    payload = (json.dumps(state, indent=2, sort_keys=True) + "\n").encode("utf-8")
    tmp_name = f".state.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    dir_fd = _open_state_dir(state_dir)
    try:
        try:
            fd = safe_open_below(dir_fd, tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except UnsafeEntryError as exc:
            raise AdvanceStateError(f"unsafe temp state file: {exc}") from None
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, "state.json", src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except Exception:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
            raise
    finally:
        os.close(dir_fd)


def _release_state_entry(state: dict[str, Any], version: str) -> dict[str, Any]:
    releases = state.setdefault("releases", {})
    entry = releases.get(version)
    if not isinstance(entry, dict):
        entry = {
            "version": version,
            "adopt": {},
            "post_release": {},
            "ready_notified": False,
            "halted": None,
            "resume_generation": 0,
        }
        releases[version] = entry
    entry.setdefault("adopt", {})
    entry.setdefault("post_release", {})
    entry.setdefault("ready_notified", False)
    entry.setdefault("halted", None)
    entry.setdefault("resume_generation", 0)
    return entry


def _release_unsettled(state: Mapping[str, Any], version: str) -> bool:
    """Whether ``version`` already has a tracked release record that has not yet settled."""
    releases = state.get("releases")
    entry = releases.get(version) if isinstance(releases, dict) else None
    return isinstance(entry, dict) and entry.get("ready_notified") is not True


def _resume_generation(rel_state: Mapping[str, Any]) -> int:
    raw = rel_state.get("resume_generation", 0)
    if type(raw) is int and raw >= 0:
        return raw
    raise AdvanceStateError("state.json has invalid resume_generation")


def _wheel_name(version: str) -> str:
    return f"lu_machinery-{version}-py3-none-any.whl"


def extract_release_digests(release: ReleaseInfo, tag_commit: str) -> ReleaseDigests:
    """Require the release notes to name the verified tag commit and the digests of the uploaded assets."""
    step = "release_provenance"
    expected = {
        "wheel": _wheel_name(release.version),
        "sdist": f"lu_machinery-{release.version}.tar.gz",
        "sums": "SHA256SUMS",
    }
    found: dict[str, str] = {}
    for key, filename in expected.items():
        matches = [asset for asset in release.assets if asset.name == filename]
        if len(matches) != 1:
            raise AdvanceStopError(step, f"missing or duplicate release asset {filename}")
        asset = matches[0]
        if asset.state != "uploaded":
            raise AdvanceStopError(step, f"release asset {filename} is not uploaded ({asset.state})")
        if not asset.digest.startswith("sha256:"):
            raise AdvanceStopError(step, f"release asset {filename} lacks sha256 digest")
        digest = asset.digest.removeprefix("sha256:").lower()
        if not _SHA64_RE.fullmatch(digest):
            raise AdvanceStopError(step, f"release asset {filename} has invalid sha256 digest")
        found[key] = digest

    _, sep, identity_tail = ("\n" + release.body).rpartition("\n## Identity\n")
    if not sep:
        raise AdvanceStopError(step, "release notes have no Identity section")
    for key in ("wheel", "sdist"):
        filename = expected[key]
        noted = {digest for digest, name in _IDENTITY_LINE_RE.findall(identity_tail) if name == filename}
        if not noted:
            raise AdvanceStopError(step, f"release notes Identity section has no digest for {filename}")
        if noted != {found[key]}:
            raise AdvanceStopError(
                step, f"release notes digest for {filename} does not match uploaded asset digest",
            )

    noted_commits = _COMMIT_LINE_RE.findall(release.body)
    if noted_commits != [tag_commit]:
        raise AdvanceStopError(
            step,
            f"release notes must name tag {release.tag} commit {tag_commit} once, "
            f"found {', '.join(noted_commits) or 'none'}",
        )
    return ReleaseDigests(
        version=release.version,
        commit_sha=tag_commit,
        wheel_sha256=found["wheel"],
        sdist_sha256=found["sdist"],
        sums_sha256=found["sums"],
    )


def verify_product_pin(lock_text: str, digests: ReleaseDigests, *, machinery_repo: str) -> None:
    """Require the product's ``uv.lock`` to pin exactly the verified release wheel."""
    step = "product_pin"
    try:
        packages = tomllib.loads(lock_text).get("package")
    except tomllib.TOMLDecodeError as exc:
        raise AdvanceStopError(step, f"product uv.lock is not valid TOML: {exc}") from None
    pins = [
        package for package in (packages if isinstance(packages, list) else [])
        if isinstance(package, dict) and package.get("name") == "lu-machinery"
    ]
    if len(pins) != 1:
        raise AdvanceStopError(step, f"product uv.lock has {len(pins)} lu-machinery entries, expected 1")
    pin = pins[0]
    if pin.get("version") != digests.version:
        raise AdvanceStopError(
            step, f"product uv.lock pins lu-machinery {pin.get('version')}, expected {digests.version}",
        )
    url = f"https://github.com/{machinery_repo}/releases/download/v{digests.version}/{_wheel_name(digests.version)}"
    wheels = pin.get("wheels")
    rows = [
        (wheel.get("url"), wheel.get("hash")) if isinstance(wheel, dict) else (None, None)
        for wheel in (wheels if isinstance(wheels, list) else [])
    ]
    if pin.get("source") != {"url": url} or [row[0] for row in rows] != [url]:
        raise AdvanceStopError(step, f"product uv.lock does not pin the release wheel URL {url}")
    if rows[0][1] != f"sha256:{digests.wheel_sha256}":
        raise AdvanceStopError(step, f"product uv.lock wheel hash {rows[0][1]} does not match the release wheel")


def _extract_x_agent_from_pr(pr: PullRequestInfo) -> str | None:
    for body in reversed(pr.commit_bodies):
        matches = _X_AGENT_TRAILER_RE.findall(body)
        if matches:
            candidate = str(matches[-1]).strip()
            if release_cut._X_AGENT.fullmatch(candidate):
                return candidate
    return None


def _select_release_pr(
    prs: Sequence[PullRequestInfo],
    *,
    kind: str,
    branch: str,
    expected_title: str,
) -> PullRequestInfo | None:
    same_repo = [pr for pr in prs if pr.cross_repository is False]
    matching = [
        pr for pr in same_repo
        if pr.head_ref_name == branch
        and pr.title == expected_title
        and pr.base_ref_name == "main"
    ]
    if not matching:
        if same_repo:
            raise AdvanceStopError(
                f"{kind}_pr",
                f"pull request on {branch} does not match expected release title or base",
            )
        return None
    open_prs = [pr for pr in matching if pr.state == "OPEN"]
    if len(open_prs) > 1:
        raise AdvanceStopError(f"{kind}_pr", f"multiple open pull requests found for {branch}")
    if len(open_prs) == 1:
        return open_prs[0]
    merged_prs = [pr for pr in matching if pr.state == "MERGED"]
    if merged_prs:
        return max(merged_prs, key=lambda pr: pr.number)
    return max(matching, key=lambda pr: pr.number)


def _run_head(record: Mapping[str, Any]) -> tuple[str | None, str | None]:
    pinned = record.get("pinned_head")
    base = record.get("worktree_base_sha")
    pinned_s = pinned.strip().lower() if isinstance(pinned, str) and pinned.strip() else None
    base_s = base.strip().lower() if isinstance(base, str) and base.strip() else None
    return pinned_s, base_s


def _is_code_review_run(run: ReviewRun) -> bool:
    from lu_machinery.review.language_lane import is_ukrainian_review

    record = run.record
    if record.get("mode") == "workspace-write":
        return False
    review_mode = str(record.get("review_mode") or "cross_family")
    if review_mode not in {"cross_family", "red_team"}:
        return False
    return not is_ukrainian_review(record)


def _validate_settled_review_run(
    run: ReviewRun,
    *,
    repository: str,
    pr_number: int,
    branch: str,
    head_sha: str,
) -> tuple[str, str, str] | None:
    """Return (model, family, verdict), or None for a finding-free incomplete attempt."""
    from lu_machinery.orchestration.fleet_repos import same_repository
    from lu_machinery.review import record_cf_verdict
    from lu_machinery.review.review_lineage import UNATTESTED_FAMILIES

    record = run.record
    if record.get("status") != "done":
        raise AdvanceStopError("review", f"review {run.task_id} is not done ({record.get('status')})")
    if record.get("mode") != "read-only":
        raise AdvanceStopError("review", f"review {run.task_id} is not read-only")
    if not same_repository(record.get("repository"), repository):
        raise AdvanceStopError("review", f"review {run.task_id} repository does not match {repository}")
    pinned, base = _run_head(record)
    if pinned != head_sha or base != head_sha:
        raise AdvanceStopError(
            "review",
            f"stale review head for {run.task_id}: expected {head_sha[:12]}",
        )
    if record.get("schema_version") == 2:
        if type(record.get("pr")) is not int or record["pr"] != pr_number:
            raise AdvanceStopError("review", f"review {run.task_id} PR number does not match #{pr_number}")
        if record.get("require_review_verdict") is not True:
            raise AdvanceStopError("review", f"review {run.task_id} missing require_review_verdict")
        nonce = record.get("run_nonce")
        if not isinstance(nonce, str) or not nonce.strip():
            raise AdvanceStopError("review", f"review {run.task_id} missing run_nonce")
        digest = record.get("result_sha256")
        if not isinstance(digest, str) or not _SHA64_RE.fullmatch(digest):
            raise AdvanceStopError("review", f"review {run.task_id} lacks a sealed result_sha256")
    if not run.reply or not run.reply.strip():
        raise AdvanceStopError("review", f"review {run.task_id} has an empty reply")
    try:
        verdict = record_cf_verdict._task_verdict(dict(record), run.reply)
    except record_cf_verdict.IncompleteReview:
        return None
    except (record_cf_verdict.RecordError, ValueError, TypeError) as exc:
        raise AdvanceStopError("review", f"unreadable or unattested review {run.task_id}: {_single_line(str(exc))}") from None
    if verdict.sha.lower() != head_sha:
        raise AdvanceStopError(
            "review",
            f"stale review SHA for {run.task_id}: attested {verdict.sha[:12]}, PR is {head_sha[:12]}",
        )
    if verdict.branch != branch:
        raise AdvanceStopError("review", f"review {run.task_id} branch {verdict.branch!r} does not match {branch!r}")
    if verdict.family in UNATTESTED_FAMILIES:
        raise AdvanceStopError("review", f"review {run.task_id} has unattested family {verdict.family!r}")
    return verdict.model, verdict.family, verdict.verdict


def _ready_message(
    digests: ReleaseDigests,
    *,
    product_repo: str,
    adopt_pr: int,
    machinery_repo: str,
    post_pr: int,
) -> str:
    return "\n".join([
        f"release-advance: ready to install lu-machinery {digests.version}",
        f"release commit: {digests.commit_sha}",
        f"wheel sha256: {digests.wheel_sha256}",
        f"sdist sha256: {digests.sdist_sha256}",
        f"sums sha256: {digests.sums_sha256}",
        f"adopt PR: {product_repo}#{adopt_pr} (merged)",
        f"post-release PR: {machinery_repo}#{post_pr} (merged)",
    ])


def _rolled_out_message(
    digests: ReleaseDigests,
    *,
    previous_version: str,
    product_repo: str,
    adopt_pr: int,
    machinery_repo: str,
    post_pr: int,
) -> str:
    return "\n".join([
        f"release-advance: rollout complete for lu-machinery {digests.version} (from {previous_version})",
        f"release commit: {digests.commit_sha}",
        f"wheel sha256: {digests.wheel_sha256}",
        f"adopt PR: {product_repo}#{adopt_pr} (merged); post-release PR: {machinery_repo}#{post_pr} (merged)",
        f"rollout: canary verified ({digests.version}), main verified ({digests.version})",
    ])


def _stopped_message(
    version: str, step: str, reason: str, *, rollback_status: str | None = None,
) -> str:
    lines = [
        f"release-advance: stopped on lu-machinery {version}",
        f"step: {step}",
        f"reason: {_single_line(reason, _STOP_REASON_CHARS)}",
    ]
    if rollback_status is not None:
        lines.append(f"rollback: {_single_line(rollback_status)}")
    return "\n".join(lines)


def _message_idempotency_key(version: str, kind: str, body: str, *, generation: int = 0) -> str:
    if type(generation) is not int or generation < 0:
        raise ValueError(f"generation must be a non-negative integer, got {generation!r}")
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    if generation > 0:
        return f"release-advance-{version}-{kind}-r{generation}-{digest}"
    return f"release-advance-{version}-{kind}-{digest}"


def _halt_and_notify(
    ports: AdvancePorts,
    state_dir: Path,
    state: dict[str, Any],
    rel_state: dict[str, Any],
    *,
    version: str,
    step: str,
    reason: str,
    rollback_status: str | None = None,
) -> AdvanceReport:
    generation = _resume_generation(rel_state)
    body = _stopped_message(version, step, reason, rollback_status=rollback_status)
    key = _message_idempotency_key(version, "stopped", body, generation=generation)
    halted_record: dict[str, Any] = {
        "step": step,
        "reason": _single_line(reason),
        "body": body,
        "key": key,
        "generation": generation,
        "notified": False,
    }
    if rollback_status is not None:
        halted_record["rollback_status"] = _single_line(rollback_status)
    rel_state["halted"] = halted_record
    _save_state(state_dir, state)
    notified = False
    try:
        notified = ports.notify(body, key)
        if notified:
            rel_state["halted"]["notified"] = True
            _save_state(state_dir, state)
    except AdvanceError:
        # Leave halted.notified=False so the next tick retries ONLY the notice without redoing steps.
        notified = False
    return AdvanceReport(
        status="stopped",
        step=step,
        detail=_single_line(reason),
        version=version,
        notified=notified,
        rollback_status=_single_line(rollback_status) if rollback_status is not None else None,
    )


def _verify_health_and_version(
    result: TargetHealthResult, *, stage: str, expected_version: str,
) -> str | None:
    """Return a failure reason if health is false or observed version mismatches, else ``None``."""
    if not result.healthy:
        detail = _single_line(result.detail) or "health check failed"
        return f"{stage} health check failed: {detail}"
    if result.observed_version != expected_version:
        return (
            f"{stage} runtime version mismatch: expected {expected_version}, "
            f"observed {result.observed_version or 'unknown'}"
        )
    return None


def _rollback_stages(
    ports: RolloutPorts,
    stages: Sequence[str],
    *,
    previous_version: str,
    failed_version: str,
) -> RollbackOutcome:
    """Automatically roll back modified stages to ``previous_version`` and verify restoration."""
    parts: list[str] = []
    all_ok = True
    for stage in stages:
        try:
            result = ports.rollback_target(stage, previous_version, failed_version=failed_version)
        except AdvanceError as exc:
            all_ok = False
            parts.append(f"{stage}=FAILED({_single_line(str(exc))})")
            continue
        failure = _verify_health_and_version(result, stage=stage, expected_version=previous_version)
        if failure is not None:
            all_ok = False
            parts.append(f"{stage}=FAILED({failure})")
        else:
            parts.append(f"{stage}=restored({previous_version})")
    summary = (
        f"succeeded to {previous_version} ({'; '.join(parts)})"
        if all_ok
        else f"FAILED restoring {previous_version} ({'; '.join(parts)})"
    )
    return RollbackOutcome(
        attempted=True,
        targets=tuple(stages),
        succeeded=all_ok,
        previous_version=previous_version,
        detail=summary,
    )


def run_canary_rollout(
    ports: RolloutPorts,
    digests: ReleaseDigests,
    *,
    previous_version: str | None = None,
    before_install: Callable[[str, str], None] | None = None,
    main_touched: bool = False,
) -> RolloutResult:
    """Roll out ``digests.version`` canary-first, verifying health+version before promoting to main.

    On any failed install, health check, or runtime version check at either stage, automatically
    rolls back all modified stages to the previous verified release and raises ``AdvanceStopError``
    carrying the exact stopped step and rollback status (fail closed).

    ``previous_version`` is the release recorded when an earlier tick started this rollout; once
    main is installed, the installed version no longer names the release to roll back to.
    ``before_install(stage, previous_version)`` runs before each target is modified so the caller
    can persist the rollout marker first. ``main_touched`` says an earlier attempt reached the main
    install, so a canary failure on this attempt rolls main back too.
    """
    previous_raw = ports.previous_verified_version() if previous_version is None else previous_version
    previous_version = previous_raw.strip() if isinstance(previous_raw, str) else ""
    if not _SEMVER_RE.fullmatch(previous_version) or previous_version == digests.version:
        raise AdvanceStopError(
            "rollout_preflight",
            f"cannot determine a valid previous verified release distinct from {digests.version} "
            f"(observed {previous_raw!r})",
            rollback_status="not_attempted (no target modified)",
        )

    canary_rollback_stages = (STAGE_MAIN, STAGE_CANARY) if main_touched else (STAGE_CANARY,)

    # Stage A: Canary install + live health & version verification.
    if before_install is not None:
        before_install(STAGE_CANARY, previous_version)
    try:
        ports.install_target(STAGE_CANARY, digests, previous_version=previous_version)
    except AdvanceError as exc:
        rb = _rollback_stages(
            ports, canary_rollback_stages, previous_version=previous_version, failed_version=digests.version,
        )
        raise AdvanceStopError(
            "canary_install",
            f"canary install failed for {digests.version}: {_single_line(str(exc))}",
            rollback_status=rb.detail,
        ) from None

    try:
        canary_check = ports.verify_target(STAGE_CANARY, digests.version)
    except AdvanceError as exc:
        rb = _rollback_stages(
            ports, canary_rollback_stages, previous_version=previous_version, failed_version=digests.version,
        )
        raise AdvanceStopError(
            "canary_verify",
            f"canary verification errored for {digests.version}: {_single_line(str(exc))}",
            rollback_status=rb.detail,
        ) from None
    if canary_failure := _verify_health_and_version(canary_check, stage=STAGE_CANARY, expected_version=digests.version):
        rb = _rollback_stages(
            ports, canary_rollback_stages, previous_version=previous_version, failed_version=digests.version,
        )
        raise AdvanceStopError("canary_verify", canary_failure, rollback_status=rb.detail)

    # Stage B: Main target install + live health & version verification (only after canary passes).
    if before_install is not None:
        before_install(STAGE_MAIN, previous_version)
    try:
        ports.install_target(STAGE_MAIN, digests, previous_version=previous_version)
    except AdvanceError as exc:
        rb = _rollback_stages(
            ports, (STAGE_MAIN, STAGE_CANARY), previous_version=previous_version, failed_version=digests.version,
        )
        raise AdvanceStopError(
            "main_install",
            f"main install failed for {digests.version}: {_single_line(str(exc))}",
            rollback_status=rb.detail,
        ) from None

    try:
        main_check = ports.verify_target(STAGE_MAIN, digests.version)
    except AdvanceError as exc:
        rb = _rollback_stages(
            ports, (STAGE_MAIN, STAGE_CANARY), previous_version=previous_version, failed_version=digests.version,
        )
        raise AdvanceStopError(
            "main_verify",
            f"main verification errored for {digests.version}: {_single_line(str(exc))}",
            rollback_status=rb.detail,
        ) from None
    if main_failure := _verify_health_and_version(main_check, stage=STAGE_MAIN, expected_version=digests.version):
        rb = _rollback_stages(
            ports, (STAGE_MAIN, STAGE_CANARY), previous_version=previous_version, failed_version=digests.version,
        )
        raise AdvanceStopError("main_verify", main_failure, rollback_status=rb.detail)

    return RolloutResult(
        status="rolled_out",
        stopped_step=None,
        version=digests.version,
        previous_version=previous_version,
        canary_verified=True,
        main_verified=True,
        rollback=None,
        detail=(
            f"canary and main verified on lu-machinery {digests.version} "
            f"(upgraded from {previous_version})"
        ),
    )


def _active_window(settings: AdvanceSettings, now: dt.datetime) -> str | None:
    if not settings.scheduled_cut:
        return None
    return release_cut.active_release_window(
        now, windows=settings.windows_utc, grace_minutes=settings.window_grace_minutes,
    )


def _retry_stranded_window_alerts(
    ports: AdvancePorts,
    state_dir: Path,
    state: dict[str, Any],
    settings: AdvanceSettings,
    *,
    now: dt.datetime,
) -> None:
    """Resend an undelivered stopped-window alert whose window has closed, under its saved key.

    A cut that runs to its time limit is recorded after its window closes, and the active-window path
    only retries the current slot's alert.
    """
    windows_state = state.get("windows")
    if not isinstance(windows_state, dict):
        return
    active = _active_window(settings, now)
    for slot, record in sorted(windows_state.items()):
        if (
            slot == active
            or not isinstance(record, dict)
            or record.get("status") != "stopped"
            or record.get("notified") is not False
            or not isinstance(record.get("body"), str)
            or not isinstance(record.get("key"), str)
        ):
            continue
        try:
            if not ports.notify(record["body"], record["key"]):
                continue
        except AdvanceError:
            return
        record["notified"] = True
        _save_state(state_dir, state)


def _settle_waiting_windows(
    ports: AdvancePorts,
    state_dir: Path,
    state: dict[str, Any],
    settings: AdvanceSettings,
    release: ReleaseInfo | None,
    *,
    now: dt.datetime,
    note: str = "",
) -> None:
    """Stop, with one notice, each window that closed while its cut was still waiting for admission.

    A window whose version was released by hand meanwhile is settled without a notice, also while it is open.
    """
    windows_state = state.get("windows")
    if not isinstance(windows_state, dict):
        return
    active = _active_window(settings, now)
    for slot, record in sorted(windows_state.items()):
        if not isinstance(record, dict) or record.get("status") != "waiting":
            continue
        version = str(record.get("version") or "")
        if release is not None and release.version == version:
            record["status"] = "cut_skipped"
            _save_state(state_dir, state)
            continue
        if slot == active:
            continue
        _halt_window_and_notify(
            ports,
            state_dir,
            state,
            windows_state,
            window_slot=slot,
            version=version,
            step=str(record.get("step") or "scheduled_cut_start"),
            reason=f"window {slot} closed after {record.get('tries')} refused tries{note}; the last one: {record.get('reason')}",
        )


def _maybe_trigger_scheduled_cut(
    ports: AdvancePorts,
    state_dir: Path,
    state: dict[str, Any],
    settings: AdvanceSettings,
    *,
    now: dt.datetime,
    x_agent: str | None,
) -> AdvanceReport | None:
    """Evaluate a scheduled 04:00/17:00 UTC cut window when idle and ``scheduled_cut`` is enabled."""
    window_slot = _active_window(settings, now)
    if window_slot is None:
        return None

    windows_state = state.setdefault("windows", {})
    if not isinstance(windows_state, dict):
        raise AdvanceStateError("state.json has invalid windows map")
    prior = windows_state.get(window_slot)
    if isinstance(prior, dict):
        prior_status = str(prior.get("status") or "")
        if prior_status == "stopped":
            notified = False
            if not prior.get("notified") and isinstance(prior.get("body"), str) and isinstance(prior.get("key"), str):
                try:
                    notified = ports.notify(prior["body"], prior["key"])
                    if notified:
                        prior["notified"] = True
                        _save_state(state_dir, state)
                except AdvanceError:
                    notified = False
            return AdvanceReport(
                status="stopped",
                step=str(prior.get("step") or "scheduled_cut_gate"),
                detail=str(prior.get("reason") or "stopped"),
                version=str(prior.get("version")) if prior.get("version") else None,
                notified=notified,
            )
        if prior_status != "waiting":
            return AdvanceReport(
                status="idle",
                step="window_already_handled",
                detail=f"scheduled window {window_slot} already handled ({prior_status})",
                version=str(prior.get("version")) if prior.get("version") else None,
            )

    if not (hasattr(ports, "scheduled_cut_candidate") and hasattr(ports, "start_scheduled_cut")):
        raise AdvanceConfigError("scheduled_cut enabled but ports do not implement scheduled cut hooks")

    cut_ports: Any = ports
    candidate: ScheduledCutCandidate = cut_ports.scheduled_cut_candidate()
    decision = release_cut.evaluate_scheduled_window_cut(
        now=now,
        head=candidate.head,
        last_tag=candidate.last_tag,
        last_tag_commit=candidate.last_tag_commit,
        baseline=candidate.baseline,
        titles=candidate.titles,
        changed_paths=candidate.changed_paths,
        versions=candidate.versions,
        tags=candidate.tags,
        runs=candidate.runs,
        changelog=candidate.changelog,
        windows=settings.windows_utc,
        grace_minutes=settings.window_grace_minutes,
    )
    if decision.action == "skip":
        windows_state[window_slot] = {
            "status": "skipped_no_runtime_changes",
            "version": decision.version,
            "head": candidate.head,
            "detail": decision.reason,
        }
        _save_state(state_dir, state)
        return AdvanceReport(
            status="idle",
            step="window_no_runtime_changes",
            detail=f"window {window_slot}: {decision.reason}",
            version=decision.version,
        )

    if decision.action == "refuse":
        ci_state, ci_detail = release_cut.ci_gate_status(candidate.runs, candidate.head)
        if ci_state == "pending" and decision.reason == ci_detail:
            return AdvanceReport(
                status="waiting",
                step="window_ci_pending",
                detail=f"window {window_slot}: {ci_detail}",
                version=decision.version,
            )
        return _halt_window_and_notify(
            ports,
            state_dir,
            state,
            windows_state,
            window_slot=window_slot,
            version=decision.version,
            step="scheduled_cut_gate",
            reason=f"window {window_slot}: {decision.reason}",
        )

    resolved_x_agent = x_agent or settings.x_agent
    if not resolved_x_agent or not release_cut._X_AGENT.fullmatch(resolved_x_agent):
        return _halt_window_and_notify(
            ports,
            state_dir,
            state,
            windows_state,
            window_slot=window_slot,
            version=decision.version,
            step="scheduled_cut_start",
            reason=f"window {window_slot}: missing valid x_agent for scheduled cut",
        )
    try:
        cut_skip_reason = cut_ports.start_scheduled_cut(resolved_x_agent, window_slot=window_slot)
    except AdvanceRetryError as exc:
        tries = 1 + (int(prior.get("tries") or 0) if isinstance(prior, dict) else 0)
        windows_state[window_slot] = {
            "status": "waiting",
            "version": decision.version,
            "head": candidate.head,
            "step": exc.step,
            "reason": _single_line(exc.reason, _STOP_REASON_CHARS),
            "tries": tries,
        }
        _save_state(state_dir, state)
        return AdvanceReport(
            status="waiting",
            step=exc.step,
            detail=f"window {window_slot}: trying again on the next run (tries so far: {tries}): {_single_line(exc.reason)}",
            version=decision.version,
        )
    except AdvanceStopError as exc:
        return _halt_window_and_notify(
            ports,
            state_dir,
            state,
            windows_state,
            window_slot=window_slot,
            version=decision.version,
            step=exc.step,
            reason=f"window {window_slot}: {exc.reason}",
        )
    except AdvanceProbeError as exc:
        # A cut killed at its time limit cannot clean up after itself, and the window closes meanwhile.
        return _halt_window_and_notify(
            ports,
            state_dir,
            state,
            windows_state,
            window_slot=window_slot,
            version=decision.version,
            step="scheduled_cut_start",
            reason=f"window {window_slot}: release_cut cut --scheduled did not finish: {exc}",
        )
    if cut_skip_reason is not None:
        windows_state[window_slot] = {
            "status": "cut_skipped",
            "version": decision.version,
            "head": candidate.head,
            "detail": _single_line(cut_skip_reason),
        }
        _save_state(state_dir, state)
        return AdvanceReport(
            status="idle",
            step="window_cut_skipped",
            detail=f"window {window_slot}: release_cut skipped: {_single_line(cut_skip_reason)}",
            version=decision.version,
        )
    windows_state[window_slot] = {
        "status": "cut_started",
        "version": decision.version,
        "head": candidate.head,
    }
    _save_state(state_dir, state)
    return AdvanceReport(
        status="advanced",
        step="scheduled_cut_start",
        detail=f"started scheduled cut for lu-machinery {decision.version} in window {window_slot}",
        version=decision.version,
    )


def _halt_window_and_notify(
    ports: AdvancePorts,
    state_dir: Path,
    state: dict[str, Any],
    windows_state: dict[str, Any],
    *,
    window_slot: str,
    version: str,
    step: str,
    reason: str,
) -> AdvanceReport:
    body = _stopped_message(version or window_slot, step, reason)
    key = _message_idempotency_key(window_slot, "window-stopped", body)
    windows_state[window_slot] = {
        "status": "stopped",
        "version": version,
        "step": step,
        "reason": _single_line(reason, _STOP_REASON_CHARS),
        "body": body,
        "key": key,
        "notified": False,
    }
    for slot in sorted(windows_state)[:-_KEPT_WINDOWS]:
        record = windows_state[slot]
        unsent = isinstance(record, dict) and record.get("status") == "stopped" and not record.get("notified")
        if slot != window_slot and not unsent:
            del windows_state[slot]
    _save_state(state_dir, state)
    notified = False
    try:
        notified = ports.notify(body, key)
        if notified:
            windows_state[window_slot]["notified"] = True
            _save_state(state_dir, state)
    except AdvanceError:
        notified = False
    return AdvanceReport(
        status="stopped",
        step=step,
        detail=_single_line(reason, _STOP_REASON_CHARS),
        version=version or None,
        notified=notified,
    )


def read_pr_checks_rollup(
    run: Callable[..., subprocess.CompletedProcess[str]], repository: str, pr_number: int
) -> tuple[dict[str, Any], Callable[[str], object]]:
    proc = run(
        [
            "gh", "pr", "view", str(pr_number), "--repo", repository,
            "--json", "headRefOid,statusCheckRollup",
        ],
        timeout=60,
    )
    if proc.returncode != 0:
        raise AdvanceProbeError(
            f"gh pr view checks failed for {repository}#{pr_number}: {_single_line(proc.stderr or proc.stdout)}"
        )
    try:
        bound = json_depth.loads(proc.stdout, max_depth=256)
    except ValueError as exc:
        raise AdvanceProbeError(f"invalid statusCheckRollup JSON: {exc}") from None
    if not isinstance(bound, dict):
        raise AdvanceProbeError("statusCheckRollup payload is not a JSON object")

    def get_json(endpoint: str) -> object:
        api = run(["gh", "api", "--method", "GET", endpoint], timeout=60)
        if api.returncode != 0:
            return None
        try:
            return json_depth.loads(api.stdout, max_depth=256)
        except ValueError:
            return None

    return bound, get_json


def release_ci_wait(
    bound: dict[str, Any], get_json: Callable[[str], object], repository: str, pr_number: int,
    head_sha: str, step_prefix: str, version: str, *, before_review: bool = False,
) -> AdvanceReport | None:
    """Raise on failed or unverifiable CI. A wait blocks release PR dispatch, recovery and enqueue."""
    from lu_machinery.fleet_comms.review_publication import DEFAULT_STATUS_CONTEXT
    from lu_machinery.orchestration.integration_sweep import REQUIRED_CHECKS
    from lu_machinery.publish.merge_guard import bound_rollup_judgment

    # The rows the guard judged, after it rebound duplicate names to their workflow runs.
    passing: list[dict[str, Any]] = []
    judged = bound_rollup_judgment(bound, head_sha, repository, get_json, on_passing_row=passing.append)
    if judged is None:
        raise AdvanceStopError(
            f"{step_prefix}_ci",
            f"CI check state unverifiable or head moved on {repository}#{pr_number}",
        )
    failing, pending, count = judged
    if failing:
        names = ", ".join(sorted(set(failing)))
        raise AdvanceStopError(
            f"{step_prefix}_ci",
            f"failing CI checks on {repository}#{pr_number}@{head_sha[:12]}: {names}",
        )
    if before_review:
        # The review cannot wait for its own pending status. Keep all check runs,
        # failures and the entire enqueue rollup subject to the normal gate.
        rows = bound["statusCheckRollup"]
        if not any(row.get("name") == DEFAULT_STATUS_CONTEXT for row in rows):
            pending = [name for name in pending if name != DEFAULT_STATUS_CONTEXT]
    if pending or count == 0:
        detail = (
            f"CI checks pending on {repository}#{pr_number}@{head_sha[:12]}"
            if pending
            else f"waiting for CI checks on {repository}#{pr_number}@{head_sha[:12]}"
        )
        return AdvanceReport(status="waiting", step=f"{step_prefix}_ci", detail=detail, version=version)

    conclusions: dict[str, set[str]] = {}
    for row in passing:
        name = str(row.get("name") or row.get("context") or "").strip()
        conclusions.setdefault(name, set()).add(str(row.get("conclusion") or row.get("state") or "").strip().upper())
    # The guard passes a skipped or neutral check; a required one must have succeeded in every row it kept.
    missing_required = [name for name in REQUIRED_CHECKS if conclusions.get(name) != {"SUCCESS"}]
    if missing_required:
        return AdvanceReport(
            status="waiting",
            step=f"{step_prefix}_ci",
            detail=f"waiting for required check(s) {', '.join(missing_required)} on {repository}#{pr_number}@{head_sha[:12]}",
            version=version,
        )

    return None


def _refused(step: str, reason: str, proc: subprocess.CompletedProcess[str]) -> AdvanceStopError:
    """The stop for a refused review command, or a retryable one when it was deferred or could not read its checkout."""
    if proc.returncode == os.EX_TEMPFAIL:
        return AdvanceRetryError(step, reason, cause="admission")
    if _CHECKOUT_UNREADABLE in f"{proc.stdout}\n{proc.stderr}":
        return AdvanceRetryError(step, reason, cause="checkout")
    return AdvanceStopError(step, reason)


def _retry_record(exc: AdvanceRetryError, pending: object, now: dt.datetime) -> tuple[dict[str, str], bool]:
    """Return the record for this refusal and whether another attempt is allowed.

    An unreadable checkout gets one more run. A deferred admission gets ``admission.release_wait_s`` of
    ``admission_limits.json`` from its first deferral.
    """
    from lu_machinery.orchestration.dispatch_admission import limits_section

    if isinstance(pending, dict) and (pending.get("step"), pending.get("cause")) == (exc.step, exc.cause):
        record, first = pending, False
    else:
        record, first = {"step": exc.step, "cause": exc.cause, "since": now.isoformat()}, True
    if exc.cause != "admission":
        return record, first
    waited = now - dt.datetime.fromisoformat(record["since"])
    return record, waited.total_seconds() < limits_section(None)["release_wait_s"]


def _red_ci_repaired(ports: AdvancePorts, rel_state: Mapping[str, Any], step: str, version: str) -> PullRequestInfo | None:
    """Return the same release PR at its new green head after a red-CI stop.

    Everything else, a failed read included, leaves the stop as it is; the next run looks again.
    """
    if step == "adopt_ci":
        tracked, repository, branch = rel_state["adopt"], ports.product_repo, f"release/lu-machinery-{version}"
    elif step == "post_release_ci":
        tracked, repository = rel_state["post_release"], ports.machinery_repo
        branch = f"release/start-{release_cut.next_version(version)}"
    else:
        return None
    try:
        pr = next((pr for pr in ports.list_prs(repository, branch) if pr.number == tracked.get("pr")), None)
        if pr is None or pr.state == "CLOSED" or pr.head_sha.strip().lower() == tracked.get("head"):
            return None
        if release_ci_wait(
            *ports.pr_checks_rollup(repository, pr.number), repository, pr.number, pr.head_sha.strip().lower(),
            step.removesuffix("_ci"), version, before_review=True,
        ) is None:
            return pr
        return None
    except AdvanceError:
        return None


def _superseded_review_head(pr_state: Mapping[str, Any]) -> str | None:
    """Keep the displaced review across intermediate heads that never reached dispatch."""
    head = pr_state.get("head")
    prior = pr_state.get("red_ci_head")
    if pr_state.get("review_dispatched_head") != head and isinstance(prior, str) and _SHA40_RE.fullmatch(prior):
        return prior
    return head if isinstance(head, str) else None


def _advance_pr(
    ports: AdvancePorts,
    state_dir: Path,
    state: dict[str, Any],
    pr_state: dict[str, Any],
    *,
    version: str,
    kind: str,
    fleet_repo: str,
    repository: str,
    branch: str,
    pr: PullRequestInfo,
    allow_pr_replacement: bool = False,
) -> AdvanceReport | None:
    """Advance one release PR by at most one step. Returns None when the PR is MERGED."""
    from lu_machinery.orchestration.integration_sweep import REJECTED, lookup_verdict

    step_prefix = kind.replace("-", "_")
    if pr.state == "MERGED":
        pr_state["pr"] = pr.number
        if _SHA40_RE.fullmatch(pr.head_sha.lower()):
            pr_state["head"] = pr.head_sha.lower()
        return None
    if pr.state != "OPEN":
        raise AdvanceStopError(f"{step_prefix}_pr", f"PR {repository}#{pr.number} is {pr.state} without merging")
    if pr.draft:
        raise AdvanceStopError(f"{step_prefix}_pr", f"PR {repository}#{pr.number} is still a draft")
    held_labels = sorted(HOLD_LABELS.intersection(label.lower() for label in pr.labels))
    if held_labels or HOLD_TITLE_RE.search(pr.title):
        raise AdvanceStopError(f"{step_prefix}_pr", f"PR {repository}#{pr.number} is held")

    head_sha = pr.head_sha.strip().lower()
    if not _SHA40_RE.fullmatch(head_sha):
        raise AdvanceStopError(f"{step_prefix}_head", f"PR {repository}#{pr.number} has invalid head SHA")
    tracked_pr = pr_state.get("pr")
    if tracked_pr is not None and tracked_pr != pr.number:
        if allow_pr_replacement:
            for head_key in _PR_HEAD_KEYS:
                pr_state.pop(head_key, None)
        else:
            raise AdvanceStopError(
                f"{step_prefix}_pr",
                f"release PR changed from #{tracked_pr} to #{pr.number}",
            )
    tracked_head = pr_state.get("head")
    if isinstance(tracked_head, str) and tracked_head != head_sha:
        if not allow_pr_replacement or tracked_pr != pr.number or not _SHA40_RE.fullmatch(tracked_head):
            raise AdvanceStopError(
                f"{step_prefix}_head",
                f"PR {repository}#{pr.number} head moved from {tracked_head[:12]} to {head_sha[:12]}",
            )
        # A push can beat the next CI probe. Supersede only this PR's previous head
        # and let the normal CI gate decide when the replacement can be reviewed.
        review_head = _superseded_review_head(pr_state)
        for head_key in _PR_HEAD_KEYS:
            pr_state.pop(head_key, None)
        pr_state["red_ci_head"] = review_head
    if pr_state.get("pr") != pr.number or pr_state.get("head") != head_sha:
        pr_state["pr"] = pr.number
        pr_state["head"] = head_sha
        _save_state(state_dir, state)

    qstatus = ports.queue_status(repository, pr.number, "main")
    if qstatus.head_sha.strip().lower() != head_sha:
        raise AdvanceStopError(
            f"{step_prefix}_head",
            f"PR {repository}#{pr.number} head moved during queue check",
        )
    if qstatus.merged or qstatus.state == "MERGED":
        return None
    if qstatus.state != "OPEN":
        raise AdvanceStopError(f"{step_prefix}_pr", f"PR {repository}#{pr.number} is {qstatus.state}")
    if qstatus.in_merge_queue:
        if pr_state.get("queued_head") != head_sha:
            pr_state["queued_head"] = head_sha
            _save_state(state_dir, state)
        return AdvanceReport(
            status="waiting",
            step=f"{step_prefix}_merge_queue",
            detail=f"PR {repository}#{pr.number}@{head_sha[:12]} is in merge queue",
            version=version,
        )
    if pr_state.get("queued_head") == head_sha:
        raise AdvanceStopError(
            f"{step_prefix}_merge_queue",
            f"PR {repository}#{pr.number}@{head_sha[:12]} was ejected from the merge queue",
        )
    if type(qstatus.merge_queue_enabled) is not bool:
        raise AdvanceStopError(
            f"{step_prefix}_queue",
            f"merge queue mode unknown for {repository}#{pr.number}",
        )

    tier = ports.review_tier(repository, pr.number)
    if tier not in _SUPPORTED_TIERS:
        raise AdvanceStopError(f"{step_prefix}_review", f"unsupported review tier {tier!r} for {repository}#{pr.number}")
    login, comments = ports.pr_comments(repository, pr.number)
    verdict = lookup_verdict(comments, head_sha, login, low_tier=(tier == "low"), repository=repository)
    if verdict.state in REJECTED:
        raise AdvanceStopError(
            f"{step_prefix}_review",
            f"PR {repository}#{pr.number} review rejected ({verdict.state})",
        )
    if verdict.state == "unknown":
        raise AdvanceStopError(
            f"{step_prefix}_review",
            f"PR {repository}#{pr.number} has unreadable review verdict ({verdict.reason})",
        )

    if verdict.state != "APPROVED" and tier != "trivial":
        stale = verdict.state == "CF-stale"
        red_head = pr_state.get("red_ci_head")
        if stale and isinstance(red_head, str) and _SHA40_RE.fullmatch(red_head):
            # An approval at the failed head permits fresh review only. Never reuse that approval.
            prior = lookup_verdict(comments, red_head, login, low_tier=(tier == "low"), repository=repository)
            stale = prior.state != "APPROVED"
        return _advance_pr_review(
            ports,
            state_dir,
            state,
            pr_state,
            version=version,
            kind=kind,
            step_prefix=step_prefix,
            fleet_repo=fleet_repo,
            repository=repository,
            branch=branch,
            pr_number=pr.number,
            head_sha=head_sha,
            stale_verdict=stale,
        )

    if waiting := release_ci_wait(
        *ports.pr_checks_rollup(repository, pr.number), repository, pr.number, head_sha, step_prefix, version,
    ):
        return waiting

    # Re-read queue_status after the CI rollup is confirmed green so a check that
    # completed between the initial probe and the rollup cannot halt a healthy PR.
    fresh_qstatus = ports.queue_status(repository, pr.number, "main")
    if fresh_qstatus.head_sha.strip().lower() != head_sha:
        raise AdvanceStopError(
            f"{step_prefix}_head",
            f"PR {repository}#{pr.number} head moved during queue readiness check",
        )
    if fresh_qstatus.merged or fresh_qstatus.state == "MERGED":
        return None
    if fresh_qstatus.state != "OPEN":
        raise AdvanceStopError(f"{step_prefix}_pr", f"PR {repository}#{pr.number} is {fresh_qstatus.state}")
    if fresh_qstatus.in_merge_queue:
        if pr_state.get("queued_head") != head_sha:
            pr_state["queued_head"] = head_sha
            _save_state(state_dir, state)
        return AdvanceReport(
            status="waiting",
            step=f"{step_prefix}_merge_queue",
            detail=f"PR {repository}#{pr.number}@{head_sha[:12]} is in merge queue",
            version=version,
        )
    if type(fresh_qstatus.merge_queue_enabled) is not bool:
        raise AdvanceStopError(
            f"{step_prefix}_queue",
            f"merge queue mode unknown for {repository}#{pr.number}",
        )

    if fresh_qstatus.merge_state_status == "UNKNOWN":
        return AdvanceReport(
            status="waiting",
            step=f"{step_prefix}_ci",
            detail=f"merge state UNKNOWN on {repository}#{pr.number}@{head_sha[:12]}",
            version=version,
        )
    if fresh_qstatus.merge_state_status in {"BLOCKED", "UNSTABLE"}:
        if pr_state.get("merge_state_waiting_head") != head_sha:
            pr_state["merge_state_waiting_head"] = head_sha
            _save_state(state_dir, state)
            return AdvanceReport(
                status="waiting",
                step=f"{step_prefix}_ci",
                detail=(
                    f"merge state {fresh_qstatus.merge_state_status} on "
                    f"{repository}#{pr.number}@{head_sha[:12]}; rechecking next tick"
                ),
                version=version,
            )
        raise AdvanceStopError(
            f"{step_prefix}_queue",
            f"PR {repository}#{pr.number} merge state is {fresh_qstatus.merge_state_status}",
        )
    if fresh_qstatus.merge_state_status not in _READY_MERGE_STATES:
        raise AdvanceStopError(
            f"{step_prefix}_queue",
            f"PR {repository}#{pr.number} merge state is {fresh_qstatus.merge_state_status}",
        )

    expect_queue = bool(fresh_qstatus.merge_queue_enabled)
    try:
        ports.queue_pr(repository, pr.number, head_sha, expect_queue=expect_queue)
    except AdvanceStopError as exc:
        raise AdvanceStopError(f"{step_prefix}_queue", exc.reason) from None
    pr_state.pop("merge_state_waiting_head", None)
    pr_state["queued_head"] = head_sha
    _save_state(state_dir, state)
    return AdvanceReport(
        status="advanced",
        step=f"{step_prefix}_queue",
        detail=(
            f"queued {repository}#{pr.number}@{head_sha[:12]} "
            f"(expect_queue={'true' if expect_queue else 'false'})"
        ),
        version=version,
    )


def _advance_pr_review(
    ports: AdvancePorts,
    state_dir: Path,
    state: dict[str, Any],
    pr_state: dict[str, Any],
    *,
    version: str,
    kind: str,
    step_prefix: str,
    fleet_repo: str,
    repository: str,
    branch: str,
    pr_number: int,
    head_sha: str,
    stale_verdict: bool = False,
) -> AdvanceReport:
    from lu_machinery.orchestration.integration_sweep import REJECTED

    try:
        raw_runs = ports.list_review_runs(repository, pr_number, branch)
    except AdvanceStopError as exc:
        raise AdvanceStopError(f"{step_prefix}_review", exc.reason) from None
    runs = [run for run in raw_runs if _is_code_review_run(run)]

    def dispatch(marker: str) -> AdvanceReport:
        if stale_verdict:
            raise AdvanceStopError(
                f"{step_prefix}_review",
                f"PR {repository}#{pr_number} has stale review verdict for an earlier head",
            )
        if pr_state.get(marker) == head_sha:
            raise AdvanceStopError(
                f"{step_prefix}_review",
                f"review was already dispatched for {repository}#{pr_number}@{head_sha[:12]} but no task record exists",
            )
        # Settlement can publish a verdict immediately. Wait before reserving either attempt.
        waiting = release_ci_wait(
            *ports.pr_checks_rollup(repository, pr_number), repository, pr_number, head_sha, step_prefix, version,
            before_review=True,
        )
        if waiting:
            return waiting
        pr_state[marker] = head_sha
        _save_state(state_dir, state)
        try:
            dispatched = ports.dispatch_review(fleet_repo, pr_number, kind, head_sha)
        except AdvanceRetryError:
            pr_state.pop(marker)  # no review started, so the next run may dispatch it
            raise
        if not dispatched:
            # CI can restart between our probe and the dispatcher's check.
            pr_state.pop(marker)
            _save_state(state_dir, state)
            return AdvanceReport(
                status="waiting", step=f"{step_prefix}_ci", detail="CI pending at dispatch", version=version,
            )
        return AdvanceReport(
            status="advanced",
            step=f"{step_prefix}_dispatch_review",
            detail=f"dispatched review for {repository}#{pr_number}@{head_sha[:12]}",
            version=version,
        )

    exact_runs: list[ReviewRun] = []
    stale_runs: list[ReviewRun] = []
    red_head = pr_state.get("red_ci_head")
    for run in runs:
        pinned, base = _run_head(run.record)
        if (pinned == head_sha and (base is None or base == head_sha)) or (pinned is None and base == head_sha):
            exact_runs.append(run)
        elif isinstance(red_head, str) and _SHA40_RE.fullmatch(red_head) and (pinned or base) == red_head:
            continue  # Only the failed head's earlier reviews are superseded by this repair.
        else:
            stale_runs.append(run)

    if not exact_runs:
        if not stale_runs:
            return dispatch("review_dispatched_head")
        sample = stale_runs[-1]
        pinned, base = _run_head(sample.record)
        observed = pinned or base or "missing"
        raise AdvanceStopError(
            f"{step_prefix}_review",
            f"stale review head: {sample.task_id} targets {observed[:12]}, PR is at {head_sha[:12]}",
        )

    active = [run for run in exact_runs if run.record.get("status") in _ACTIVE_REVIEW_STATUSES]
    if active:
        # Remember a CI failure even if an active review has not returned yet.
        release_ci_wait(
            *ports.pr_checks_rollup(repository, pr_number), repository, pr_number, head_sha, step_prefix, version,
            before_review=True,
        )
        return AdvanceReport(
            status="waiting",
            step=f"{step_prefix}_review",
            detail=f"review {active[-1].task_id} is {active[-1].record.get('status')}",
            version=version,
        )

    done_runs = [run for run in exact_runs if run.record.get("status") == "done"]
    if not done_runs:
        sample = exact_runs[-1]
        raise AdvanceStopError(
            f"{step_prefix}_review",
            f"review {sample.task_id} ended with status {sample.record.get('status')!r}",
        )

    validated: list[tuple[ReviewRun, str, str, str]] = []
    for run in done_runs:
        try:
            result = _validate_settled_review_run(
                run, repository=repository, pr_number=pr_number, branch=branch, head_sha=head_sha,
            )
        except AdvanceStopError as exc:
            raise AdvanceStopError(f"{step_prefix}_review", exc.reason) from None
        if result is not None:
            validated.append((run, *result))

    if not validated:
        # One retry at the same head per review policy. Keep the crash fence separate
        # from the original attempt and never retry over another failed execution.
        if len(exact_runs) == 1:
            return dispatch("review_retry_head")
        raise AdvanceStopError(
            f"{step_prefix}_review",
            f"No complete review for {repository}#{pr_number}@{head_sha[:12]} after {len(exact_runs)} attempts"
            f" ({len(done_runs)} incomplete without findings). Automatic retry exhausted.",
        )

    # If any settled run at this head rejected, record it first so GitHub holds the rejection, then stop.
    selected_run, model, _family, _verdict_label = next(
        (item for item in validated if item[3] in REJECTED),
        validated[-1],
    )
    try:
        receipt = ports.record_verdict(
            selected_run.task_id,
            selected_run.record.get("run_nonce") if isinstance(selected_run.record.get("run_nonce"), str) else None,
            pr_number,
            repository,
            head_sha,
            branch,
            selected_run.record.get("result_sha256")
            if isinstance(selected_run.record.get("result_sha256"), str)
            else None,
        )
    except AdvanceStopError as exc:
        exc.step = f"{step_prefix}_record_review"
        raise
    if (
        not isinstance(receipt, dict)
        or receipt.get("task") != selected_run.task_id
        or str(receipt.get("head") or "").lower() != head_sha
        or type(receipt.get("pr")) is not int
        or receipt["pr"] != pr_number
        or receipt.get("review_mode") != "cross_family"
        or receipt.get("comment") not in ("posted", "existing")
        or receipt.get("status") != "posted"
        or receipt.get("publication_marker") != "stored"
        or receipt.get("verdict") not in ("APPROVED", *REJECTED)
    ):
        raise AdvanceStopError(
            f"{step_prefix}_record_review",
            f"recorder returned incomplete or mismatched receipt for {selected_run.task_id}",
        )
    if receipt["verdict"] != "APPROVED":
        raise AdvanceStopError(
            f"{step_prefix}_review",
            f"PR {repository}#{pr_number} review rejected ({receipt['verdict']}) by {model} ({selected_run.task_id})",
        )
    return AdvanceReport(
        status="advanced",
        step=f"{step_prefix}_record_review",
        detail=f"recorded APPROVED review {selected_run.task_id} for {repository}#{pr_number}@{head_sha[:12]}",
        version=version,
    )


def advance_release(
    ports: AdvancePorts,
    *,
    state_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
    x_agent: str | None = None,
    resume: bool = False,
    now: dt.datetime | None = None,
    scheduled_cut: bool | None = None,
) -> AdvanceReport:
    """Inspect the newest cut release and perform at most one due step."""
    settings = load_settings(environ)
    if not settings.enabled:
        return AdvanceReport(status="disabled", step="disabled", detail="release_advance disabled by setting")
    if scheduled_cut is not None and scheduled_cut != settings.scheduled_cut:
        settings = AdvanceSettings(
            enabled=settings.enabled,
            x_agent=settings.x_agent,
            scheduled_cut=scheduled_cut,
            windows_utc=settings.windows_utc,
            window_grace_minutes=settings.window_grace_minutes,
            rollout=settings.rollout,
        )
    effective_now = now or dt.datetime.now(dt.UTC)

    resolved_state_dir = state_dir or default_state_dir(environ)
    with _advance_lock(resolved_state_dir) as acquired:
        if not acquired:
            return AdvanceReport(status="busy", step="lock", detail="another release_cut advance run is active")
        if ports.release_cut_busy():
            return AdvanceReport(status="busy", step="release_cut_lock", detail="release_cut is running")

        state = _load_state(resolved_state_dir)
        _retry_stranded_window_alerts(ports, resolved_state_dir, state, settings, now=effective_now)
        try:
            release = ports.latest_release(ports.machinery_repo)
        except AdvanceProbeError:
            _settle_waiting_windows(
                ports, resolved_state_dir, state, settings, None, now=effective_now,
                note=" (GitHub unreadable: a release by hand is not ruled out)",
            )
            raise
        _settle_waiting_windows(ports, resolved_state_dir, state, settings, release, now=effective_now)
        if release is None:
            scheduled_report = _maybe_trigger_scheduled_cut(
                ports, resolved_state_dir, state, settings, now=effective_now, x_agent=x_agent,
            )
            if scheduled_report is not None:
                return scheduled_report
            return AdvanceReport(status="idle", step="no_release", detail="no published release found")
        if release.prerelease or release.draft:
            return AdvanceReport(
                status="idle",
                step="not_promoted",
                detail=f"release v{release.version} is not a promoted full release",
                version=release.version,
            )

        version = release.version
        installed = ports.installed_version()
        # An installed version proves nothing while a tracked release still has open PRs, an active halt,
        # an unverified rollout or an unsent final notice: settle that first.
        if installed == version and not _release_unsettled(state, version):
            scheduled_report = _maybe_trigger_scheduled_cut(
                ports, resolved_state_dir, state, settings, now=effective_now, x_agent=x_agent,
            )
            if scheduled_report is not None:
                return scheduled_report
            return AdvanceReport(
                status="idle",
                step="already_installed",
                detail=f"lu-machinery {version} is already installed",
                version=version,
            )

        rel_state = _release_state_entry(state, version)
        if rel_state.get("ready_notified") is True:
            return AdvanceReport(
                status="idle",
                step="already_rolled_out" if rel_state.get("rolled_out") is True else "already_ready",
                detail=(
                    f"lu-machinery {version} rollout already completed"
                    if rel_state.get("rolled_out") is True
                    else f"lu-machinery {version} ready-to-install message already sent"
                ),
                version=version,
            )

        halted = rel_state.get("halted")
        if isinstance(halted, dict):
            halted_step = str(halted.get("step") or "")
            repaired = _red_ci_repaired(ports, rel_state, halted_step, version)
            if resume or repaired is not None:
                rel_state["halted"] = None
                rel_state["resume_generation"] = _resume_generation(rel_state) + 1
                if halted_step.startswith(("canary_", "main_", "rollout_")):
                    stages_to_clear: tuple[str, ...] = ()
                elif halted_step.startswith("post_release"):
                    stages_to_clear = ("post_release",)
                else:
                    stages_to_clear = ("adopt", "post_release")
                for stage_key in stages_to_clear:
                    stage_state = rel_state.get(stage_key)
                    if isinstance(stage_state, dict):
                        if resume and repaired is None and halted_step in {f"{stage_key}_head", f"{stage_key}_ci"}:
                            # Keep the PR/head binding through pending checks and same-head CI retries.
                            continue
                        old_head = _superseded_review_head(stage_state)
                        for tracked_key in ("pr", *_PR_HEAD_KEYS):
                            stage_state.pop(tracked_key, None)
                        if repaired is not None and halted_step == f"{stage_key}_ci":
                            # Bind the exception to the observed PR and green replacement across deferred starts.
                            stage_state.update(pr=repaired.number, head=repaired.head_sha.strip().lower(), red_ci_head=old_head)
                if halted_step == "post_release_start" and isinstance(rel_state.get("post_release"), dict):
                    rel_state["post_release"].pop("started", None)
                _save_state(resolved_state_dir, state)
            else:
                notified = False
                if not halted.get("notified") and isinstance(halted.get("body"), str) and isinstance(halted.get("key"), str):
                    try:
                        notified = ports.notify(halted["body"], halted["key"])
                        if notified:
                            halted["notified"] = True
                            _save_state(resolved_state_dir, state)
                    except AdvanceError:
                        notified = False
                return AdvanceReport(
                    status="stopped",
                    step=str(halted.get("step") or "stopped"),
                    detail=str(halted.get("reason") or "stopped"),
                    version=version,
                    notified=notified,
                    rollback_status=str(halted["rollback_status"]) if halted.get("rollback_status") else None,
                )

        # Any other outcome that saves the state forgets the wait.
        pending_retry = rel_state.pop("retry", None)
        try:
            # Release provenance: no review, enqueue or ready message for an unproven tag.
            digests = extract_release_digests(release, ports.release_tag_commit(release.tag))

            # Stage 1: product adoption PR. Follow-up never starts before adoption is merged.
            adopt_branch = f"release/lu-machinery-{version}"
            adopt_title = f"chore(deps): adopt lu-machinery {version}"
            adopt_prs = ports.list_prs(ports.product_repo, adopt_branch)
            adopt_pr = _select_release_pr(
                adopt_prs, kind="adopt", branch=adopt_branch, expected_title=adopt_title,
            )
            if adopt_pr is None:
                raise AdvanceStopError("adopt_pr", f"no adoption PR found on {ports.product_repo} ({adopt_branch})")
            adopt_result = _advance_pr(
                ports,
                resolved_state_dir,
                state,
                rel_state["adopt"],
                version=version,
                kind="adopt",
                fleet_repo="public",
                repository=ports.product_repo,
                branch=adopt_branch,
                pr=adopt_pr,
                allow_pr_replacement=resume,
            )
            if adopt_result is not None:
                return adopt_result

            # Stage 2: machinery post-release PR (only after adopt PR is MERGED).
            upcoming = release_cut.next_version(version)
            post_branch = f"release/start-{upcoming}"
            post_title = release_cut.BUMP_TITLE.format(released=version, next=upcoming)
            post_prs = ports.list_prs(ports.machinery_repo, post_branch)
            post_pr = _select_release_pr(
                post_prs, kind="post-release", branch=post_branch, expected_title=post_title,
            )
            if post_pr is None:
                post_state = rel_state["post_release"]
                if post_state.get("started") is True:
                    raise AdvanceStopError(
                        "post_release_start",
                        f"prior post-release start for {version} left no PR on {post_branch}; inspect before retrying",
                    )
                if adopt_pr.state != "MERGED":
                    return AdvanceReport(
                        status="waiting",
                        step="adopt_merged",
                        detail=f"PR {ports.product_repo}#{adopt_pr.number} just merged; waiting for settled merge commit",
                        version=version,
                    )
                resolved_x_agent = x_agent or settings.x_agent or _extract_x_agent_from_pr(adopt_pr)
                if not resolved_x_agent or not release_cut._X_AGENT.fullmatch(resolved_x_agent):
                    raise AdvanceStopError(
                        "post_release_start",
                        "missing valid X-Agent trailer to start post-release PR",
                    )
                product_commit = (adopt_pr.merge_commit_sha or "").strip().lower()
                if not _SHA40_RE.fullmatch(product_commit):
                    raise AdvanceStopError(
                        "post_release_start",
                        f"merged adoption PR {ports.product_repo}#{adopt_pr.number} lacks a verified merge commit SHA",
                    )
                verify_product_pin(
                    ports.product_uv_lock(product_commit), digests, machinery_repo=ports.machinery_repo,
                )
                post_state["started"] = True
                _save_state(resolved_state_dir, state)
                ports.start_post_release(
                    resolved_x_agent, product_commit=product_commit, adopt_pr=adopt_pr.number,
                )
                return AdvanceReport(
                    status="advanced",
                    step="post_release_start",
                    detail=f"started post-release PR for {version} ({post_branch}, product pin {product_commit[:12]})",
                    version=version,
                )

            post_result = _advance_pr(
                ports,
                resolved_state_dir,
                state,
                rel_state["post_release"],
                version=version,
                kind="post-release",
                fleet_repo="machinery",
                repository=ports.machinery_repo,
                branch=post_branch,
                pr=post_pr,
                allow_pr_replacement=resume,
            )
            if post_result is not None:
                return post_result

            # Stage 3: both PRs are MERGED and product main pins the wheel.
            verify_product_pin(ports.product_uv_lock(), digests, machinery_repo=ports.machinery_repo)
            rollout_state = rel_state.get("rollout")
            if rollout_state is not None and not isinstance(rollout_state, dict):
                raise AdvanceStateError("state.json has invalid rollout record")
            if installed == version and rollout_state is None:
                rel_state["ready_notified"] = True
                _save_state(resolved_state_dir, state)
                return AdvanceReport(
                    status="idle",
                    step="already_installed",
                    detail=f"lu-machinery {version} is already installed",
                    version=version,
                )
            if settings.rollout.enabled or rollout_state is not None:
                recorded_previous = rollout_state.get("previous_version") if rollout_state else None
                if rollout_state and rollout_state.get("status") == "rolled_out":
                    # Both stages were verified on an earlier tick; only the success notice is outstanding.
                    detail = f"canary and main verified on lu-machinery {version} (upgraded from {recorded_previous})"
                    previous_for_notice = str(recorded_previous)
                else:
                    main_touched = rollout_state is not None and rollout_state.get("stage") == STAGE_MAIN
                    if not settings.rollout.enabled:
                        # The ready-to-install path would mark the release settled with a target unverified.
                        raise AdvanceStopError(
                            "rollout_resume",
                            f"rollout of {version} from {recorded_previous} reached the "
                            f"{STAGE_MAIN if main_touched else STAGE_CANARY} target unverified and rollout is "
                            "disabled; re-enable rollout and run --resume to verify or roll back",
                            rollback_status="not_attempted (rollout disabled)",
                        )
                    if not (
                        hasattr(ports, "previous_verified_version")
                        and hasattr(ports, "install_target")
                        and hasattr(ports, "verify_target")
                        and hasattr(ports, "rollback_target")
                    ):
                        raise AdvanceStopError(
                            "rollout_preflight",
                            "rollout is enabled but ports do not implement canary rollout hooks",
                            rollback_status="not_attempted (no target modified)",
                        )

                    def _mark_rollout(stage: str, previous: str) -> None:
                        # Never move the record back from main: main may have changed on an earlier attempt.
                        reached = STAGE_MAIN if main_touched else stage
                        rel_state["rollout"] = {"status": "in_progress", "stage": reached, "previous_version": previous}
                        _save_state(resolved_state_dir, state)

                    rollout_ports: Any = ports
                    rollout_result = run_canary_rollout(
                        rollout_ports,
                        digests,
                        previous_version=str(recorded_previous) if recorded_previous is not None else None,
                        before_install=_mark_rollout,
                        main_touched=main_touched,
                    )
                    detail = rollout_result.detail
                    previous_for_notice = rollout_result.previous_version
                    rel_state["rollout"] = {"status": "rolled_out", "previous_version": previous_for_notice}
                    rel_state["rolled_out"] = True
                    _save_state(resolved_state_dir, state)
                body = _rolled_out_message(
                    digests,
                    previous_version=previous_for_notice,
                    product_repo=ports.product_repo,
                    adopt_pr=adopt_pr.number,
                    machinery_repo=ports.machinery_repo,
                    post_pr=post_pr.number,
                )
                key = _message_idempotency_key(version, "rolled-out", body)
                notified = ports.notify(body, key)
                rel_state["ready_notified"] = notified
                _save_state(resolved_state_dir, state)
                return AdvanceReport(
                    status="ready",
                    step="rollout_complete",
                    detail=detail,
                    version=version,
                    notified=notified,
                )

            body = _ready_message(
                digests,
                product_repo=ports.product_repo,
                adopt_pr=adopt_pr.number,
                machinery_repo=ports.machinery_repo,
                post_pr=post_pr.number,
            )
            key = _message_idempotency_key(version, "ready", body)
            notified = ports.notify(body, key)
            rel_state["ready_notified"] = notified
            _save_state(resolved_state_dir, state)
            return AdvanceReport(
                status="ready",
                step="ready_to_install",
                detail=f"ready to install lu-machinery {version}",
                version=version,
                notified=notified,
            )
        except AdvanceStopError as exc:
            reason = exc.reason
            if isinstance(exc, AdvanceRetryError):
                retry, should_retry = _retry_record(exc, pending_retry, effective_now)
                if should_retry:
                    rel_state["retry"] = retry
                    _save_state(resolved_state_dir, state)
                    return AdvanceReport(
                        status="waiting", step=exc.step, detail=f"trying again on the next run: {reason}", version=version,
                    )
                reason = f"still refused since {retry['since']}: {reason}"
            return _halt_and_notify(
                ports,
                resolved_state_dir,
                state,
                rel_state,
                version=version,
                step=exc.step,
                reason=reason,
                rollback_status=exc.rollback_status,
            )


def _extract_dispatch_review_receipt(stdout: str, *, head_sha: str) -> dict[str, Any] | None:
    """Locate the single release-review JSON receipt in ``dispatch-review`` stdout.

    ``dispatch-review`` may emit progress notes before the receipt and runtime or placement lines
    after it. Fails closed when no receipt matches or multiple receipt-shaped JSON objects appear.
    """
    candidates: list[dict[str, Any]] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            parsed = json_depth.loads(line, max_depth=128)
        except ValueError:
            continue
        if (
            isinstance(parsed, dict)
            and isinstance(parsed.get("review_status"), str)
            and isinstance(parsed.get("head"), str)
        ):
            candidates.append(parsed)
    if len(candidates) != 1 or candidates[0].get("head") != head_sha:
        return None
    return candidates[0]


class LiveAdvancePorts:
    """Production implementation backed by the existing release, review, publish, and Fleet CLIs."""

    def __init__(
        self,
        *,
        machinery_repo: str,
        product_repo: str,
        machinery_checkout: Path,
        primary: Path,
        runtime_python: Path,
        task_root: Path,
        alert: bool = True,
        machinery_remote: str | None = None,
        product_checkout: Path | None = None,
        rollout_config: RolloutConfig = _DISABLED_ROLLOUT,
    ) -> None:
        self.machinery_repo = machinery_repo
        self.machinery_remote = machinery_remote or f"https://github.com/{machinery_repo}.git"
        self.product_repo = product_repo
        self.machinery_checkout = machinery_checkout
        self.product_checkout = product_checkout
        self.primary = primary
        self.runtime_python = runtime_python
        self.task_root = task_root
        self.alert = alert
        self.rollout_config = rollout_config

    def _record_cwd(self, repository: str) -> Path:
        """Return a real Git checkout for record_cf_verdict even when primary is a non-repo directory."""
        if (self.primary / ".git").exists():
            return self.primary
        candidates = (
            (self.machinery_checkout, self.product_checkout)
            if repository == self.machinery_repo
            else (self.product_checkout, self.machinery_checkout)
        )
        for candidate in candidates:
            if candidate is not None and (candidate / ".git").exists():
                return candidate
        return self.primary

    def _run(
        self,
        argv: Sequence[str | Path],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
        input_bytes: bytes | None = None,
        timeout: int = 120,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [str(part) for part in argv]
        try:
            return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                cmd,
                cwd=cwd or self.primary,
                env=dict(env) if env is not None else None,
                input=input_bytes.decode("utf-8") if input_bytes is not None else None,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise AdvanceProbeError(f"command failed ({cmd[0]}): {_single_line(str(exc))}") from None

    def release_cut_busy(self) -> bool:
        proc = self._run(
            ["git", "-C", self.machinery_checkout, "rev-parse", "--path-format=absolute", "--git-common-dir"],
            env=release_cut.sanitized_git_env(),
            timeout=30,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return False
        lock_path = Path(proc.stdout.strip()) / "release-cut.lock"
        if not lock_path.exists():
            return False
        try:
            with lock_path.open("a") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                fcntl.flock(handle, fcntl.LOCK_UN)
        except OSError:
            return False
        return False

    def installed_version(self) -> str | None:
        try:
            return importlib.metadata.version("lu-machinery")
        except importlib.metadata.PackageNotFoundError:
            return None

    def latest_release(self, machinery_repo: str) -> ReleaseInfo | None:
        proc = self._run(
            [
                "gh", "release", "view", "--repo", machinery_repo,
                "--json", "tagName,isPrerelease,isDraft,assets,body",
            ],
            timeout=60,
        )
        if proc.returncode != 0:
            if "release not found" in (proc.stderr or "").lower():
                return None
            raise AdvanceProbeError(f"gh release view failed: {_single_line(proc.stderr or proc.stdout)}")
        try:
            data = json_depth.loads(proc.stdout, max_depth=128)
        except ValueError as exc:
            raise AdvanceProbeError(f"invalid release JSON: {exc}") from None
        if not isinstance(data, dict):
            raise AdvanceProbeError("release payload must be a JSON object")
        tag = str(data.get("tagName") or "")
        match = _TAG_VERSION_RE.fullmatch(tag)
        if match is None:
            raise AdvanceStopError("release", f"latest release tag {tag!r} is not a semantic version")
        raw_assets = data.get("assets")
        if not isinstance(raw_assets, list):
            raise AdvanceProbeError("release assets field is not a list")
        assets: list[ReleaseAsset] = []
        for item in raw_assets:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                assets.append(
                    ReleaseAsset(
                        name=item["name"],
                        digest=str(item.get("digest") or ""),
                        state=str(item.get("state") or ""),
                    )
                )
        return ReleaseInfo(
            version=match.group(1),
            tag=tag,
            prerelease=bool(data.get("isPrerelease")),
            draft=bool(data.get("isDraft")),
            body=str(data.get("body") or ""),
            assets=tuple(assets),
        )

    def release_tag_commit(self, tag: str) -> str:
        """Return the commit ``tag`` peels to, only if it was itself a ``main`` head (first-parent history)."""
        step = "release_provenance"
        env = {**sanitized_git_env(strip_config_injection=True), "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}
        tag_ref = f"refs/tags/{tag}"
        with tempfile.TemporaryDirectory(prefix="lu-release-tag-") as scratch:

            def git(*args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
                return self._run(["git", "-C", scratch, *args], env=env, timeout=timeout)

            init = git("init", "--quiet", "--bare", "--template=", ".")
            if init.returncode != 0:
                raise AdvanceProbeError(f"cannot create a scratch repository: {_single_line(init.stderr)}")
            # Commits only (tree:0). Background maintenance would race with the scratch cleanup.
            fetched = git(
                "fetch", "--quiet", "--no-tags", "--no-auto-maintenance", "--filter=tree:0", "--",
                self.machinery_remote, "+refs/heads/main:refs/heads/main", f"+{tag_ref}:{tag_ref}",
                timeout=300,
            )
            if fetched.returncode != 0:
                detail = _single_line(fetched.stderr)
                if "couldn't find remote ref" in fetched.stderr:
                    raise AdvanceStopError(step, f"main or release tag {tag} is missing: {detail}")
                raise AdvanceProbeError(f"cannot fetch main and release tag {tag}: {detail}")
            peeled = git("rev-parse", "--verify", "--quiet", f"{tag_ref}^{{commit}}")
            commit = peeled.stdout.strip()
            if peeled.returncode != 0 or not _SHA40_RE.fullmatch(commit):
                raise AdvanceStopError(step, f"release tag {tag} does not name a commit")
            history = git("rev-list", "--first-parent", "refs/heads/main")
            if history.returncode != 0:
                raise AdvanceProbeError(f"cannot read main history: {_single_line(history.stderr)}")
        if commit not in history.stdout.split():
            raise AdvanceStopError(step, f"release tag {tag} commit {commit} is not on main's first-parent history")
        return commit

    def product_uv_lock(self, ref: str = "main") -> str:
        if ref != "main" and not _SHA40_RE.fullmatch(ref):
            raise AdvanceStopError("product_pin", f"invalid product ref {ref!r}")
        proc = self._run(
            [
                "gh", "api", "--method", "GET", f"repos/{self.product_repo}/contents/uv.lock?ref={ref}",
                "-H", "Accept: application/vnd.github.raw",
            ],
            timeout=60,
        )
        if proc.returncode != 0:
            detail = _single_line(proc.stderr)
            if "(HTTP 404)" in proc.stderr or "(HTTP 422)" in proc.stderr:
                raise AdvanceStopError("product_pin", f"{self.product_repo} {ref} has no readable uv.lock: {detail}")
            raise AdvanceProbeError(f"cannot read uv.lock from {self.product_repo} {ref}: {detail}")
        return proc.stdout

    def list_prs(self, repository: str, branch: str) -> list[PullRequestInfo]:
        proc = self._run(
            [
                "gh", "pr", "list", "--repo", repository, "--head", branch, "--state", "all",
                "--json", "number,title,state,isDraft,headRefName,headRefOid,baseRefName,isCrossRepository,labels,url,commits,mergeCommit",
            ],
            timeout=60,
        )
        if proc.returncode != 0:
            raise AdvanceProbeError(f"gh pr list failed for {repository}: {_single_line(proc.stderr or proc.stdout)}")
        try:
            rows = json_depth.loads(proc.stdout, max_depth=256)
        except ValueError as exc:
            raise AdvanceProbeError(f"invalid PR list JSON: {exc}") from None
        if not isinstance(rows, list):
            raise AdvanceProbeError("PR list payload is not a list")
        result: list[PullRequestInfo] = []
        for row in rows:
            if not isinstance(row, dict) or type(row.get("number")) is not int:
                continue
            labels = tuple(
                str(item["name"])
                for item in (row.get("labels") or [])
                if isinstance(item, dict) and isinstance(item.get("name"), str)
            )
            commits = tuple(
                str(item.get("messageBody") or "")
                for item in (row.get("commits") or [])
                if isinstance(item, dict)
            )
            raw_merge = row.get("mergeCommit")
            merge_commit_sha = (
                raw_merge["oid"].strip().lower()
                if isinstance(raw_merge, dict) and isinstance(raw_merge.get("oid"), str) and raw_merge["oid"].strip()
                else None
            )
            result.append(
                PullRequestInfo(
                    number=row["number"],
                    title=str(row.get("title") or ""),
                    state=str(row.get("state") or ""),
                    draft=bool(row.get("isDraft")),
                    head_ref_name=str(row.get("headRefName") or ""),
                    head_sha=str(row.get("headRefOid") or ""),
                    base_ref_name=str(row.get("baseRefName") or ""),
                    cross_repository=bool(row.get("isCrossRepository")),
                    labels=labels,
                    url=str(row.get("url") or ""),
                    commit_bodies=commits,
                    merge_commit_sha=merge_commit_sha,
                )
            )
        return result

    def queue_status(self, repository: str, pr_number: int, branch: str) -> QueueStatus:
        from lu_machinery.common import github_client

        proc = self._run(
            [
                self.runtime_python, "-I", "-m", "lu_machinery.publish",
                "read", "queue-status", "--repo", repository, "--number", str(pr_number), "--branch", branch,
            ],
            cwd=self.primary,
            timeout=60,
        )
        if proc.returncode != 0:
            raise AdvanceProbeError(
                f"queue-status failed for {repository}#{pr_number}: {_single_line(proc.stderr or proc.stdout)}"
            )
        try:
            doc = github_client.parse_graphql_envelope(proc.stdout)
            pr = doc["data"]["repository"]["pullRequest"]
        except (ValueError, KeyError, TypeError) as exc:
            raise AdvanceProbeError(f"unreadable queue-status for {repository}#{pr_number}: {exc}") from None
        if not isinstance(pr, dict):
            raise AdvanceProbeError(f"missing pullRequest in queue-status for {repository}#{pr_number}")
        raw_enabled = pr.get("isMergeQueueEnabled")
        return QueueStatus(
            state=str(pr.get("state") or ""),
            merged=bool(pr.get("merged")),
            head_sha=str(pr.get("headRefOid") or ""),
            in_merge_queue=bool(pr.get("isInMergeQueue")),
            merge_queue_enabled=raw_enabled if type(raw_enabled) is bool else None,
            merge_state_status=str(pr.get("mergeStateStatus") or ""),
        )

    def review_tier(self, repository: str, pr_number: int) -> str:
        proc = self._run(
            [
                self.runtime_python, "-I", "-m", "lu_machinery.review.tiers",
                "--repository", repository, "--pr", str(pr_number),
            ],
            cwd=self.primary,
            timeout=120,
        )
        if proc.returncode != 0:
            raise AdvanceProbeError(
                f"review.tiers failed for {repository}#{pr_number}: {_single_line(proc.stderr or proc.stdout)}"
            )
        try:
            data = json_depth.loads(proc.stdout, max_depth=64)
        except ValueError as exc:
            raise AdvanceProbeError(f"invalid review.tiers JSON: {exc}") from None
        if not isinstance(data, dict):
            raise AdvanceProbeError("review.tiers returned malformed payload")
        tier = data.get("tier")
        if not isinstance(tier, str):
            raise AdvanceProbeError("review.tiers returned malformed payload")
        return tier.strip()

    def pr_comments(self, repository: str, pr_number: int) -> tuple[str, list[dict[str, Any]]]:
        from lu_machinery.orchestration.integration_sweep import GitHubAdapter, SweepError

        try:
            adapter = GitHubAdapter(self.primary)
            login = adapter.identity()
            comments = adapter.comments(repository, pr_number)
        except (SweepError, OSError, RuntimeError, ValueError) as exc:
            raise AdvanceProbeError(f"comment lookup failed for {repository}#{pr_number}: {exc}") from None
        return login, [dict(item) for item in comments]

    def list_review_runs(self, repository: str, pr_number: int, branch: str) -> list[ReviewRun]:
        from lu_machinery.orchestration.task_record_store import task_archive_lock
        from lu_machinery.review import record_cf_verdict
        from lu_machinery.review.review_lineage import LineageRefused, lineage_runs, review_records

        if not self.task_root.is_dir():
            return []
        try:
            with task_archive_lock(self.task_root):
                records = review_records(self.task_root, repository=repository)
                runs = lineage_runs(
                    self.task_root,
                    repository=repository,
                    number=pr_number,
                    branch=branch,
                    records=records,
                )
        except (LineageRefused, record_cf_verdict.RecordError, OSError, RuntimeError, ValueError) as exc:
            raise AdvanceStopError("review", f"review lineage check failed: {_single_line(str(exc))}") from None
        return list(runs)

    def dispatch_review(self, fleet_repo: str, pr_number: int, kind: str, head_sha: str) -> bool:
        argv, env = self._release_cut_invocation(
            "dispatch-review", "--repo", fleet_repo, "--pr", str(pr_number), "--kind", kind,
            "--expected-head", head_sha,
        )
        proc = self._run(argv, cwd=self.primary, env=env, timeout=300)
        if proc.returncode not in (0, release_cut.EXIT_WAITING_CI):
            raise _refused(
                f"{kind.replace('-', '_')}_dispatch_review",
                f"dispatch-review refused: {_single_line(proc.stderr or proc.stdout)}",
                proc,
            )

        receipt = _extract_dispatch_review_receipt(proc.stdout, head_sha=head_sha)
        if receipt is None:
            raise AdvanceStopError("dispatch_review", "missing or mismatched release review receipt")
        status = receipt.get("review_status")
        if status == "waiting_ci":
            return False  # Older commands returned this receipt with exit 0.
        if proc.returncode == release_cut.EXIT_WAITING_CI:
            raise AdvanceStopError("dispatch_review", "CI wait exit without a waiting_ci receipt")
        if status not in ("dispatched", "already_in_flight", "already_completed", "already_approved", "trivial_skipped"):
            raise AdvanceStopError("dispatch_review", "unexpected release review status")
        return True

    def record_verdict(
        self,
        task_id: str,
        run_nonce: str | None,
        pr_number: int,
        repository: str,
        head_sha: str,
        branch: str,
        result_sha256: str | None,
    ) -> dict[str, Any]:
        from lu_machinery.dispatcher import store as task_store
        from lu_machinery.orchestration.fleet_repos import same_repository
        from lu_machinery.orchestration.task_record_store import read_task_record

        record_file = self.task_root / f"{task_id}.json"
        with task_store.task_state_lock(record_file):
            if run_nonce is not None:
                try:
                    live = read_task_record(record_file)
                except (OSError, ValueError):
                    live = None
                if (
                    not isinstance(live, dict)
                    or live.get("status") != "done"
                    or live.get("run_nonce") != run_nonce
                    or (result_sha256 is not None and live.get("result_sha256") != result_sha256)
                    or str(live.get("pinned_head") or "").lower() != head_sha
                    or live.get("review_branch") != branch
                    or not same_repository(live.get("repository"), repository)
                ):
                    raise AdvanceStopError(
                        "record_review",
                        f"task {task_id} changed or no longer matches exact review identity under lock",
                    )
            proc = self._run(
                [
                    self.runtime_python, "-I", "-m", "lu_machinery.review.record_cf_verdict",
                    "--task-id", task_id, "--pr", str(pr_number), "--review-mode", "cross_family",
                ],
                cwd=self._record_cwd(repository),
                timeout=600,
            )
        if proc.returncode != 0:
            raise _refused(
                "record_review",
                f"record_cf_verdict refused {task_id}: {_single_line(proc.stderr or proc.stdout)}",
                proc,
            )
        try:
            receipt = json_depth.loads(proc.stdout, max_depth=128)
        except ValueError as exc:
            raise AdvanceStopError("record_review", f"invalid recorder JSON for {task_id}: {exc}") from None
        if not isinstance(receipt, dict):
            raise AdvanceStopError("record_review", f"recorder output for {task_id} is not a JSON object")
        return receipt

    def pr_checks_rollup(
        self, repository: str, pr_number: int
    ) -> tuple[dict[str, Any], Callable[[str], object]]:
        return read_pr_checks_rollup(self._run, repository, pr_number)

    def queue_pr(self, repository: str, pr_number: int, head_sha: str, *, expect_queue: bool) -> None:
        proc = self._run(
            [
                self.runtime_python, "-I", "-m", "lu_machinery.publish",
                "pr-merge", "--repo", repository, "--number", str(pr_number),
                "--match-head", head_sha, "--expect-queue", "true" if expect_queue else "false",
            ],
            cwd=self.primary,
            timeout=120,
        )
        if proc.returncode != 0:
            raise AdvanceStopError(
                "queue",
                f"publish pr-merge refused {repository}#{pr_number}@{head_sha[:12]}: "
                f"{_single_line(proc.stderr or proc.stdout)}",
            )

    def _release_cut_invocation(self, *args: str) -> tuple[list[str | Path], dict[str, str] | None]:
        """Run ``lu_machinery.release_cut`` from the same trusted package that is running ``release_advance``."""
        try:
            base, package_root = release_cut._running_module_base("lu_machinery.release_cut")
        except release_cut.CutError:
            base, package_root = [self.runtime_python, "-I", "-m", "lu_machinery.release_cut"], None
        if package_root is None:
            return [*base, *args], None
        env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
        env["PYTHONPATH"] = str(package_root)
        return [*base, *args], env

    def start_post_release(self, x_agent: str, *, product_commit: str, adopt_pr: int) -> None:
        if not _SHA40_RE.fullmatch(product_commit):
            raise AdvanceStopError("post_release_start", f"invalid product commit SHA {product_commit!r}")
        if type(adopt_pr) is not int or adopt_pr <= 0:
            raise AdvanceStopError("post_release_start", f"invalid adoption PR number {adopt_pr!r}")
        argv, env = self._release_cut_invocation(
            "post-release", "--x-agent", x_agent,
            "--product-commit", product_commit,
            "--adopt-pr", str(adopt_pr),
            "--no-alert",
        )
        proc = self._run(
            argv,
            cwd=self.primary,
            env=env,
            timeout=900,
        )
        if proc.returncode != 0:
            raise AdvanceStopError(
                "post_release_start",
                f"release_cut post-release failed: {_single_line(proc.stderr or proc.stdout)}",
            )

    def _rollout_target(self, stage: str) -> RolloutTargetConfig:
        target = self.rollout_config.canary if stage == STAGE_CANARY else self.rollout_config.main if stage == STAGE_MAIN else None
        if target is None:
            raise AdvanceStopError("rollout_config", f"missing rollout target configuration for stage {stage!r}")
        return target

    def previous_verified_version(self) -> str | None:
        return self.installed_version()

    def install_target(self, stage: str, digests: ReleaseDigests, *, previous_version: str) -> None:
        target = self._rollout_target(stage)
        argv = _render_command_argv(
            target.install_command,
            values={
                "version": digests.version,
                "previous_version": previous_version,
                "wheel_sha256": digests.wheel_sha256,
                "commit_sha": digests.commit_sha,
            },
        )
        proc = self._run(argv, cwd=self.primary, timeout=600)
        if proc.returncode != 0:
            raise AdvanceStopError(
                f"{stage}_install",
                f"{target.name} install exited {proc.returncode}: {_single_line(proc.stderr or proc.stdout)}",
            )

    def verify_target(self, stage: str, expected_version: str) -> TargetHealthResult:
        target = self._rollout_target(stage)
        values = {"version": expected_version, "previous_version": expected_version}
        health_argv = _render_command_argv(target.health_command, values=values)
        health_proc = self._run(health_argv, cwd=self.primary, timeout=120)
        if health_proc.returncode != 0:
            return TargetHealthResult(
                healthy=False,
                observed_version=None,
                detail=f"{target.name} health exited {health_proc.returncode}: {_single_line(health_proc.stderr or health_proc.stdout)}",
            )
        version_argv = _render_command_argv(target.version_command, values=values)
        version_proc = self._run(version_argv, cwd=self.primary, timeout=60)
        if version_proc.returncode != 0:
            return TargetHealthResult(
                healthy=False,
                observed_version=None,
                detail=f"{target.name} version check exited {version_proc.returncode}: {_single_line(version_proc.stderr or version_proc.stdout)}",
            )
        observed = _parse_observed_version(version_proc.stdout)
        if observed is None:
            return TargetHealthResult(
                healthy=False,
                observed_version=None,
                detail=f"{target.name} returned unreadable runtime version: {_single_line(version_proc.stdout)}",
            )
        return TargetHealthResult(
            healthy=True,
            observed_version=observed,
            detail=f"{target.name} healthy on {observed}",
        )

    def rollback_target(
        self, stage: str, previous_version: str, *, failed_version: str,
    ) -> TargetHealthResult:
        target = self._rollout_target(stage)
        argv = _render_command_argv(
            target.rollback_command,
            values={"version": failed_version, "previous_version": previous_version},
        )
        proc = self._run(argv, cwd=self.primary, timeout=600)
        if proc.returncode != 0:
            return TargetHealthResult(
                healthy=False,
                observed_version=None,
                detail=f"{target.name} rollback exited {proc.returncode}: {_single_line(proc.stderr or proc.stdout)}",
            )
        return self.verify_target(stage, previous_version)

    def scheduled_cut_candidate(self) -> ScheduledCutCandidate:
        """Inspect machinery main and CI Gate state in a clean bare scratch clone for scheduled window gating."""
        env = {**sanitized_git_env(strip_config_injection=True), "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}
        with tempfile.TemporaryDirectory(prefix="lu-release-window-") as scratch:
            clone = Path(scratch) / "machinery"
            cloned = self._run(
                ["git", "clone", "--quiet", "--no-checkout", "--", self.machinery_remote, clone],
                env=env,
                timeout=300,
            )
            if cloned.returncode != 0:
                raise AdvanceProbeError(f"cannot clone {self.machinery_repo}: {_single_line(cloned.stderr)}")

            def git(*args: str) -> str:
                proc = self._run(["git", "-C", clone, *args], env=env, timeout=60)
                if proc.returncode != 0:
                    raise AdvanceProbeError(f"git {' '.join(args[:2])} failed: {_single_line(proc.stderr)}")
                return proc.stdout.strip()

            head = git("rev-parse", "refs/remotes/origin/main^{commit}")
            last_tag = git("describe", "--tags", "--abbrev=0", "--match", release_cut._TAG_GLOB, head)
            tag_commit = git("rev-parse", f"{last_tag}^{{commit}}")
            baseline = self._last_full_release_tag(clone, last_tag, env=env)
            titles = tuple(git("log", "--first-parent", "--format=%s", f"{baseline}..{head}").splitlines())
            try:
                changed_paths = release_cut.non_bump_changed_paths(clone, baseline, head)
            except (OSError, subprocess.SubprocessError) as exc:
                raise AdvanceProbeError(f"cannot inspect changed paths: {_single_line(str(exc))}") from None
            versions: dict[str, str] = {}
            for name in release_cut.VERSION_FILES:
                versions.update(release_cut.version_of(name, git("show", f"{head}:{name}")))
            tags = tuple(git("tag", "--list", "v*").splitlines())
            changelog = git("show", f"{head}:CHANGELOG.md")

        runs_proc = self._run(
            [
                "gh", "run", "list", "-R", self.machinery_repo, "--commit", head,
                "--workflow", release_cut.CI_WORKFLOW,
                "--json", "headSha,conclusion,status,event,databaseId", "--limit", "20",
            ],
            timeout=120,
        )
        if runs_proc.returncode != 0:
            raise AdvanceProbeError(
                f"gh run list failed for {self.machinery_repo}@{head[:12]}: "
                f"{_single_line(runs_proc.stderr or runs_proc.stdout)}"
            )
        try:
            run_rows = json_depth.loads(runs_proc.stdout, max_depth=256)
        except ValueError as exc:
            raise AdvanceProbeError(f"invalid CI run list JSON: {exc}") from None
        if not isinstance(run_rows, list):
            raise AdvanceProbeError("CI run list payload is not a list")
        return ScheduledCutCandidate(
            head=head,
            last_tag=last_tag,
            last_tag_commit=tag_commit,
            baseline=baseline,
            titles=titles,
            changed_paths=changed_paths,
            versions=versions,
            tags=tags,
            runs=tuple(row for row in run_rows if isinstance(row, dict)),
            changelog=changelog,
        )

    def _last_full_release_tag(self, clone: Path, tag: str, *, env: Mapping[str, str]) -> str:
        current = tag
        while True:
            viewed = self._run(
                ["gh", "release", "view", current, "-R", self.machinery_repo, "--json", "isPrerelease,isDraft"],
                timeout=60,
            )
            if viewed.returncode != 0:
                if "release not found" not in (viewed.stderr or "").lower():
                    raise AdvanceProbeError(
                        f"gh release view {current} failed: {_single_line(viewed.stderr or viewed.stdout)}"
                    )
                is_full = False
            else:
                try:
                    data = json_depth.loads(viewed.stdout, max_depth=64)
                except ValueError as exc:
                    raise AdvanceProbeError(f"invalid release view JSON for {current}: {exc}") from None
                is_full = isinstance(data, dict) and data.get("isPrerelease") is False and data.get("isDraft") is False
            if is_full:
                return current
            prev = self._run(
                ["git", "-C", clone, "describe", "--tags", "--abbrev=0", "--match", release_cut._TAG_GLOB, f"{current}^"],
                env=env,
                timeout=60,
            )
            if prev.returncode != 0 or not prev.stdout.strip():
                return current
            current = prev.stdout.strip()

    def start_scheduled_cut(self, x_agent: str, *, window_slot: str) -> str | None:
        """Run the scheduled cut for the window advance admitted; return the cut's skip reason, if any.

        The cut is pinned to that window (``--now`` at the slot start, ``--windows-utc`` naming the slot)
        so a configured window or grace, or a clone that outlasts the grace, cannot make it skip a window
        advance already approved.
        """
        slot_start = _parse_window_slot(window_slot)
        argv, env = self._release_cut_invocation(
            "cut", "--scheduled", "--x-agent", x_agent, "--no-alert",
            "--now", slot_start.isoformat(),
            "--windows-utc", slot_start.strftime("%H:%M"),
        )
        proc = self._run(argv, cwd=self.primary, env=env, timeout=3600)
        if proc.returncode != 0:
            reason = f"release_cut cut --scheduled exited {proc.returncode} in window {window_slot}: {_cut_failure(proc)}"
            if proc.returncode == release_cut.EXIT_NOT_ADMITTED:
                raise AdvanceRetryError("scheduled_cut_start", reason, cause="admission")
            raise AdvanceStopError("scheduled_cut_start", reason)
        skipped = _CUT_SKIP_LINE_RE.search(proc.stdout or "")
        return skipped.group(1) if skipped else None

    def notify(self, body: str, idempotency_key: str) -> bool:
        if not self.alert:
            print(f"alert suppressed (--no-alert): {body.splitlines()[0]}")
            return False
        proc = self._run(
            [
                self.runtime_python, "-I", "-m", "lu_machinery.fleet_comms",
                "channel", "publish", "cto", "-",
                "--sender", ALERT_SENDER, "--source", ALERT_SOURCE,
                "--recipient", ALERT_RECIPIENT, "--idempotency-key", idempotency_key,
            ],
            cwd=self.primary,
            input_bytes=body.encode("utf-8"),
            timeout=120,
        )
        if proc.returncode != 0:
            raise AdvanceProbeError(
                f"Fleet Comms publish failed: {_single_line(proc.stderr or proc.stdout)}"
            )
        return True


def _build_live_ports(*, alert: bool, rollout_config: RolloutConfig = _DISABLED_ROLLOUT) -> LiveAdvancePorts:
    from lu_machinery.common.git_credentials import SelectorError, active_slug
    from lu_machinery.common.task_store_paths import tasks_dir
    from lu_machinery.dispatcher.git import resolve_repo

    machinery_checkout, machinery = resolve_repo("machinery")
    product_checkout, product = resolve_repo()
    try:
        machinery_repo, _ = active_slug(machinery, key=machinery.get("key"))
        product_repo, _ = active_slug(product, key=product.get("key"))
    except (SelectorError, ValueError, OSError) as exc:
        raise AdvanceProbeError(f"fleet repository selector failed: {exc}") from None
    bound = release_cut._bound_interpreters()
    runtime_python = bound[1] if bound is not None else project_interpreter()
    return LiveAdvancePorts(
        machinery_repo=machinery_repo,
        product_repo=product_repo,
        machinery_checkout=machinery_checkout,
        product_checkout=product_checkout,
        primary=primary_root(),
        runtime_python=runtime_python.absolute(),
        task_root=tasks_dir(),
        alert=alert,
        rollout_config=rollout_config,
    )


def register_subparser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    """Attach the ``advance`` subcommand to ``release_cut``'s CLI parser."""
    text = (
        "Advance the newest cut release by one due step (scheduled window cut, review, queue PR, "
        "post-release, canary-first rollout with rollback, or notify)"
    )
    cmd = subparsers.add_parser(
        "advance",
        help=text,
        description=text + ".\nDisable via ~/.config/machinery/release_advance.json with {\"enabled\": false}.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -I -m lu_machinery.release_cut advance\n"
            "  .venv/bin/python -I -m lu_machinery.release_cut advance --json\n"
            "  .venv/bin/python -I -m lu_machinery.release_cut advance --scheduled-cut --json\n"
            "  .venv/bin/python -I -m lu_machinery.release_cut advance --resume\n\n"
            "Outputs: one summary line on stdout (plus JSON with --json).\n"
            "Exit codes: 0 idle, waiting, disabled, busy, advanced, or ready; 1 stopped or error; 2 invalid input.\n"
            "Related: docs/runbooks/release-advance.md."
        ),
    )
    cmd.add_argument(
        "--x-agent",
        default=None,
        help="Optional <agent>/<task-or-seat> trailer used when starting scheduled cuts or post-release PRs",
    )
    cmd.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="State and lock directory (default: release_advance store under the configured state root)",
    )
    cmd.add_argument("--json", action="store_true", help="Print JSON report in addition to the summary line")
    cmd.add_argument("--no-alert", action="store_true", help="Print instead of publishing to claude-cto")
    cmd.add_argument(
        "--scheduled-cut",
        action="store_true",
        default=None,
        help="Enable 04:00/17:00 UTC batched cut-window checks when idle (overrides config scheduled_cut=false)",
    )
    cmd.add_argument(
        "--now",
        type=release_cut._utc_timestamp_value,
        default=None,
        help="Optional ISO-8601 UTC timestamp override for scheduled release window evaluation",
    )
    cmd.add_argument(
        "--resume",
        action="store_true",
        help="Clear a recorded stop for the newest release after manual repair",
    )
    return cmd


def run_cli(args: argparse.Namespace) -> int:
    """Execute ``release_cut advance``."""
    if os.environ.get(_REQUIRED_ENV_CHECK):
        print("release_cut advance runs on the host, outside a dispatched worker", file=sys.stderr)
        return 2
    x_agent: str | None = args.x_agent
    if x_agent is not None and not release_cut._X_AGENT.fullmatch(x_agent):
        print(
            f"release-advance failed: --x-agent {x_agent!r} must match <agent>/<task-or-seat>",
            file=sys.stderr,
        )
        return 2
    try:
        settings = load_settings()
        if not settings.enabled:
            report = AdvanceReport(status="disabled", step="disabled", detail="release_advance disabled by setting")
        else:
            ports = _build_live_ports(alert=not args.no_alert, rollout_config=settings.rollout)
            report = advance_release(
                ports,
                state_dir=args.state_dir.expanduser().resolve() if args.state_dir else None,
                x_agent=x_agent,
                resume=bool(args.resume),
                now=getattr(args, "now", None),
                scheduled_cut=True if getattr(args, "scheduled_cut", None) else None,
            )
    except (AdvanceError, release_cut.CutError, OSError, ValueError) as exc:
        print(f"release-advance failed: {exc}", file=sys.stderr)
        return 1

    print(report.summary_line())
    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    return 1 if report.status == "stopped" else 0
