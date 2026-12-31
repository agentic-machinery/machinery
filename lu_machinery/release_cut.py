"""Cut one lu-machinery release from main's HEAD, then publish it and open its adoption.

``docs/release.md`` ("Cut a release") is the procedure; this command is its only
implementation. One run releases main's HEAD (there is no release PR). It builds once,
installs the wheelhouse into a clean environment and runs every candidate gate before the
tag: the product tests that import or read a wheel file the release changes, the Node and
packaged-resource checks, the review-contract canary, and consumer acceptance (test
collection, product key tests and Verify Agent Deployment) on an equivalent local adoption
tree using a fresh disposable overlay. Any outcome but a pass publishes nothing, pushes no
adoption branch and consumes no version, so a paired dry run before every cut is not needed
(``--dry-run`` stays opt-in). Only then does it tag main's HEAD, publish a GitHub
pre-release with downloaded-asset SHA-256 verification, open the product's draft adopt PR
with lock verification against the downloaded wheel, promote the release to Latest, mark
the adopt PR ready and hand off its review pending green CI, then release ``release-cut.lock`` so
``release_cut advance`` (``lu_machinery/release_advance.py``) finishes adoption and opens
the post-release PR only after the adopt PR is merged. Any failure stops the run and
alerts ``claude-cto`` through Fleet Comms. Published files are never replaced and a tag
is never moved: a failed pre-release is marked withdrawn and the next version replaces it.
"""
from __future__ import annotations

import argparse
import ast
import datetime as dt
import fcntl
import hashlib
import io
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import sysconfig
import tempfile
import textwrap
import threading
import time
import tomllib
import zipfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, Literal

from lu_machinery import host_context, release_proofs
from lu_machinery.common import json_depth, task_scratch, test_slots
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.common.repo_root import (
    ENV_ALIASES,
    INTERPRETER_ENV,
    LU_INTERPRETER_ENV,
    MACHINERY_ENV_VARS,
    PRIMARY_ROOT_ENV,
    PRODUCT_ROOT_ENV,
    product_tree_path,
)

# The post-release PR's title. A range holding only these PRs is unchanged.
BUMP_TITLE = "chore(release): record {released} and start {next}"
_BUMP = re.compile(r"chore\(release\): record \d+\.\d+\.\d+ and start \d+\.\d+\.\d+( \(#\d+\))?")
_VERSION = re.compile(r"([0-9]{1,9})\.([0-9]{1,9})\.([0-9]{1,9})")
# Same value grammar as lu_machinery.ci.check_agent_attribution (``X-Agent: <agent>/<task-id>``).
_X_AGENT = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*/[A-Za-z0-9._-]+")
# The contract canary's outer deadline before its admission wait: route run (1200 s), settlement and cleanup.
_CANARY_ALLOWANCE_S = 2400
# The 3.3 GB failed cut on 27 December still had consumer checks to run. Allow
# for the clones, wheelhouse, parallel Node copies and disposable consumer venv.
_CUT_SCRATCH_BYTES = 4 * 2**30  # not-a-parameter: estimated footprint of the cut's fixed build and acceptance steps
_CUT_TASK_ID = "lu-release-cut"
# Product affected-test execution timeout is kept strictly separate from test-slot queue wait (#2915).
PRODUCT_TESTS_EXEC_TIMEOUT_S = 1800
SLOT_WAIT_ATTEMPT_TIMEOUT_S = 300.0
SLOT_WAIT_MAX_ATTEMPTS = 3
SLOT_WAIT_BACKOFF_BASE_S = 15.0
SLOT_WAIT_BACKOFF_CAP_S = 60.0
_EXEC_TIMEOUT_GRACE_S = 60
_SUPERVISOR_PIPE_MAX_BYTES = 64
_SLOT_QUEUE_OUTPUT_LIMIT = 4096
_SLOT_ENV_PASSTHROUGH = (
    test_slots.ENABLE_ENV,
    test_slots.COUNT_ENV,
    test_slots.DIR_ENV,
    test_slots.SCRATCH_ROOT_ENV,
)
# ``X-Verified`` lines (docs/runbooks/agent-attribution.md): only checks the cut already ran when it writes the commit.
# The adopt commit follows the product tests the release changes, the Node and packaged-resource checks, the
# contract canary, pre-tag consumer acceptance and published asset readback, so its line names them.
_ADOPT_VERIFIED = ("X-Verified: release_cut preflight, wheel build, clean install, product tests the release changes, "
                   "Node and packaged-resource checks, contract canary, consumer acceptance and published asset SHA-256 check")
_POST_RELEASE_VERIFIED = "X-Verified: release_cut changelog replay and version-file replay"
_TAG_GLOB = "v[0-9]*.[0-9]*.[0-9]*"
_PR_SUFFIX = re.compile(r"^(?P<text>.*?) \(#(?P<pr>\d+)\)$")
_CONVENTIONAL = re.compile(r"^(?P<type>[a-z]+)(?:\([^)]*\))?!?: (?P<desc>.+)$")
# Unreleased is empty when the next non-blank text starts a release (its anchor, then its heading)
# or is the trailing block of link definitions; anything else is hand-written content.
_UNRELEASED = "## [Unreleased]\n\n"
_RELEASE_START = re.compile(r'<a id="v(\d+\.\d+\.\d+)"></a>\n## \[\1\] - ')
_RELEASE_START_LINE = re.compile(r'(?m)^<a id="v(\d+\.\d+\.\d+)"></a>\n## \[\1\] - ')
_LINK_DEFINITION = re.compile(r"\[[^\]\n]+\]: \S+")
_SUBSECTION_HEADING = re.compile(r"^###\s+(.+?)\s*$")
_NON_SUBSECTION_HEADING = re.compile(r"^#{1,2}\s+")
_HTML_ANCHOR = re.compile(r'^<a\s+id="[^"]*"\s*></a>$')
_BULLET_PREFIX = re.compile(r"^[-*]\s+")
_PR_LINK_SUFFIX = re.compile(r"\s+\(\[#\d+\]\(https://github\.com/[^)\s]+/pull/\d+\)\)$")
_PR_NUM_SUFFIX = re.compile(r"\s+\(#\d+\)$")
_REMOVAL_WORDS = frozenset({"remove", "removes", "retire", "retires", "delete", "deletes", "drop", "drops"})
SECTIONS = ("Added", "Changed", "Fixed", "Removed")
_CANONICAL_SECTIONS = {name.casefold(): name for name in SECTIONS}
VERSION_FILES = ("pyproject.toml", "package.json", "package-lock.json")
ALERT_RECIPIENT = "claude-cto"
_PROXY_VARIABLES = frozenset({"http_proxy", "https_proxy", "no_proxy", "all_proxy"})
CI_WORKFLOW = "CI Gate"
# Scheduled UTC release windows (#3012): 04:00 UTC and 17:00 UTC, replacing the single 06:00 UTC train.
SCHEDULED_RELEASE_WINDOWS_UTC: tuple[tuple[int, int], ...] = ((4, 0), (17, 0))
SCHEDULED_WINDOW_GRACE_MINUTES = 30
# Automated adoption review seat (#3012): route to Neon on AGY account b instead of Sol (codex:b).
ADOPTION_REVIEW_AGENT = "agy"
ADOPTION_REVIEW_AGY_ACCOUNT = "b"
# Runtime-affecting paths for scheduled release-window gating (#3012).
_NON_WHEEL_MACHINERY_PATHS = frozenset({
    "lu_machinery/ci/history-tests.txt",
    "lu_machinery/ci/large_files_allowlist.txt",
    "lu_machinery/ci/pr-affected-guards.txt",
    "lu_machinery/ci/pytest-file-durations.json",
    "lu_machinery/config/package_boundary.yaml",
    "lu_machinery/lint/boundary_baseline.json",
    "lu_machinery/lint/mypy_baseline.json",
    "lu_machinery/lint/ruff_baseline.json",
    "lu_machinery/lint/test_dates_baseline.json",
    "lu_machinery/lint/test_waits_baseline.json",
})
_RUNTIME_EXACT_PATHS = frozenset({
    "pyproject.toml",
    "uv.lock",
    "MANIFEST.in",
    "package.json",
    "package-lock.json",
    ".nvmrc",
    ".python-version",
    ".github/workflows/pins.txt",
})
_RUNTIME_PATH_PREFIXES = (
    "lu_machinery/",
    "agents_extensions/shared/",
    "packaging/",
)
# Node lazy require sites that docs/release.md names; each must resolve inside the prefix.
_LAZY_CJS = (
    "require('debug')('release-cut')('lazy colours');"
    "for (const name of ['@modelcontextprotocol/sdk/validation/cfworker', 'b4a', 'bare-events',"
    " 'bare-stream', 'express']) require(name);"
)
_LAZY_ESM = "await import('@modelcontextprotocol/sdk/validation/cfworker');"
# Python snippets run inside the candidate environments.
_SHOW_LU = ("import importlib.metadata as m, lu_machinery; "
            "print(m.version('lu-machinery')); print(lu_machinery.__file__)")
_ACPX = "from lu_machinery.agent_runtime.adapters.acpx import "
_NODE_INFO = (f"import json; {_ACPX}validate_node_dependencies as v, node_toolchain as t; p = v(); n, m = t(); "
              "print(json.dumps({'prefix': str(p), 'node': str(n), 'npm': str(m)}))")
_RELEASE_INVENTORY = ("from importlib.resources import files; "
                      "print(files('lu_machinery').joinpath('agent_deploy/release.v1.json').read_text())")
_NODE_SEAL = f"from pathlib import Path; import sys; {_ACPX}seal_node_dependencies as s; print(s(cache=Path(sys.argv[1])))"
_SITE_PATHS = "import sysconfig; print(sysconfig.get_path('purelib')); print(sysconfig.get_path('platlib'))"
_ADOPTION_MODULE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", re.ASCII)
_ADOPTION_PART = re.compile(r"[A-Za-z0-9_.-]+")


def _is_valid_adoption_output(value: object) -> bool:
    """Linear-time check for a relative .json adoption snapshot path (avoids nested-quantifier regex)."""
    if not isinstance(value, str) or not value.endswith(".json"):
        return False
    parts = value.split("/")
    return bool(parts) and all(
        _ADOPTION_PART.fullmatch(part) is not None and part not in {".", "..", ".git"}
        for part in parts
    ) and len(parts[-1]) > len(".json")
_RUN_ADOPTION_SNAPSHOT = textwrap.dedent("""\
    import importlib.util
    import os
    import runpy
    import sys

    import lu_machinery

    sys.path.insert(0, os.getcwd())
    name = sys.argv[1]
    path = os.path.join(os.getcwd(), *name.split(".")) + ".py"
    spec = importlib.util.find_spec(name)
    if spec is None or spec.origin != path:
        raise SystemExit("ADOPTION_SNAPSHOT_MODULE: expected a module from the product checkout")
    runpy.run_module(name, run_name="__main__", alter_sys=True)
    """)
# Runs outside bubblewrap AFTER test_slots acquires slots, reporting start/timeout over an anonymous
# pipe FD closed in the sandbox child (close_fds=True) so queue wait never consumes execution timeout
# and sandboxed product tests cannot observe or forge the supervisor status channel.
_RUN_TIMED_COMMAND = textwrap.dedent("""\
    import os
    import signal
    import subprocess
    import sys

    timeout_s = float(sys.argv[1])
    status_fd = int(sys.argv[2])
    command = sys.argv[3:]
    os.write(status_fd, b"S\\n")
    proc = subprocess.Popen(command, close_fds=True)
    try:
        code = proc.wait(timeout=timeout_s)
        os.close(status_fd)
        raise SystemExit(code)
    except subprocess.TimeoutExpired:
        os.write(status_fd, b"T\\n")
        os.close(status_fd)
        print(f"release-cut: command execution timed out after {timeout_s:g}s", file=sys.stderr, flush=True)
        proc.kill()
        if os.environ.get("_LU_RELEASE_CUT_KILL_PGRP") == "1":
            os.killpg(0, signal.SIGKILL)
        proc.wait()
        raise SystemExit(124)
    """)


class CutError(Exception):
    """A refused precondition or a failed step; the message names the cause."""


@dataclass(frozen=True)
class SlotHolderInfo:
    """One active host test-slot holder observed from ``test_slots.status``."""

    task_id: str
    kind: str
    slots: int | None
    held_s: float | None
    pid: int | None = None

    def format_brief(self) -> str:
        parts = [self.kind]
        if self.slots is not None:
            parts.append(f"{self.slots} slot(s)")
        if self.held_s is not None:
            parts.append(f"held {self.held_s:.1f}s")
        if self.pid is not None:
            parts.append(f"pid {self.pid}")
        return f"{self.task_id} ({', '.join(parts)})"


@dataclass(frozen=True)
class SlotDeferredResult:
    """Typed deferred outcome when host test slots cannot be acquired within the bounded wait budget."""

    outcome: Literal["deferred"] = "deferred"
    reason: str = "wait_timeout"
    step: str = ""
    attempts: int = 0
    slot_wait_timeout_s: float = 0.0
    total_waited_s: float = 0.0
    holders: tuple[SlotHolderInfo, ...] = ()
    queue_depth: int = 0
    slots_in_use: int = 0
    slots_draining: int = 0
    pool_size: int | None = None
    queue_output: str = ""
    status_error: str | None = None

    def holder_summary(self) -> str:
        if self.holders:
            return "; ".join(holder.format_brief() for holder in self.holders)
        if self.slots_draining > 0:
            return f"{self.slots_draining} draining slot(s) with no active holder record"
        if self.status_error:
            return f"slot status unavailable ({self.status_error})"
        return "no active holder observed at snapshot time"

    def to_dict(self) -> dict[str, object]:
        return {
            "outcome": self.outcome,
            "reason": self.reason,
            "step": self.step,
            "attempts": self.attempts,
            "slot_wait_timeout_s": self.slot_wait_timeout_s,
            "total_waited_s": self.total_waited_s,
            "holders": [asdict(holder) for holder in self.holders],
            "queue_depth": self.queue_depth,
            "slots_in_use": self.slots_in_use,
            "slots_draining": self.slots_draining,
            "pool_size": self.pool_size,
            "queue_output": self.queue_output,
            "status_error": self.status_error,
        }


class ReviewDeferredError(CutError):
    """The dispatcher's admission deferred a review before any task started: the same command may work later."""


class CutDeferredError(CutError):
    """A pre-tag step deferred because host test slots could not be acquired in time (EX_TEMPFAIL)."""

    def __init__(self, message: str, *, deferred: SlotDeferredResult) -> None:
        super().__init__(message)
        self.deferred = deferred


class CutNotAdmittedError(CutError):
    """Preflight refused for a reason that passes by itself: nothing was built and the same cut may work later."""


# The exit code of a CutNotAdmittedError. Not 75: that cut waited for test slots after its build.
EXIT_NOT_ADMITTED = 4
# dispatch-review started no task because CI is not green yet.
EXIT_WAITING_CI = 3
# The dispatch_admission.LimitFailure limits that pass by themselves. Any other refusal, or none named, needs a person.
_PASSING_LIMITS = frozenset({"load", "memory_pressure", "worker_memory_pool", "release_hold"})


def _decode_output(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def _parse_slot_refusal(stderr: str) -> str | None:
    """Extract the structured refusal reason printed by ``test_slots._refuse``, if present."""
    for line in reversed(stderr.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{") or not stripped.endswith("}"):
            continue
        try:
            payload = json_depth.loads(stripped, max_depth=8)
        except ValueError:
            continue
        if isinstance(payload, dict):
            nested = payload.get("test_slots")
            if isinstance(nested, dict) and nested.get("outcome") == "refused":
                reason = nested.get("reason")
                if isinstance(reason, str) and reason.strip():
                    return reason.strip()
    return None


def _launcher_confirmed_slot_wait(stderr: str) -> bool:
    """Whether ``test_slots`` stderr independently confirms the process was waiting for slots."""
    return _parse_slot_refusal(stderr) == "wait_timeout" or "TEST SLOTS: waiting for " in stderr


def _slot_backoff_delay(attempt: int, *, base_s: float, cap_s: float) -> float:
    """Bounded exponential backoff between slot-wait attempts (1-indexed attempt)."""
    if base_s <= 0 or cap_s <= 0:
        return 0.0
    return float(min(cap_s, base_s * (2 ** max(0, attempt - 1))))


def _read_supervisor_pipe(read_fd: int) -> dict[str, bool] | None:
    """Drain and parse the bounded anonymous status pipe written by ``_RUN_TIMED_COMMAND``."""
    os.set_blocking(read_fd, False)
    chunks: list[bytes] = []
    total = 0
    while total < _SUPERVISOR_PIPE_MAX_BYTES:
        try:
            chunk = os.read(read_fd, _SUPERVISOR_PIPE_MAX_BYTES - total)
        except BlockingIOError:
            break
        except OSError:
            return None
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    tokens = b"".join(chunks).splitlines()
    if tokens == [b"S"]:
        return {"started": True, "timed_out": False}
    if tokens == [b"S", b"T"]:
        return {"started": True, "timed_out": True}
    return None


def _resolve_slot_wait_timeout(
    env: Mapping[str, str],
    *,
    explicit: float | None,
    cut_override: float | None,
    host_env: Mapping[str, str] | None = None,
) -> float:
    """Resolve per-attempt slot-wait budget: explicit arg > Cut override > env > host env > default."""
    for candidate in (explicit, cut_override):
        if candidate is not None:
            wait_s = float(candidate)
            if not math.isfinite(wait_s) or wait_s < 0:
                raise CutError(f"{test_slots.WAIT_ENV} must be a non-negative number of seconds")
            return wait_s
    ambient = os.environ if host_env is None else host_env
    for source in (env, ambient):
        if test_slots.WAIT_ENV in source and source[test_slots.WAIT_ENV].strip():
            try:
                return test_slots.wait_timeout(source)
            except test_slots.SlotError as exc:
                raise CutError(f"{test_slots.WAIT_ENV} invalid: {exc.detail}") from None
    return SLOT_WAIT_ATTEMPT_TIMEOUT_S


def _build_slot_deferred_result(
    *,
    step: str,
    reason: str,
    attempts: int,
    slot_wait_timeout_s: float,
    total_waited_s: float,
    status: Mapping[str, object],
    queue_output: str,
) -> SlotDeferredResult:
    holders: list[SlotHolderInfo] = []
    raw_holders = status.get("holders")
    if isinstance(raw_holders, list):
        for entry in raw_holders:
            if not isinstance(entry, Mapping):
                continue
            task_id = entry.get("task_id")
            kind = entry.get("kind")
            raw_slots = entry.get("slots")
            raw_held = entry.get("held_s")
            raw_pid = entry.get("pid")
            holders.append(SlotHolderInfo(
                task_id=str(task_id) if isinstance(task_id, str) and task_id else "unknown",
                kind=str(kind) if isinstance(kind, str) and kind else "unknown",
                slots=raw_slots if type(raw_slots) is int else None,
                held_s=float(raw_held) if isinstance(raw_held, (int, float)) and type(raw_held) is not bool else None,
                pid=raw_pid if type(raw_pid) is int else None,
            ))
    raw_error = status.get("error")
    status_error: str | None = None
    if isinstance(raw_error, Mapping):
        err_reason = raw_error.get("reason")
        err_detail = raw_error.get("detail")
        status_error = f"{err_reason}: {err_detail}" if err_reason and err_detail else str(err_reason or err_detail)
    raw_queue_depth = status.get("queue_depth")
    raw_in_use = status.get("slots_in_use")
    raw_draining = status.get("slots_draining")
    raw_pool_size = status.get("pool_size")
    return SlotDeferredResult(
        reason=reason,
        step=step,
        attempts=attempts,
        slot_wait_timeout_s=slot_wait_timeout_s,
        total_waited_s=total_waited_s,
        holders=tuple(holders),
        queue_depth=raw_queue_depth if type(raw_queue_depth) is int else 0,
        slots_in_use=raw_in_use if type(raw_in_use) is int else 0,
        slots_draining=raw_draining if type(raw_draining) is int else 0,
        pool_size=raw_pool_size if type(raw_pool_size) is int else None,
        queue_output=queue_output,
        status_error=status_error,
    )


DEFAULT_REVIEW_DECISION_OWNER = ALERT_RECIPIENT
RELEASE_PR_KINDS = ("adopt", "post-release", "rehearsal-pin")
_RELEASE_REVIEW_PROFILES = ("infra", "code")
_RISK_ORDER: Mapping[str, int] = {"low": 0, "medium": 1, "high": 2, "critical": 3}
_DISPATCH_ACCOUNT_FLAGS = frozenset({"--codex-account", "--claude-account", "--agy-account"})
_DISPATCH_REVIEWER_FLAGS = _DISPATCH_ACCOUNT_FLAGS | {
    "--agent", "--model", "--effort", "--provider", "--contributor-mode",
}
_DISPATCH_FORBIDDEN_FLAGS = frozenset({
    "--force-admission", "--admin", "--auto", "--delete-branch", "--expect-queue",
})
_SHA40 = re.compile(r"[0-9a-f]{40}\Z")


@dataclass(frozen=True)
class ReleasePrReviewOutcome:
    """Structured receipt for owner custody and automatic review dispatch of one release PR."""

    repository: str
    fleet_repo: str
    pr: int
    kind: str
    branch: str
    head: str
    base: str
    tier: str
    risk: str | None
    review_profile: str
    decision_owner: str
    custody_status: str
    review_status: str
    task_id: str | None = None
    run_nonce: str | None = None
    reviewer_agent: str | None = None
    reviewer_model: str | None = None
    reviewer_family: str | None = None
    verdict: str | None = None


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _default_release_pr_kind(fleet_repo: str) -> str:
    """Infer the release PR kind from its fleet repository key; refuse unknown keys."""
    mapping = {
        "public": "adopt",
        "machinery": "post-release",
        "infra-private": "rehearsal-pin",
    }
    if fleet_repo not in mapping:
        raise CutError(
            f"RELEASE_REVIEW_KIND_REFUSED: cannot infer release PR kind for fleet repo {fleet_repo!r}; pass --kind"
        )
    return mapping[fleet_repo]


def _resolve_release_review_repo(repo_spec: str) -> tuple[str, str, Path]:
    """Resolve a fleet repository key or GitHub slug to ``(fleet_key, active_slug, checkout_root)``."""
    from lu_machinery.dispatcher.git import resolve_repo
    from lu_machinery.orchestration.fleet_repos import (
        FleetRepoError,
        load_fleet_repos,
        resolve_active_fleet_repo,
        resolve_fleet_repo_by_slug,
    )

    spec = repo_spec.strip()
    if not spec:
        raise CutError("RELEASE_REVIEW_REPO_REFUSED: repository must be a fleet key or owner/name")
    try:
        repos = load_fleet_repos()
        row = resolve_fleet_repo_by_slug(spec, repos=repos)
        active = resolve_active_fleet_repo(row.key, repos=repos)
        repo_root, _ = resolve_repo(active.repo.key)
    except (FleetRepoError, KeyError, OSError, RuntimeError, ValueError) as exc:
        raise CutError(f"RELEASE_REVIEW_REPO_REFUSED: cannot resolve repository {repo_spec!r}: {exc}") from None
    return active.repo.key, active.active_github, repo_root


def _parse_reviewer_invocation(invocation: str) -> list[str]:
    """Extract and allowlist reviewer flags from ``resolve_reviewer``'s invocation string."""
    # The check-changelog command runs without the review runtime dependencies.
    from lu_machinery.agent_runtime.agy_accounts import AGY_ACCOUNT_LABELS

    if not isinstance(invocation, str) or not invocation.strip():
        raise CutError("RELEASE_REVIEW_INVOCATION_REFUSED: resolver returned an empty invocation")
    try:
        tokens = shlex.split(invocation)
    except ValueError as exc:
        raise CutError(f"RELEASE_REVIEW_INVOCATION_REFUSED: malformed invocation ({exc})") from None
    dispatch_index: int | None = None
    for index, token in enumerate(tokens):
        if token != "dispatch" or index == 0:
            continue
        prev = tokens[index - 1]
        if prev == "lu_machinery.dispatch" or prev == "dispatch.py" or prev.endswith("/dispatch.py"):
            dispatch_index = index
            break
    if dispatch_index is None:
        raise CutError(f"RELEASE_REVIEW_INVOCATION_REFUSED: unexpected invocation prefix {invocation!r}")
    rest = tokens[dispatch_index + 1:]
    if not rest or len(rest) % 2 != 0:
        raise CutError(f"RELEASE_REVIEW_INVOCATION_REFUSED: expected flag/value pairs in {invocation!r}")
    seen: set[str] = set()
    flags: list[str] = []
    for index in range(0, len(rest), 2):
        flag, value = rest[index], rest[index + 1]
        if flag in _DISPATCH_FORBIDDEN_FLAGS:
            raise CutError(f"RELEASE_REVIEW_INVOCATION_REFUSED: forbidden flag {flag!r} in resolver invocation")
        if flag not in _DISPATCH_REVIEWER_FLAGS:
            raise CutError(f"RELEASE_REVIEW_INVOCATION_REFUSED: unsupported flag {flag!r} in resolver invocation")
        if flag in seen:
            raise CutError(f"RELEASE_REVIEW_INVOCATION_REFUSED: duplicate flag {flag!r} in resolver invocation")
        if not value or value.startswith("-") or (flag == "--agy-account" and value not in AGY_ACCOUNT_LABELS):
            raise CutError(f"RELEASE_REVIEW_INVOCATION_REFUSED: invalid value for {flag!r}")
        seen.add(flag)
        flags.extend((flag, value))
    if "--agent" not in seen or "--model" not in seen:
        raise CutError("RELEASE_REVIEW_INVOCATION_REFUSED: resolver invocation must supply --agent and --model")
    return flags


def _release_review_task_id(fleet_repo: str, pr_number: int, head: str, *, attempt: int = 1) -> str:
    """Build a deterministic canonical review task id bound to repository, PR, exact head and attempt."""
    if type(pr_number) is not int or pr_number <= 0:
        raise CutError(f"RELEASE_REVIEW_TASK_ID_REFUSED: invalid PR number {pr_number!r}")
    head_norm = head.lower()
    if not _SHA40.fullmatch(head_norm):
        raise CutError(f"RELEASE_REVIEW_TASK_ID_REFUSED: invalid head SHA {head!r}")
    if type(attempt) is not int or attempt < 1:
        raise CutError(f"RELEASE_REVIEW_TASK_ID_REFUSED: invalid attempt {attempt!r}")
    slug = re.sub(r"[^a-z0-9]+", "-", fleet_repo.casefold()).strip("-") or "repo"
    suffix = f"-r{attempt}" if attempt > 1 else ""
    return f"relrev-{slug}-pr{pr_number}-{head_norm[:8]}{suffix}"


def _higher_risk(base_risk: str, candidate_risk: str | None) -> str:
    """Return the stricter of two catalog risk tiers, failing safe to ``base_risk`` on unknown input."""
    if candidate_risk is not None and candidate_risk in _RISK_ORDER and _RISK_ORDER[candidate_risk] > _RISK_ORDER[base_risk]:
        return candidate_risk
    return base_risk


def _validate_recordable_reviewer_seat(
    *,
    agent: str,
    model: str,
    concrete_model: str | None = None,
    declared_family: str | None = None,
    review_profile: str,
    risk: str,
    author_model: str | None = None,
    changed_paths: Sequence[str] = (),
    repository: str | None = None,
    claude_account: str | None = None,
    agy_account: object = None,
    provider: object = None,
    review_mode: str = "cross_family",
    low_tier: bool = False,
    published: bool = False,
) -> tuple[str, str]:
    """Fail closed unless ``record_cf_verdict`` accepts this reviewer seat on its harness.

    Uses only the existing recorder formal-reviewer check and resolver candidate
    qualification rules; introduces no second selection rule. Returns
    ``(canonical_model, family)``.
    """
    from lu_machinery.agent_runtime.attempt_boundary import AGY_ACCOUNT_KEY, CLAUDE_ACCOUNT_KEY
    from lu_machinery.fleet.claude_account_lane import account_from_record
    from lu_machinery.review.model_catalog import resolve_catalog_model_id
    from lu_machinery.review.record_cf_verdict import (
        RecordError,
        _critical_review_seat,
        _require_formal_reviewer,
        _review_candidates,
    )
    from lu_machinery.review.reviewer_resolver import (
        UNRESOLVED_AUTHOR_FAMILIES,
        ResolverInputs,
        evaluate_candidate,
        resolve_family,
    )
    from lu_machinery.review.security_paths import is_security_sensitive_change
    from lu_machinery.review.subject_seat import normalize_seat

    agent_norm = agent.strip()
    model_norm = model.strip()
    seat = normalize_seat(agent_norm) or ""
    if not agent_norm or not seat or not model_norm:
        raise CutError(f"RELEASE_REVIEW_SEAT_UNRECORDABLE: invalid reviewer seat {agent!r}/{model!r}")
    if risk not in _RISK_ORDER:
        raise CutError(f"RELEASE_REVIEW_SEAT_UNRECORDABLE: unsupported risk tier {risk!r}")
    dispatch_canonical = resolve_catalog_model_id(model_norm)
    if dispatch_canonical is None:
        raise CutError(
            f"RELEASE_REVIEW_SEAT_UNRECORDABLE: invocation --model {model_norm!r} is not a known catalog model"
        )
    if concrete_model is not None:
        concrete_canonical = resolve_catalog_model_id(concrete_model)
        if concrete_canonical is None:
            raise CutError(
                f"RELEASE_REVIEW_SEAT_UNRECORDABLE: resolver concrete_model {concrete_model!r} is not a known catalog model"
            )
        if concrete_canonical != dispatch_canonical:
            raise CutError(
                f"RELEASE_REVIEW_SEAT_UNRECORDABLE: resolver concrete_model {concrete_model!r} "
                f"conflicts with invocation --model {model_norm!r}"
            )
    canonical_model = dispatch_canonical
    family = resolve_family(canonical_model)
    if family in UNRESOLVED_AUTHOR_FAMILIES or family == "unknown":
        raise CutError(f"RELEASE_REVIEW_SEAT_UNRECORDABLE: unresolved reviewer family for {canonical_model!r}")
    if declared_family and declared_family != family:
        raise CutError(
            f"RELEASE_REVIEW_SEAT_UNRECORDABLE: declared family {declared_family!r} "
            f"conflicts with model family {family!r} for {canonical_model!r}"
        )
    cursor = agent_norm == "cursor"
    native_grok = agent_norm in {"grok", "grok-build"}
    review_context = {
        "review_mode": review_mode,
        "review_profile": review_profile,
        "author_model": author_model,
        "transport": "native_codex" if agent_norm == "codex" else agent_norm,
    }
    try:
        _require_formal_reviewer(
            cursor=cursor,
            reported="" if cursor else model_norm,
            model=canonical_model,
            family=family,
            native_grok=native_grok,
            review_context=review_context,
        )
    except RecordError as exc:
        raise CutError(f"RELEASE_REVIEW_SEAT_UNRECORDABLE: {exc}") from None

    task_stub: dict[str, object] = {
        "agent": agent_norm,
        "model": model_norm,
        "review_profile": review_profile,
        "review_risk": risk,
        "review_mode": review_mode,
    }
    if claude_account:
        task_stub[CLAUDE_ACCOUNT_KEY] = claude_account
    if agy_account is not None:
        task_stub[AGY_ACCOUNT_KEY] = agy_account
    if provider is not None:
        task_stub["provider"] = provider  # the account of a Gemini API seat (#3162)
    try:
        candidates = _review_candidates(task_stub, canonical_model, published=published)
    except RecordError as exc:
        raise CutError(f"RELEASE_REVIEW_SEAT_UNRECORDABLE: {exc}") from None
    if not candidates:
        raise CutError(
            f"RELEASE_REVIEW_SEAT_UNRECORDABLE: {agent_norm}/{canonical_model} is not a catalog review candidate"
        )
    inputs = ResolverInputs(
        author_model="" if (low_tier or not author_model) else author_model,
        review_profile=review_profile,
        domain=review_profile,
        risk=risk,
        changed_paths=tuple(changed_paths),
        repository=repository,
        claude_account=account_from_record(task_stub, agent=seat),
        structural=True,
    )
    results = [evaluate_candidate(candidate, inputs, review_mode=review_mode) for candidate in candidates]
    if not any(result.status == "eligible" for result in results):
        reasons = "; ".join(sorted({str(result.reason) for result in results}))
        raise CutError(f"RELEASE_REVIEW_SEAT_UNRECORDABLE: {agent_norm}/{canonical_model}: {reasons}")
    if (
        risk == "critical" or is_security_sensitive_change(changed_paths)
    ) and not _critical_review_seat(task_stub, canonical_model, published=published):
        raise CutError(
            f"RELEASE_REVIEW_SEAT_UNRECORDABLE: {agent_norm}/{canonical_model} lacks the catalog critical_review role"
        )
    return canonical_model, family


_RELEASE_REVIEW_REPLY_CONTRACT_SECTION = "\n## Reply Contract\n\n"
_RELEASE_REVIEW_REPLY_CONTRACT_BASE = (
    "- Output format: one JSON object matching `code-review-findings.v1.schema.json`.\n"
    "- Approval requires `overall.correctness: \"correct\"` and `overall.review_complete: true`.\n"
    "- Blocking findings use `overall.correctness: \"incorrect\"` with `origin` and `trigger` per policy §3.\n"
    "- Missing required evidence uses `overall.correctness: \"uncertain\"` with an empty findings list."
)
_RELEASE_REVIEW_SIGNOFF_SUFFIX = (
    ": `overall.explanation` opens with `SECURITY_VERDICT: PASS` "
    "on its own line when approved, and carries no other `SECURITY_VERDICT` declaration."
)
_RELEASE_REVIEW_CRITICAL_SIGNOFF_LINE = f"- Critical risk sign-off{_RELEASE_REVIEW_SIGNOFF_SUFFIX}"
_RELEASE_REVIEW_LEGACY_CRITICAL_SIGNOFF_LINE = (
    "- Critical risk sign-off: `overall.explanation` opens with `SECURITY_VERDICT: PASS` "
    "on its own line when approved."
)
_RELEASE_REVIEW_INHERITED_SIGNOFF_PREFIX = "- Security sign-off required (inherited from prior review: "
_RELEASE_REVIEW_INHERITED_SIGNOFF_SUFFIX = f"){_RELEASE_REVIEW_SIGNOFF_SUFFIX}"


def _brief_requires_security_signoff(prompt_text: str) -> bool:
    """True only when the renderer's own final Reply Contract section carries a security sign-off directive.

    PR-controlled fields (title, branch, changed paths) precede the final ``## Reply Contract``
    section and cannot satisfy this check.
    """
    _, sep, contract = prompt_text.rpartition(_RELEASE_REVIEW_REPLY_CONTRACT_SECTION)
    if not sep:
        return False
    prefix = f"{_RELEASE_REVIEW_REPLY_CONTRACT_BASE}\n"
    if not contract.startswith(prefix):
        return False
    tail = contract[len(prefix):]
    if not tail.endswith("\n"):
        return False
    line = tail[:-1]
    if "\n" in line or "\r" in line:
        return False
    if line in {_RELEASE_REVIEW_CRITICAL_SIGNOFF_LINE, _RELEASE_REVIEW_LEGACY_CRITICAL_SIGNOFF_LINE}:
        return True
    if not (
        line.startswith(_RELEASE_REVIEW_INHERITED_SIGNOFF_PREFIX)
        and line.endswith(_RELEASE_REVIEW_INHERITED_SIGNOFF_SUFFIX)
    ):
        return False
    label = line[len(_RELEASE_REVIEW_INHERITED_SIGNOFF_PREFIX):-len(_RELEASE_REVIEW_INHERITED_SIGNOFF_SUFFIX)]
    return bool(label.strip())


def _in_flight_requires_security_signoff(task_root: Path, task_id: str, record: Mapping[str, object]) -> bool:
    """True when an active review run's dispatch evidence establishes its brief requires ``SECURITY_VERDICT: PASS``."""
    prompt_path = task_root / f"{task_id}.prompt"
    recorded_sha = _opt_str(record.get("prompt_sha256"))
    recorded_file = _opt_str(record.get("prompt_file"))
    try:
        fd = os.open(prompt_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if recorded_file is not None or recorded_sha is not None:
            return False
        run_risk = (_opt_str(record.get("review_risk")) or "").casefold()
        run_profile = (_opt_str(record.get("review_profile")) or "").casefold()
        return run_risk == "critical" or run_profile == "security"
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return False
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            raw = handle.read()
    except OSError:
        return False
    finally:
        if fd >= 0:
            os.close(fd)
    if recorded_sha is not None and hashlib.sha256(raw).hexdigest() != recorded_sha.lower():
        return False
    try:
        prompt_text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return _brief_requires_security_signoff(prompt_text)


def _existing_head_review(
    task_root: Path,
    *,
    repository: str,
    pr_number: int,
    branch: str,
    head: str,
    review_profile: str = "infra",
    risk: str = "high",
    tier: str = "high",
    author_model: str | None = None,
    comments: Sequence[Mapping[str, object]] = (),
    login: str | None = None,
) -> tuple[tuple[str, str, str | None, str | None, str | None, str | None] | None, int]:
    """Return ``(existing_recordable_active_or_done_run, prior_attempts_at_head)`` for one immutable PR head.

    Never reports ``already_completed`` (or ``already_in_flight``) for a review task whose seat or
    verdict ``record_cf_verdict`` refuses to record.
    """
    from lu_machinery.agent_runtime.attempt_boundary import AGY_ACCOUNT_KEY, CLAUDE_ACCOUNT_KEY
    from lu_machinery.orchestration.task_record_store import task_archive_lock
    from lu_machinery.review import capability_failure
    from lu_machinery.review.language_lane import is_ukrainian_review
    from lu_machinery.review.record_cf_verdict import (
        RecordError,
        _carry_p2_profile,
        _completion_refusal,
        _critical_review_seat,
        _inherited_security_reviews,
        _normalized_started,
        _repair_receipts,
        _require_security_approval,
        _task_verdict,
        _verdict_already_posted,
        require_no_same_head_rejection,
    )
    from lu_machinery.review.repair_round import receipt_at, require_repair_verified
    from lu_machinery.review.review_lineage import LineageRefused, lineage_runs, review_records

    head_norm = head.lower()
    if not _SHA40.fullmatch(head_norm):
        raise CutError(f"RELEASE_REVIEW_HEAD_UNREADABLE: invalid head SHA {head!r}")
    if not task_root.is_dir():
        return None, 0
    try:
        with task_archive_lock(task_root):
            records = review_records(task_root, repository=repository)
            runs = lineage_runs(task_root, repository=repository, number=pr_number, branch=branch, records=records)
    except (LineageRefused, RecordError, OSError, RuntimeError, ValueError) as exc:
        raise CutError(f"RELEASE_REVIEW_LINEAGE_REFUSED: {exc}") from None
    matching = [
        run for run in runs
        if str(run.record.get("pinned_head") or "").lower() == head_norm
        or (run.record.get("pinned_head") is None and str(run.record.get("worktree_base_sha") or "").lower() == head_norm)
    ]
    low_tier = tier == "low"
    for run in matching:
        if run.record.get("mode") == "workspace-write":
            continue
        run_mode = str(run.record.get("review_mode") or "cross_family")
        if run_mode not in {"cross_family", "red_team"}:
            continue
        # A Ukrainian-language review (profile, lane or task family) is never the release's code or infra review,
        # although a missing review_profile would otherwise default to the requested one (#2404).
        if is_ukrainian_review(run.record):
            continue
        if run.record.get("status") in {"spawning", "running"}:
            agent = _opt_str(run.record.get("agent"))
            model = _opt_str(run.record.get("model"))
            if not agent or not model:
                continue
            run_branch = _opt_str(run.record.get("review_branch")) or (
                _opt_str(run.record.get("worktree_branch")) if run.record.get("schema_version") != 2 else None
            )
            if run_branch != branch:
                continue
            run_profile = (_opt_str(run.record.get("review_profile")) or review_profile).casefold()
            effective_risk = _higher_risk(risk, _opt_str(run.record.get("review_risk")))
            seat_profile, seat_risk = ("infra", "critical") if run_profile == "security" else (run_profile, effective_risk)
            if seat_profile not in _RELEASE_REVIEW_PROFILES:
                continue
            try:
                in_flight_inherited = _inherited_security_reviews(
                    comments if login is not None else (),
                    login or "",
                    task_root=task_root,
                    task_id=run.task_id,
                    started=_normalized_started(run.record) or "",
                    repository=repository,
                    number=pr_number,
                    branch=branch,
                )
            except LineageRefused as exc:
                raise CutError(f"RELEASE_REVIEW_LINEAGE_REFUSED: {exc}") from None
            except RecordError:
                continue
            if in_flight_inherited:
                seat_risk = _higher_risk(seat_risk, "critical")
            if (
                seat_risk == "critical" or run_profile == "security" or bool(in_flight_inherited)
            ) and not _in_flight_requires_security_signoff(task_root, run.task_id, run.record):
                continue
            run_author = author_model or _opt_str(run.record.get("review_author_model"))
            try:
                _canonical_model, family = _validate_recordable_reviewer_seat(
                    agent=agent,
                    model=model,
                    review_profile=seat_profile,
                    risk=seat_risk,
                    author_model=run_author,
                    repository=repository,
                    claude_account=_opt_str(run.record.get(CLAUDE_ACCOUNT_KEY)),
                    agy_account=run.record.get(AGY_ACCOUNT_KEY),
                    provider=run.record.get("provider"),
                    review_mode=run_mode,
                    low_tier=low_tier,
                )
            except CutError:
                continue
            return (
                "already_in_flight",
                run.task_id,
                _opt_str(run.record.get("run_nonce")),
                agent,
                model,
                family,
            ), len(matching)
    for run in matching:
        if run.record.get("mode") == "workspace-write":
            continue
        run_mode = str(run.record.get("review_mode") or "cross_family")
        if run_mode not in {"cross_family", "red_team"}:
            continue
        # A Ukrainian-language review (profile, lane or task family) is never the release's code or infra review,
        # although a missing review_profile would otherwise default to the requested one (#2404).
        if is_ukrainian_review(run.record):
            continue
        if run.record.get("status") != "done" or not (run.reply and run.reply.strip()):
            continue
        agent = _opt_str(run.record.get("agent"))
        if not agent:
            continue
        try:
            verdict = _task_verdict(dict(run.record), run.reply)
        except (RecordError, ValueError, TypeError):
            continue
        if verdict.sha.lower() != head_norm or verdict.branch != branch:
            continue
        run_profile = (_opt_str(run.record.get("review_profile")) or review_profile).casefold()
        effective_risk = _higher_risk(risk, _opt_str(run.record.get("review_risk")))
        seat_profile, seat_risk = ("infra", "critical") if run_profile == "security" else (run_profile, effective_risk)
        if seat_profile not in _RELEASE_REVIEW_PROFILES:
            continue
        if login is not None:
            try:
                capability_failure.require_unclassified(
                    comments, login, task=run.task_id, started=verdict.started,
                )
            except LineageRefused as exc:
                raise CutError(f"RELEASE_REVIEW_LINEAGE_REFUSED: {exc}") from None
            except RecordError:
                continue
        published = login is not None and _verdict_already_posted(
            comments, login, sha=verdict.sha, task_id=run.task_id, started=verdict.started, model=verdict.model,
        )
        inherited: tuple[str, ...] = ()
        if verdict.verdict == "APPROVED":
            if (
                not verdict.ukrainian
                and _completion_refusal(
                    run.reply,
                    allow_p3_only=True,
                    carry_p2=_carry_p2_profile({**run.record, "review_profile": run_profile}),
                )
                is not None
            ):
                continue
            try:
                if login is not None:
                    require_no_same_head_rejection(comments, head_norm, login, "APPROVED")
                inherited = _inherited_security_reviews(
                    comments if login is not None else (),
                    login or "",
                    task_root=task_root,
                    task_id=run.task_id,
                    started=verdict.started,
                    repository=repository,
                    number=pr_number,
                    branch=branch,
                )
                _require_security_approval(
                    run.reply,
                    critical=(seat_risk == "critical" or run_profile == "security"),
                    critical_seat=_critical_review_seat(run.record, verdict.model, published=published),
                    inherited=inherited,
                )
                repaired = receipt_at(
                    _repair_receipts(task_root),
                    repository=repository,
                    number=pr_number,
                    branch=branch,
                    head=head_norm,
                )
                if repaired is not None:
                    require_repair_verified(run.reply, repaired)
            except LineageRefused as exc:
                raise CutError(f"RELEASE_REVIEW_LINEAGE_REFUSED: {exc}") from None
            except RecordError:
                continue
            if inherited:
                seat_risk = _higher_risk(seat_risk, "critical")
        run_author = author_model or _opt_str(run.record.get("review_author_model"))
        try:
            _validate_recordable_reviewer_seat(
                agent=agent,
                model=verdict.model,
                declared_family=verdict.family,
                review_profile=seat_profile,
                risk=seat_risk,
                author_model=run_author,
                repository=repository,
                claude_account=_opt_str(run.record.get(CLAUDE_ACCOUNT_KEY)),
                agy_account=run.record.get(AGY_ACCOUNT_KEY),
                provider=run.record.get("provider"),
                review_mode=run_mode,
                low_tier=low_tier,
                published=published,
            )
        except CutError:
            continue
        return (
            "already_completed",
            run.task_id,
            _opt_str(run.record.get("run_nonce")),
            agent,
            verdict.model,
            verdict.family,
        ), len(matching)
    return None, len(matching)


def _render_release_review_brief(
    *,
    kind: str,
    repository: str,
    pr_number: int,
    title: str,
    branch: str,
    base_branch: str,
    base_sha: str,
    head_sha: str,
    tier: str,
    risk: str,
    review_profile: str,
    author_model: str,
    changed_paths: Sequence[str],
    round_number: int,
    budget: int,
    final_round: bool,
    release_evidence: str = "",
    ci_run: str = "",
    ci_pending: bool = True,
    security_signoff_required: bool = False,
    inherited_security_reviews: Sequence[str] = (),
) -> str:
    """Build a read-only-admitted round-1 formal review brief for a release-tool PR."""
    criteria_by_kind = {
        "adopt": (
            "AC-01: `pyproject.toml` pins only the target `lu-machinery` wheel URL and version with the cooldown exemption intact.",
            "AC-02: `uv.lock` pins the exact published `lu-machinery` wheel URL and SHA-256 with no unrelated package edits.",
            "AC-03: Any updated adoption snapshot matches the candidate wheel output, and the diff stays confined to adoption files.",
        ),
        "post-release": (
            "AC-01: `CHANGELOG.md` records the released version section with anchor and compare links while leaving `Unreleased` empty.",
            "AC-02: `pyproject.toml`, `package.json`, `package-lock.json` and `uv.lock` advance consistently to the next patch version.",
            "AC-03: Any `.github/product-consumer.pin` update advances the commit pin and refreshes its `# Pinned` provenance comment to the verified merged adoption commit while preserving the consumer test list.",
        ),
        "rehearsal-pin": (
            "AC-01: Rehearsal inventory pins match the published release wheel, requirements and manifest SHA-256 values.",
            "AC-02: Scope stays confined to the release rehearsal pin update with no unauthorized host, workflow or policy changes.",
            "AC-03: No host apply, root acceptance or certification trigger is implied by merging the pin PR.",
        ),
    }
    criteria = criteria_by_kind.get(kind, criteria_by_kind["rehearsal-pin"])
    safe_title = re.sub(r"[\r\n]+", " ", title).strip() or f"PR #{pr_number}"
    safe_paths = [re.sub(r"[\r\n]+", " ", path) for path in changed_paths]
    paths_block = "\n".join(f"- `{path}`" for path in safe_paths) if safe_paths else "- (none listed)"
    cleaned_inherited = [
        cleaned for item in inherited_security_reviews if (cleaned := re.sub(r"[\r\n]+", " ", item).strip())
    ]
    security_required = (
        security_signoff_required
        or risk == "critical"
        or review_profile == "security"
        or bool(cleaned_inherited)
    )
    if security_required:
        if cleaned_inherited:
            inherited_label = ", ".join(cleaned_inherited)
            security_line = (
                f"\n{_RELEASE_REVIEW_INHERITED_SIGNOFF_PREFIX}"
                f"{inherited_label}"
                f"{_RELEASE_REVIEW_INHERITED_SIGNOFF_SUFFIX}"
            )
        else:
            security_line = f"\n{_RELEASE_REVIEW_CRITICAL_SIGNOFF_LINE}"
    else:
        security_line = ""
    ci_evidence = (
        f"- CI Gate: pending or incomplete at `{head_sha}`. Review and CI run in parallel. "
        "Withhold approval if a material check is still needed. If pending CI is the only evidence gap, "
        'return `overall.correctness: "uncertain"`, `overall.review_complete: false` (JSON false) and '
        "`findings: []`. Enqueue requires green CI.\n"
        if ci_pending else
        f"- CI Gate: SUCCESS at `{head_sha}`. {ci_run}No CI checks failed or remain pending.\n"
    )
    return (
        f"# Formal Review of Record — Release PR ({kind})\n\n"
        f"- Repository: `{repository}`\n"
        f"- PR: `#{pr_number}` — {safe_title}\n"
        f"- Branch: `{branch}` -> `{base_branch}`\n"
        f"- Merge-base SHA: `{base_sha}`\n"
        f"- Exact head SHA: `{head_sha}`\n"
        f"- Review profile: `{review_profile}`\n"
        f"- Landing tier: `{tier}`\n"
        f"- Catalog risk: `{risk}`\n"
        f"- Branch author model: `{author_model}`\n"
        f"- Round: `{round_number}` of `{budget}` (`final_round={str(final_round).lower()}`)\n\n"
        "## Scope and Changed Paths\n\n"
        "This automated review covers the release-tool pull request opened at the exact head above. "
        "Automated review dispatch grants no landing authority; merging remains gated by recorded exact-head "
        "approval and green required CI.\n\n"
        f"{paths_block}\n\n"
        "## Acceptance Criteria\n\n"
        + "\n".join(f"- {item}" for item in criteria)
        + "\n\n## Non-Goals\n\n"
        "- No review tier waivers, landing-gate changes, host applies or production cutovers are in scope.\n\n"
        "## Input Contract and Inspection\n\n"
        "- Inputs: the committed diff `git diff "
        f"{base_sha}..{head_sha}` and the repository's judge policy "
        f"`git show {base_sha}:agents_extensions/shared/skills/review-loop/references/policy.md` "
        "(falling back to the installed release when absent from this repository).\n"
        f"{ci_evidence}"
        f"{release_evidence}"
        "- Inspect the local diff against this evidence. No GitHub API calls, job logs or wheel download "
        "are needed to repeat these checks. Report any material evidence gap.\n"
        f"{_RELEASE_REVIEW_REPLY_CONTRACT_SECTION}"
        f"{_RELEASE_REVIEW_REPLY_CONTRACT_BASE}"
        f"{security_line}\n"
    )


def _is_adoption_neon_b(entry: Mapping[str, object], catalog: dict[str, Any]) -> bool:
    """Match the AGY review seat's wire ID or its canonical model with the seat effort on account b."""
    from lu_machinery.review.model_catalog import resolve_catalog_model_id

    invocation = entry.get("invocation")
    if not isinstance(invocation, str) or not invocation.strip():
        return False
    try:
        flags = _parse_reviewer_invocation(invocation)
    except CutError:
        return False
    options = dict(zip(flags[::2], flags[1::2], strict=True))
    if options.get("--agent") != ADOPTION_REVIEW_AGENT:
        return False
    if options.get("--agy-account") != ADOPTION_REVIEW_AGY_ACCOUNT:
        return False
    seat = catalog["seats"]["google_bounded"]
    model = resolve_catalog_model_id(options.get("--model", ""), catalog)
    if model is None or model != seat["model_id"]:
        return False
    wire: str = catalog["models"][model]["routing_wire_ids"]["agy"]
    effort: str = seat["routes"]["native_b"]["effort"]
    return options.get("--effort") == effort or options.get("--model") == wire


def _select_release_reviewer(
    resolved: Mapping[str, object], *, kind: str,
) -> tuple[Mapping[str, object], str | None]:
    """Choose the reviewer candidate from a resolver payload; adoption PRs prefer Neon on AGY account ``b`` (#3012).

    Preserves all resolver hard filters (cross-family independence, risk floor, subject seats,
    account usability, and health) by selecting Neon on AGY ``b`` only when the resolver itself
    marked that candidate ``eligible`` in its trace; otherwise falls back to ``resolved['selected']``.
    """
    selected = resolved["selected"]
    assert isinstance(selected, Mapping)
    if kind != "adopt":
        return selected, None
    from lu_machinery.review.model_catalog import load_model_catalog

    catalog = load_model_catalog()
    seat = catalog["seats"]["google_bounded"]
    wire = catalog["models"][seat["model_id"]]["routing_wire_ids"]["agy"]
    if _is_adoption_neon_b(selected, catalog):
        return selected, None
    trace = resolved.get("trace")
    if not isinstance(trace, list):
        return selected, None
    eligible_named: Mapping[str, object] | None = None
    eligible_any: Mapping[str, object] | None = None
    ineligible_reason: str | None = None
    for entry in trace:
        if not isinstance(entry, Mapping) or not _is_adoption_neon_b(entry, catalog):
            continue
        if entry.get("status") == "eligible":
            if entry.get("name") == seat["routes"]["native_b"]["legacy_name"]:
                eligible_named = entry
                break
            if eligible_any is None:
                eligible_any = entry
        elif ineligible_reason is None:
            ineligible_reason = _opt_str(entry.get("reason")) or str(entry.get("status") or "ineligible")
    preferred = eligible_named or eligible_any
    if preferred is not None:
        return (
            preferred,
            f"adoption review routed to {wire} "
            f"({ADOPTION_REVIEW_AGENT}:{ADOPTION_REVIEW_AGY_ACCOUNT})",
        )
    if ineligible_reason is not None:
        return (
            selected,
            f"preferred adoption reviewer {wire} "
            f"({ADOPTION_REVIEW_AGENT}:{ADOPTION_REVIEW_AGY_ACCOUNT}) ineligible "
            f"({ineligible_reason}); using resolver fallback",
        )
    return selected, None


def _parse_dispatch_output(stdout: str) -> tuple[str, str]:
    """Parse ``lu_machinery.dispatch dispatch`` stdout (two lines: task_id and run_nonce)."""
    lines = [line.strip() for line in stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        raise CutError(f"RELEASE_REVIEW_DISPATCH_REFUSED: unexpected dispatch output: {stdout.strip()[:200]!r}")
    return lines[0], lines[1]


def _build_release_review_dispatch_argv(
    *,
    runtime_python: Path,
    reviewer_flags: Sequence[str],
    fleet_repo: str,
    task_id: str,
    brief_path: Path,
    branch: str,
    head_sha: str,
    pr_number: int,
    review_profile: str,
    author_model: str,
    resolved_risk: str,
    requires_silence_timeout: bool,
) -> list[str | Path]:
    """Assemble the read-only formal review dispatch command; never bypass admission or landing gates."""
    from lu_machinery.dispatcher.watchdog import DEFAULT_SILENCE_TIMEOUT_S

    argv: list[str | Path] = [
        runtime_python.absolute(), "-I", "-m", "lu_machinery.dispatch", "dispatch",
        *reviewer_flags,
        "--mode", "read-only",
        "--worktree",
        "--repo", fleet_repo,
        "--task-id", task_id,
        "--prompt-file", brief_path,
        "--branch", branch,
        "--pinned-head", head_sha,
        "--pr", str(pr_number),
        "--review-profile", review_profile,
        "--review-author-model", author_model,
        "--risk", resolved_risk,
        "--review-mode", "cross_family",
        "--require-review-verdict",
        "--no-queue",  # advance retries a deferred start itself; a queued one has no task record it could find
    ]
    if _DISPATCH_ACCOUNT_FLAGS.intersection(reviewer_flags[::2]):
        argv.extend(["--account-reason", "Release review resolver selected this account for the eligible reviewer seat"])
    if requires_silence_timeout:
        argv.extend(["--silence-timeout", str(DEFAULT_SILENCE_TIMEOUT_S)])
    forbidden = _DISPATCH_FORBIDDEN_FLAGS.intersection(str(part) for part in argv)
    if forbidden:
        raise CutError(f"RELEASE_REVIEW_DISPATCH_REFUSED: forbidden flags in dispatch command: {sorted(forbidden)}")
    return argv


def _resolve_pr_author_model(
    *,
    x_agent: str | None,
    repository: str,
    repo_root: Path,
    base_branch: str,
    base_sha: str,
    head_sha: str,
    task_root: Path,
) -> str:
    """Resolve and verify the branch author model from committed branch facts and optional ``--x-agent``."""
    from lu_machinery.review.model_catalog import resolve_catalog_model_id
    from lu_machinery.review.record_cf_verdict import (
        BranchFactsError,
        RecordError,
        _attribute_trailer,
        authorship_exclude_sha,
        collect_branch_review_facts,
        require_resolved_branch_authors,
    )
    from lu_machinery.review.reviewer_resolver import UNRESOLVED_AUTHOR_FAMILIES

    try:
        exclude = authorship_exclude_sha(repo_root, base_branch=base_branch)
        facts = collect_branch_review_facts(
            repository=repository,
            repo_root=repo_root,
            base_tip_sha=base_sha,
            head_sha=head_sha,
            task_root=task_root,
            authorship_exclude_sha=exclude,
        )
        require_resolved_branch_authors(facts)
    except (BranchFactsError, RecordError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise CutError(f"RELEASE_REVIEW_AUTHOR_REFUSED: {exc}") from None
    models = [model for commit in facts.commits for model in commit.author_models if model]
    if not models:
        raise CutError("RELEASE_REVIEW_AUTHOR_REFUSED: PR commits declare no resolvable author model")
    if x_agent:
        try:
            attribution = _attribute_trailer(None, x_agent, repository=repository, task_root=task_root)
        except RecordError as exc:
            raise CutError(f"RELEASE_REVIEW_AUTHOR_REFUSED: {exc}") from None
        if attribution.family in UNRESOLVED_AUTHOR_FAMILIES or not attribution.author_models:
            raise CutError(f"RELEASE_REVIEW_AUTHOR_REFUSED: unresolved author model for {x_agent!r}")
        x_model = attribution.author_models[-1]
        committed_families = {commit.family for commit in facts.commits if commit.family}
        committed_canonical = {resolve_catalog_model_id(model) or model for model in models}
        x_canonical = resolve_catalog_model_id(x_model) or x_model
        if attribution.family not in committed_families or x_canonical not in committed_canonical:
            committed_list = ", ".join(dict.fromkeys(models))
            raise CutError(
                f"RELEASE_REVIEW_AUTHOR_REFUSED: --x-agent {x_agent!r} ({x_model}) conflicts with "
                f"committed PR author(s) {committed_list}"
            )
        return x_model
    return models[-1]


def _resolve_x_agent_model(x_agent: str, *, repository: str, task_root: Path) -> str:
    """Resolve ``--x-agent`` to its concrete catalog author model in ``repository``, failing closed."""
    from lu_machinery.review.record_cf_verdict import RecordError, _attribute_trailer
    from lu_machinery.review.reviewer_resolver import UNRESOLVED_AUTHOR_FAMILIES

    try:
        attribution = _attribute_trailer(None, x_agent, repository=repository, task_root=task_root)
    except RecordError as exc:
        raise CutError(f"RELEASE_REVIEW_AUTHOR_REFUSED: {exc}") from None
    if attribution.family in UNRESOLVED_AUTHOR_FAMILIES or not attribution.author_models:
        raise CutError(f"RELEASE_REVIEW_AUTHOR_REFUSED: unresolved author model for {x_agent!r}")
    return attribution.author_models[-1]


def _local_merge_base(repo_root: Path, base_sha: str, head_sha: str) -> str | None:
    """Return local ``git merge-base`` when both commits are present in ``repo_root``, else ``None``."""
    if not (_SHA40.fullmatch(base_sha) and _SHA40.fullmatch(head_sha)):
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "-c", "core.hooksPath=/dev/null", "merge-base", base_sha, head_sha],
            capture_output=True, text=True, check=False, timeout=30, env=sanitized_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sha = proc.stdout.strip().lower()
    return sha if proc.returncode == 0 and _SHA40.fullmatch(sha) else None


def record_release_pr_custody(
    repository: str,
    pr_number: int,
    *,
    pr: Mapping[str, object],
    reason: str,
    decision_owner: str = DEFAULT_REVIEW_DECISION_OWNER,
    ownership_path: Path | None = None,
    task_records: list[dict[str, object]] | None = None,
    repos: Mapping[str, object] | None = None,
) -> str:
    """Record coordinator decision custody for a release PR via ``pr_ownership``.

    Idempotent when custody is already recorded for the exact head and decision owner, and
    preserves any existing live task or keeper custody. Never alters review, CI or merge gates.
    """
    from lu_machinery.dispatcher import store
    from lu_machinery.orchestration import pr_ownership
    from lu_machinery.orchestration.fleet_repos import load_fleet_repos

    if pr.get("state") != "OPEN":
        raise CutError(f"RELEASE_CUSTODY_REFUSED: PR {repository}#{pr_number} is {pr.get('state')!r}, not OPEN")
    if not decision_owner.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in decision_owner):
        raise CutError(f"RELEASE_CUSTODY_REFUSED: invalid decision_owner {decision_owner!r}")
    if not reason.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in reason):
        raise CutError(f"RELEASE_CUSTODY_REFUSED: invalid reason {reason!r}")
    head = pr.get("headRefOid")
    if not isinstance(head, str) or not _SHA40.fullmatch(head.lower()):
        raise CutError(f"RELEASE_CUSTODY_REFUSED: PR {repository}#{pr_number} head SHA is unreadable")
    try:
        path = ownership_path or pr_ownership.state_path()
        loaded_repos = repos if repos is not None else load_fleet_repos()
        records = task_records if task_records is not None else store.list_tasks(strict=True)
        with pr_ownership.locked(path) as data:
            key = pr_ownership.pr_key(repository, pr_number)
            existing = data["handoffs"].get(key)
            if (
                pr_ownership.decision_custody(existing)
                and isinstance(existing, dict)
                and str(existing.get("head") or "").lower() == head.lower()
                and existing.get("decision_owner") == decision_owner
            ):
                return "already_recorded"
            if pr_ownership.keeper_custody(existing):
                return "live_owner_present"
            try:
                pr_ownership.record_decision_custody(
                    data,
                    repo=repository,
                    number=pr_number,
                    pr=pr,
                    reason=reason,
                    decision_owner=decision_owner,
                    records=records,
                    now=dt.datetime.now(dt.UTC),
                    rerun="unspent",
                    repos=loaded_repos,
                )
            except pr_ownership.OwnershipError as exc:
                if str(exc) == "a live owner already has this PR":
                    return "live_owner_present"
                raise CutError(f"RELEASE_CUSTODY_REFUSED: {exc}") from None
    except (pr_ownership.OwnershipError, OSError, RuntimeError, ValueError) as exc:
        raise CutError(f"RELEASE_CUSTODY_REFUSED: {exc}") from None
    return "recorded"


_RELEASE_ISSUE_RE = re.compile(r"(?:(?P<slug>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#(?P<num>[1-9][0-9]*)", re.ASCII)


def _validate_release_milestone(value: object, *, repo_label: str) -> str:
    """Validate one configured release milestone string, failing closed with a typed reason."""
    from lu_machinery.publish.github import valid_milestone_text

    if not isinstance(value, str) or not valid_milestone_text(value):
        raise CutError(
            f"MILESTONE_REFUSED: {repo_label} release_milestone must be a non-blank single-line string, got {value!r}"
        )
    return value


def configured_release_milestone(repo_config: Mapping[str, object], *, repo_label: str) -> str | None:
    """Read optional ``release_milestone`` from one fleet_repos row; omit means None, invalid refuses."""
    if "release_milestone" not in repo_config:
        return None
    return _validate_release_milestone(repo_config["release_milestone"], repo_label=repo_label)


def _validate_release_issue(value: object, *, repo_label: str) -> str:
    """Validate one configured release tracking issue ('#N' or 'owner/repo#N'), failing closed."""
    if not isinstance(value, str) or not value.isascii():
        raise CutError(f"ISSUE_REFUSED: {repo_label} release_issue must be '#N' or 'owner/repo#N', got {value!r}")
    match = _RELEASE_ISSUE_RE.fullmatch(value)
    slug = match.group("slug") if match is not None else None
    if match is None or (slug is not None and any(part in {"", ".", ".."} for part in slug.split("/"))):
        raise CutError(f"ISSUE_REFUSED: {repo_label} release_issue must be '#N' or 'owner/repo#N', got {value!r}")
    return value


def configured_release_issue(repo_config: Mapping[str, object], *, repo_label: str) -> str | None:
    """Read optional ``release_issue`` from one fleet_repos row; omit means None, invalid refuses."""
    if "release_issue" not in repo_config:
        return None
    return _validate_release_issue(repo_config["release_issue"], repo_label=repo_label)


class UvPreflightError(CutError):
    """A release runner or repository could not satisfy the uv precondition."""

    def __init__(self, side: Literal["machinery", "product", "runner"], message: str) -> None:
        self.side = side
        super().__init__(f"uv preflight ({side}): {message}")


@dataclass(frozen=True)
class Decision:
    """What the preflight allows: ``skip`` (unchanged), ``refuse`` or ``cut``."""

    action: str
    reason: str
    version: str


def _x_agent_example() -> str:
    from lu_machinery.review.model_catalog import routing_model

    return "claude/" + routing_model("formal_cf_defaults", "claude")


def x_agent_value(value: str, *, command: str) -> str:
    """Require an X-Agent trailer the review recorder can attribute on each destination PR."""
    if not _X_AGENT.fullmatch(value):
        raise argparse.ArgumentTypeError(f"{value!r} must be <agent>/<task-or-seat>, for example {_x_agent_example()}")

    from lu_machinery.common.repo_root import (
        MachineryConfigError,
        StateRootError,
        configured_github_slug,
    )
    from lu_machinery.common.task_store_paths import tasks_dir
    from lu_machinery.orchestration.fleet_repos import (
        FleetRepoError,
        default_repo_key,
        load_fleet_repos,
    )
    from lu_machinery.review.record_cf_verdict import RecordError, _attribute_trailer
    from lu_machinery.review.reviewer_resolver import UNRESOLVED_AUTHOR_FAMILIES

    error = f"{value!r} must resolve to an author family for review. Use a value such as {_x_agent_example()}."
    try:
        try:
            task_root = tasks_dir()
        except StateRootError:
            # Without a state anchor, the recorder can only use the trailer itself.
            task_root = Path(os.devnull)

        repos = load_fleet_repos()
        destinations = [repos["machinery"].github]
        if command == "cut":
            destinations.append(configured_github_slug() or repos[default_repo_key(repos)].github)
        for repository in destinations:
            attribution = _attribute_trailer(None, value, repository=repository, task_root=task_root)
            if attribution.family in UNRESOLVED_AUTHOR_FAMILIES or not attribution.author_models:
                raise argparse.ArgumentTypeError(f"{error} Unresolved in {repository}.")
    except (FleetRepoError, MachineryConfigError, OSError, RecordError) as exc:
        raise argparse.ArgumentTypeError(f"{error} {exc}") from exc
    return value


# --- Pure decisions -------------------------------------------------------------------------


def next_version(version: str) -> str:
    """The next patch version: ``0.1.21`` becomes ``0.1.22``."""
    match = _VERSION.fullmatch(version)
    if match is None:
        raise CutError(f"not a release version: {version!r}")
    major, minor, patch = (int(part) for part in match.groups())
    return f"{major}.{minor}.{patch + 1}"


def is_bump_title(title: str) -> bool:
    """True for the post-release PR's squash title, with or without its PR number."""
    return _BUMP.fullmatch(title) is not None


def parse_utc_window_spec(value: str) -> tuple[int, int]:
    """Parse one strict ``HH:MM`` 24-hour UTC window start specification."""
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError(f"UTC window must match HH:MM (00:00..23:59), got {value!r}")
    hour_s, minute_s = value.split(":", 1)
    return int(hour_s), int(minute_s)


def format_utc_windows(windows: Sequence[tuple[int, int]] = SCHEDULED_RELEASE_WINDOWS_UTC) -> str:
    """Format scheduled UTC window starts as ``04:00 UTC, 17:00 UTC``."""
    return ", ".join(f"{hour:02d}:{minute:02d} UTC" for hour, minute in windows)


def active_release_window(
    now: dt.datetime,
    *,
    windows: Sequence[tuple[int, int]] = SCHEDULED_RELEASE_WINDOWS_UTC,
    grace_minutes: int = SCHEDULED_WINDOW_GRACE_MINUTES,
) -> str | None:
    """Return the active UTC window slot (``YYYY-MM-DDTHH:MMZ``) if ``now`` is in a window, else ``None``.

    Fails closed on naive timestamps or invalid window definitions.
    """
    if not isinstance(now, dt.datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be a timezone-aware datetime")
    if type(grace_minutes) is not int or grace_minutes < 1 or grace_minutes > 720:
        raise ValueError(f"grace_minutes must be an integer between 1 and 720, got {grace_minutes!r}")
    if not windows:
        raise ValueError("windows must contain at least one UTC window")
    utc_now = now.astimezone(dt.UTC)
    grace = dt.timedelta(minutes=grace_minutes)
    today = utc_now.date()
    for hour, minute in windows:
        if type(hour) is not int or type(minute) is not int or not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError(f"invalid UTC window ({hour!r}, {minute!r})")
        for day in (today, today - dt.timedelta(days=1)):
            start = dt.datetime(day.year, day.month, day.day, hour, minute, tzinfo=dt.UTC)
            if start <= utc_now < start + grace:
                return start.strftime("%Y-%m-%dT%H:%MZ")
    return None


def is_runtime_affecting_path(path: str) -> bool:
    """Whether a repository-relative path ships in the wheel or affects host/consumer runtime."""
    normalized = path.strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if not normalized:
        return False
    if normalized in _NON_WHEEL_MACHINERY_PATHS:
        return False
    if normalized in _RUNTIME_EXACT_PATHS:
        return True
    return normalized.startswith(_RUNTIME_PATH_PREFIXES)


def runtime_affecting_paths(paths: Iterable[str]) -> tuple[str, ...]:
    """Return sorted unique paths from ``paths`` that affect runtime or wheel contents."""
    return tuple(sorted({p for p in paths if is_runtime_affecting_path(p)}))


def ci_gate_status(
    runs: Iterable[Mapping[str, object]], sha: str
) -> tuple[Literal["green", "pending", "failed"], str]:
    """Classify the newest CI Gate push run on ``sha`` as ``green``, ``pending`` or ``failed``."""
    pushes = [run for run in runs if run.get("headSha") == sha and run.get("event") == "push"]
    if not pushes:
        return "pending", f"no {CI_WORKFLOW} push run on {sha}"
    newest = max(pushes, key=lambda run: int(str(run.get("databaseId", 0))))
    run_id = newest.get("databaseId")
    if newest.get("status") != "completed":
        return "pending", f"{CI_WORKFLOW} run {run_id} on {sha} is {newest.get('status')}"
    if newest.get("conclusion") != "success":
        return "failed", f"{CI_WORKFLOW} run {run_id} on {sha} concluded {newest.get('conclusion')}"
    return "green", f"{CI_WORKFLOW} run {run_id} on {sha} succeeded"


def ci_gate_state(runs: Iterable[Mapping[str, object]], sha: str) -> tuple[bool, str]:
    """Whether the newest CI Gate push run on ``sha`` finished successfully."""
    status, detail = ci_gate_status(runs, sha)
    return status == "green", detail


def validate_ci_receipt(
    receipt: object, *, repository: str, target: Mapping[str, object], commit: str, tree: str,
    source: Mapping[str, object] | None = None, source_jobs: Sequence[Mapping[str, object]] = (),
) -> None:
    """Bind main's full/reused CI proof to live run attempts and the release tree."""
    workflow = ".github/workflows/ci-gate.yml"
    if not isinstance(receipt, dict) or set(receipt) != {"schema", "repository", "workflow", "mode", "target", "source"}:
        raise CutError("CI evidence receipt is missing or malformed")
    from lu_machinery.orchestration.fleet_repos import same_repository

    # The receipt names the repository as it was called when CI ran: either baked slug of the row. Live run
    # payloads below are read now, so they must name the active slug itself.
    if (receipt["schema"], receipt["workflow"]) != ("ci-gate-evidence.v1", workflow) or not same_repository(
        receipt["repository"], repository
    ):
        raise CutError("CI evidence receipt schema, repository or workflow mismatch")
    subjects = [(receipt["target"], target, "push")]
    if receipt["mode"] == "reuse":
        if source is None:
            raise CutError("CI evidence receipt has no live merge-group source")
        subjects.append((receipt["source"], source, "merge_group"))
        if not any(job.get("name") == "CI Gate" and job.get("status") == "completed"
                   and job.get("conclusion") == "success" for job in source_jobs):
            raise CutError("CI evidence source attempt has no successful CI Gate job")
    elif receipt["mode"] != "full" or receipt["source"] is not None:
        raise CutError("CI evidence receipt mode or source is invalid")
    for binding, run, event in subjects:
        expected = {"run_id": run.get("id"), "run_attempt": run.get("run_attempt"),
                    "commit": commit, "tree": tree}
        if (not isinstance(binding, dict) or binding != expected
                or any(type(binding.get(key)) is not int or binding[key] < 1 for key in ("run_id", "run_attempt"))):
            raise CutError(f"CI evidence {event} run, attempt, commit or tree mismatch")
        origin, head_origin, head_commit = run.get("repository"), run.get("head_repository"), run.get("head_commit")
        branch = run.get("head_branch")
        if (run.get("path") != workflow or run.get("event") != event
                or run.get("status") != "completed" or run.get("conclusion") != "success"
                or run.get("head_sha") != commit
                or not isinstance(origin, dict) or origin.get("full_name") != repository
                or not isinstance(head_origin, dict) or head_origin.get("full_name") != repository
                or not isinstance(head_commit, dict) or head_commit.get("tree_id") != tree
                or not isinstance(branch, str)
                or (branch != "main" if event == "push" else not branch.startswith("gh-readonly-queue/main/"))):
            raise CutError(f"CI evidence {event} live run does not prove this repository, workflow and tree")


def preflight(
    *,
    head: str,
    last_tag: str,
    last_tag_commit: str,
    baseline: str,
    titles: Sequence[str],
    versions: Mapping[str, str],
    tags: Iterable[str],
    runs: Iterable[Mapping[str, object]],
    changelog: str,
    changed_paths: Sequence[str] | None = None,
    require_runtime_changes: bool = False,
) -> Decision:
    """Decide whether main's HEAD may be tagged as the next version.

    ``baseline`` is the last full release and ``titles`` are the merges since it:
    a withdrawn pre-release shipped nothing, so its changes are still unreleased.
    Unchanged (HEAD is the last tag, only post-release PRs merged since the
    baseline, or—when ``require_runtime_changes`` is set—no runtime-affecting
    paths changed in non-bump commits) skips. Otherwise every version file must
    hold the version after the last tag, that version's tag must be absent,
    ``changelog`` (CHANGELOG.md at HEAD) must have one Unreleased heading (any
    stray Unreleased lines are folded into the release notes instead of refusing)
    and the CI Gate on HEAD must have succeeded.
    """
    expected = next_version(last_tag.removeprefix("v"))
    if head == last_tag_commit:
        return Decision("skip", f"unchanged: HEAD is {last_tag}", expected)
    if all(is_bump_title(title) for title in titles):
        return Decision("skip", f"unchanged: nothing but the version bump merged since {baseline}", expected)
    runtime_paths: tuple[str, ...] = ()
    if require_runtime_changes:
        if changed_paths is None:
            return Decision("refuse", "changed paths unavailable to verify runtime-affecting changes", expected)
        runtime_paths = runtime_affecting_paths(changed_paths)
        if not runtime_paths:
            return Decision(
                "skip",
                f"unchanged: no runtime-affecting changes since {baseline} ({len(changed_paths)} non-runtime path(s))",
                expected,
            )
    wrong = {name: value for name, value in sorted(versions.items()) if value != expected}
    if wrong:
        found = ", ".join(f"{name} {value}" for name, value in wrong.items())
        return Decision("refuse", f"version files must hold {expected}; found {found}", expected)
    if f"v{expected}" in set(tags):
        return Decision("refuse", f"tag v{expected} already exists", expected)
    try:
        _, unreleased, tail = _split_unreleased(changelog)
    except CutError as exc:
        return Decision("refuse", str(exc), expected)
    green, detail = ci_gate_state(runs, head)
    if not green:
        return Decision("refuse", detail, expected)
    reason = f"{detail}; {len(titles)} commit(s) since {baseline}"
    if require_runtime_changes:
        reason += f"; {len(runtime_paths)} runtime path(s)"
    carried = _yanked_changelog_entries(tail, baseline)
    if unreleased or carried:
        _, fold = fold_unreleased_notes(release_notes(titles, "owner/repo"), unreleased, carried=carried)
        if fold.changed:
            reason += f"; {_format_unreleased_fold(fold)}"
    return Decision("cut", reason, expected)


def evaluate_scheduled_window_cut(
    *,
    now: dt.datetime,
    head: str,
    last_tag: str,
    last_tag_commit: str,
    baseline: str,
    titles: Sequence[str],
    changed_paths: Sequence[str] | None,
    versions: Mapping[str, str],
    tags: Iterable[str],
    runs: Iterable[Mapping[str, object]],
    changelog: str,
    windows: Sequence[tuple[int, int]] = SCHEDULED_RELEASE_WINDOWS_UTC,
    grace_minutes: int = SCHEDULED_WINDOW_GRACE_MINUTES,
) -> Decision:
    """Gate a scheduled UTC release window (04:00 / 17:00 UTC) on runtime changes and green main CI."""
    expected = next_version(last_tag.removeprefix("v"))
    window = active_release_window(now, windows=windows, grace_minutes=grace_minutes)
    if window is None:
        return Decision("skip", f"outside scheduled release window ({format_utc_windows(windows)})", expected)
    return preflight(
        head=head,
        last_tag=last_tag,
        last_tag_commit=last_tag_commit,
        baseline=baseline,
        titles=titles,
        versions=versions,
        tags=tags,
        runs=runs,
        changelog=changelog,
        changed_paths=changed_paths,
        require_runtime_changes=True,
    )


def non_bump_changed_paths(repo: Path, baseline: str, head: str) -> tuple[str, ...]:
    """Return unique paths touched by non-bump first-parent commits in ``baseline..head``.

    Post-release bump commits modify ``pyproject.toml``, ``package.json``,
    ``package-lock.json``, and ``uv.lock``; excluding bump commits ensures a
    doc-only change merged after a version bump never masquerades as a runtime
    change.
    """
    log_raw = _selection_git(repo, "log", "--first-parent", "--format=%H%x1f%s", "-z", f"{baseline}..{head}")
    changed: set[str] = set()
    for entry in os.fsdecode(log_raw).split("\0"):
        if not entry:
            continue
        sha, sep, subject = entry.partition("\x1f")
        if not sep or not sha or is_bump_title(subject):
            continue
        diff_raw = _selection_git(
            repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-m", "--first-parent", "-z", sha,
        )
        for path in os.fsdecode(diff_raw).split("\0"):
            if path:
                changed.add(path)
    return tuple(sorted(changed))


def release_notes(titles: Sequence[str], repo: str) -> str:
    """Keep a Changelog sections built from merged PR squash titles, oldest first.

    ``feat`` is Added, ``fix`` is Fixed, any other change whose description starts
    with remove/retire/delete/drop is Removed, and the rest is Changed. The
    post-release PR is left out.
    """
    entries: dict[str, list[str]] = {section: [] for section in SECTIONS}
    for title in reversed(titles):
        if is_bump_title(title):
            continue
        text, number = title, None
        suffix = _PR_SUFFIX.match(title)
        if suffix:
            text, number = suffix.group("text"), suffix.group("pr")
        kind = ""
        conventional = _CONVENTIONAL.match(text)
        if conventional:
            kind, text = conventional.group("type"), conventional.group("desc")
        words = text.split(maxsplit=1)
        if kind == "feat":
            section = "Added"
        elif kind == "fix":
            section = "Fixed"
        elif words and words[0].lower() in _REMOVAL_WORDS:
            section = "Removed"
        else:
            section = "Changed"
        line = f"- {text[:1].upper()}{text[1:]}"
        if number:
            line += f" ([#{number}](https://github.com/{repo}/pull/{number}))"
        entries[section].append(line)
    blocks = [f"### {section}\n\n" + "\n".join(lines) for section, lines in entries.items() if lines]
    return "\n\n".join(blocks) + "\n"


@dataclass(frozen=True)
class UnreleasedFold:
    """What folding stray ``CHANGELOG.md`` Unreleased lines into release notes did."""

    kept: tuple[str, ...] = ()
    dropped: tuple[str, ...] = ()

    @property
    def changed(self) -> bool:
        return bool(self.kept or self.dropped)


def _split_trailing_link_definitions(text: str) -> tuple[str, str]:
    """Split trailing blank lines and reference link definitions off a changelog chunk."""
    lines = text.splitlines(keepends=True)
    split_at = len(lines)
    while split_at > 0:
        candidate = lines[split_at - 1].strip()
        if not candidate or _LINK_DEFINITION.fullmatch(candidate):
            split_at -= 1
        else:
            break
    return "".join(lines[:split_at]).strip(), "".join(lines[split_at:]).lstrip("\n")


def _split_unreleased(text: str) -> tuple[str, str, str]:
    """Split ``CHANGELOG.md`` into ``(prefix_with_heading, unreleased_body, tail)``."""
    if text.count(_UNRELEASED) != 1:
        raise CutError("CHANGELOG.md lacks one Unreleased heading")
    before, after = text.split(_UNRELEASED, 1)
    prefix = before + _UNRELEASED
    match = _RELEASE_START_LINE.search(after)
    if match is not None:
        return prefix, after[:match.start()].strip(), after[match.start():]
    unreleased_body, tail = _split_trailing_link_definitions(after)
    return prefix, unreleased_body, tail


def _yanked_changelog_entries(tail: str, baseline: str) -> list[tuple[str, str]]:
    """Extract subsection entries from contiguous ``[YANKED]`` sections above ``baseline``, oldest first.

    A withdrawn pre-release clears ``Unreleased`` into its ``[YANKED]`` section so the post-release PR
    passes ``check-changelog``. The next cut starts from ``baseline`` (the last full release), so any
    non-generated stray entries folded into those withdrawn sections must be carried forward until a
    full release ships them. Preamble text (such as ``Withdrawn: ...``) is excluded.
    """
    baseline_version = baseline.removeprefix("v")
    matches = list(_RELEASE_START_LINE.finditer(tail))
    per_release: list[list[tuple[str, str]]] = []
    for index, match in enumerate(matches):
        if match.group(1) == baseline_version:
            break
        heading_end = tail.find("\n", match.end())
        heading_rest = tail[match.end():len(tail) if heading_end == -1 else heading_end]
        if not heading_rest.rstrip().endswith("[YANKED]"):
            break
        body_start = len(tail) if heading_end == -1 else heading_end + 1
        body_end = matches[index + 1].start() if index + 1 < len(matches) else len(tail)
        body, _ = _split_trailing_link_definitions(tail[body_start:body_end])
        _, sections = _parse_notes_sections(body)
        per_release.append([(section, entry) for section, lines in sections.items() for entry in lines])
    return [item for group in reversed(per_release) for item in group]


def _note_dedupe_key(line: str) -> str:
    """Canonical key for comparing a changelog entry against generated release-note lines."""
    text = _BULLET_PREFIX.sub("", line.strip())
    while True:
        updated = _PR_LINK_SUFFIX.sub("", text)
        if updated == text:
            updated = _PR_NUM_SUFFIX.sub("", text)
        if updated == text or not updated.strip():
            break
        text = updated.strip()
    conventional = _CONVENTIONAL.match(text)
    if conventional:
        text = conventional.group("desc")
    return " ".join(text.split()).casefold()


def _parse_notes_sections(notes: str) -> tuple[list[str], dict[str, list[str]]]:
    """Split Keep a Changelog notes into any leading preamble lines and ``{section: [entries]}``."""
    preamble: list[str] = []
    sections: dict[str, list[str]] = {name: [] for name in SECTIONS}
    current_section: str | None = None
    for raw_line in notes.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            if current_section is None and preamble and preamble[-1] != "":
                preamble.append("")
            continue
        heading = _SUBSECTION_HEADING.match(stripped)
        if heading:
            name = heading.group(1)
            current_section = _CANONICAL_SECTIONS.get(name.casefold(), name)
            sections.setdefault(current_section, [])
            continue
        if current_section is None:
            preamble.append(raw_line.rstrip())
            continue
        if _BULLET_PREFIX.match(stripped):
            sections[current_section].append(stripped)
        elif raw_line[:1].isspace() and sections[current_section]:
            sections[current_section][-1] += "\n" + raw_line.rstrip()
        else:
            sections[current_section].append(stripped)
    while preamble and preamble[-1] == "":
        preamble.pop()
    return preamble, sections


def _parse_unreleased_entries(unreleased: str) -> tuple[list[tuple[str, str]], list[str]]:
    """Extract ``[(section, bullet_entry)]`` and cleared structural lines from stray Unreleased text."""
    entries: list[tuple[str, str]] = []
    dropped_structural: list[str] = []
    current_section = "Changed"
    allow_continuation = False
    for raw_line in unreleased.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            allow_continuation = False
            continue
        heading = _SUBSECTION_HEADING.match(stripped)
        if heading:
            name = heading.group(1)
            current_section = _CANONICAL_SECTIONS.get(name.casefold(), name)
            allow_continuation = False
            continue
        if (
            stripped in {"-", "*"}
            or _NON_SUBSECTION_HEADING.match(stripped)
            or _HTML_ANCHOR.fullmatch(stripped)
            or _LINK_DEFINITION.fullmatch(stripped)
        ):
            dropped_structural.append(stripped)
            allow_continuation = False
            continue
        if _BULLET_PREFIX.match(stripped):
            body = _BULLET_PREFIX.sub("", stripped)
            entries.append((current_section, f"- {body}"))
            allow_continuation = True
        elif raw_line[:1].isspace() and allow_continuation and entries:
            sec, prev = entries[-1]
            entries[-1] = (sec, f"{prev}\n{raw_line.rstrip()}")
        else:
            entries.append((current_section, f"- {stripped}"))
            allow_continuation = True
    return entries, dropped_structural


def fold_unreleased_notes(
    notes: str,
    unreleased: str,
    *,
    carried: Sequence[tuple[str, str]] = (),
) -> tuple[str, UnreleasedFold]:
    """Fold carried yanked-release entries and stray Unreleased lines into release notes, dropping duplicates."""
    if not unreleased.strip() and not carried:
        return notes, UnreleasedFold()
    preamble, sections = _parse_notes_sections(notes)
    seen = {
        key
        for line in (*preamble, *(item for lines in sections.values() for item in lines))
        if (key := _note_dedupe_key(line))
    }
    kept: list[str] = []
    dropped: list[str] = []
    for section, entry in carried:
        key = _note_dedupe_key(entry)
        if not key or key in seen:
            continue
        seen.add(key)
        sections.setdefault(section, []).append(entry)
        kept.append(entry)
    if unreleased.strip():
        before_unreleased = (len(kept), len(dropped))
        entries, dropped_structural = _parse_unreleased_entries(unreleased)
        dropped.extend(dropped_structural)
        for section, entry in entries:
            key = _note_dedupe_key(entry)
            if not key or key in seen:
                dropped.append(entry)
                continue
            seen.add(key)
            sections.setdefault(section, []).append(entry)
            kept.append(entry)
        if (len(kept), len(dropped)) == before_unreleased:
            dropped.extend(line.strip() for line in unreleased.splitlines() if line.strip())
    if not kept and not dropped:
        return notes, UnreleasedFold()
    blocks: list[str] = []
    if preamble:
        blocks.append("\n".join(preamble))
    for section, lines in sections.items():
        if lines:
            blocks.append(f"### {section}\n\n" + "\n".join(lines))
    rendered = ("\n\n".join(blocks) + "\n") if blocks else ""
    return rendered, UnreleasedFold(kept=tuple(kept), dropped=tuple(dropped))


def _fold_preview(items: Sequence[str], *, limit: int = 3) -> str:
    shown = [item.splitlines()[0][:100] for item in items[:limit]]
    suffix = f", +{len(items) - limit} more" if len(items) > limit else ""
    return ", ".join(repr(item) for item in shown) + suffix


def _format_unreleased_fold(fold: UnreleasedFold) -> str:
    details: list[str] = []
    if fold.kept:
        details.append(f"kept: {_fold_preview(fold.kept)}")
    if fold.dropped:
        details.append(f"dropped: {_fold_preview(fold.dropped)}")
    suffix = f" ({'; '.join(details)})" if details else ""
    return f"folded Unreleased changelog: kept {len(fold.kept)}, dropped {len(fold.dropped)}{suffix}"


def unreleased_must_be_empty(text: str) -> None:
    """Refuse a CHANGELOG.md whose Unreleased section holds anything (CI Gate check-changelog)."""
    if text.count(_UNRELEASED) != 1:
        raise CutError("CHANGELOG.md lacks one Unreleased heading")
    rest = text.split(_UNRELEASED, 1)[1].lstrip()
    lines = [line for line in rest.splitlines() if line.strip()]
    if not _RELEASE_START.match(rest) and not all(_LINK_DEFINITION.fullmatch(line) for line in lines):
        first = lines[0][:120]
        raise CutError(f"CHANGELOG.md Unreleased is not empty (starts {first!r}); the release command is its only "
                       "writer, so remove those lines on main first (docs/release.md, Changelog)")


def _record_changelog_with_fold(
    text: str, *, version: str, previous: str, date: str, notes: str, repo: str, yanked: bool = False,
    since: str | None = None,
) -> tuple[str, UnreleasedFold]:
    """Record the release section under Unreleased, folding and clearing any stray Unreleased lines."""
    try:
        prefix, unreleased_body, tail = _split_unreleased(text)
    except CutError:
        if f"\n## [{version}]" in text:
            return text, UnreleasedFold()
        raise CutError("CHANGELOG.md lacks one Unreleased heading and its compare link to the previous tag") from None
    if f"\n## [{version}]" in ("\n" + tail):
        return text, UnreleasedFold()
    from lu_machinery.orchestration.fleet_repos import repository_slugs

    accepted_links = {
        f"[Unreleased]: https://github.com/{slug}/compare/v{previous}...HEAD\n" for slug in repository_slugs(repo)
    }
    all_links = [line for line in text.splitlines(keepends=True) if line.startswith("[Unreleased]:")]
    tail_lines = tail.splitlines(keepends=True)
    tail_links = [index for index, line in enumerate(tail_lines) if line.startswith("[Unreleased]:")]
    if len(all_links) != 1 or len(tail_links) != 1 or tail_lines[tail_links[0]] not in accepted_links:
        raise CutError("CHANGELOG.md lacks one Unreleased heading and its compare link to the previous tag")
    carried = _yanked_changelog_entries(tail, since or previous)
    merged_notes, fold = fold_unreleased_notes(notes, unreleased_body, carried=carried)
    heading = f'<a id="v{version}"></a>\n## [{version}] - {date}' + (" [YANKED]" if yanked else "")
    section = f"{heading}\n\n{merged_notes.rstrip()}\n\n"
    tail_lines[tail_links[0]] = (
        f"[Unreleased]: https://github.com/{repo}/compare/v{version}...HEAD\n"
        f"[{version}]: https://github.com/{repo}/compare/v{since or previous}...v{version}\n"
    )
    return prefix + section + "".join(tail_lines), fold


def record_changelog(
    text: str, *, version: str, previous: str, date: str, notes: str, repo: str, yanked: bool = False,
    since: str | None = None,
) -> str:
    """Add the release's section under Unreleased and its compare link; idempotent per version.

    ``previous`` is the last tag, which the Unreleased link names. ``since`` (default ``previous``) is
    the release the notes start from, which the version's compare link starts from. Any stray lines
    under Unreleased are deterministically folded into the recorded notes (dropping duplicates) and
    cleared from Unreleased.
    """
    updated, _ = _record_changelog_with_fold(
        text, version=version, previous=previous, date=date, notes=notes, repo=repo, yanked=yanked, since=since,
    )
    return updated


def version_of(name: str, text: str) -> dict[str, str]:
    """The version fields a version file holds, keyed by a readable location."""
    if name == "pyproject.toml":
        return {name: tomllib.loads(text)["project"]["version"]}
    data = json_depth.loads(text, max_depth=512)
    found = {name: data["version"]}
    if name == "package-lock.json":
        found[f'{name} packages[""]'] = data["packages"][""]["version"]
    return found


def bump_version_file(name: str, text: str, old: str, new: str) -> str:
    """Rewrite one version file from ``old`` to ``new``, changing nothing else."""
    if name == "pyproject.toml":
        line = re.compile(rf'^version = "{re.escape(old)}"$', re.MULTILINE)
        if len(line.findall(text)) != 1:
            raise CutError(f"{name}: expected one version = \"{old}\" line")
        return line.sub(f'version = "{new}"', text, count=1)
    data = json_depth.loads(text, max_depth=512)
    if json.dumps(data, indent=2, ensure_ascii=False) + "\n" != text:
        raise CutError(f"{name}: not in npm's JSON layout; refusing to rewrite it")
    if data["version"] != old:
        raise CutError(f"{name}: version is {data['version']}, expected {old}")
    data["version"] = new
    if name == "package-lock.json":
        data["packages"][""]["version"] = new
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def heredoc(text: str, opener: str) -> str:
    """The body of the shell heredoc that starts on the line ending with ``opener``."""
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if line.rstrip().endswith(opener):
            terminator = opener.rsplit("<<", 1)[1].strip("'\"")
            body: list[str] = []
            for candidate in lines[index + 1:]:
                if candidate.strip() == terminator:
                    return textwrap.dedent("".join(body))
                body.append(candidate)
    raise CutError(f"heredoc {opener!r} not found")


def _uv_packages(lock: Path) -> list[dict]:
    try:
        packages = tomllib.loads(lock.read_text(encoding="utf-8")).get("package")
    except (OSError, ValueError) as exc:
        raise CutError(f"cannot read the uv lock ({type(exc).__name__})") from exc
    if not isinstance(packages, list) or not all(isinstance(package, dict) for package in packages):
        raise CutError("uv.lock package must be an array of tables")
    for package in packages:
        wheels = package.get("wheels", [])
        if not isinstance(package.get("name"), str) or not isinstance(wheels, list) or any(
            not isinstance(wheel, dict) or not isinstance(wheel.get("hash"), str) for wheel in wheels
        ):
            raise CutError("uv.lock has an invalid package name or wheel record")
    return packages


def wheel_only_requirements(exported: str, lock: Path) -> str:
    """Keep wheel hashes in the legacy consumer lock that is used by pip."""
    packages = _uv_packages(lock)
    wheel_hashes = {wheel["hash"] for package in packages for wheel in package.get("wheels", [])}
    pins = []
    for stanza in exported.replace("\\\n", " ").splitlines():
        if not stanza.strip() or stanza.lstrip().startswith("#"):
            continue
        requirement, *hashes = stanza.split(" --hash=")
        hashes = [part.strip() for part in hashes if part.strip() in wheel_hashes]
        if not hashes:
            raise CutError(f"release runtime requirement has no locked wheel hash: {requirement.strip()}")
        pins.append(requirement.strip() + " \\\n    --hash=" + " \\\n    --hash=".join(hashes))
    return "\n".join(pins) + "\n"


def _manifest_table(container: dict, key: str) -> dict:
    table = container.get(key, {})
    if not isinstance(table, dict):
        raise CutError(f"pyproject.toml {key} must be a table")
    return table


def _adopt_cooldown_exemption(text: str, uv: dict) -> str:
    """Keep the lock's command-line exemption in the manifest used by locked installs."""
    from packaging.utils import canonicalize_name

    key = "exclude-newer-package"
    overrides = _manifest_table(uv, key)
    for name, value in overrides.items():
        if canonicalize_name(name) == "lu-machinery":
            if value is not False:
                raise CutError("pyproject.toml must exempt lu-machinery from the uv cooldown (set it to false)")
            return text
    if key not in uv:
        text = text.rstrip("\n") + "\n\n[tool.uv.exclude-newer-package]\nlu-machinery = false\n"
    else:
        text, inserted = re.subn(
            r"(?m)^([ \t]*\[tool\.uv\.exclude-newer-package\][ \t]*(?:#[^\n]*)?\n)",
            r"\g<1>lu-machinery = false\n", text, count=1,
        )
        if not inserted:
            separator = ", " if overrides else " "
            text = re.sub(
                r"(?m)^([ \t]*exclude-newer-package[ \t]*=[ \t]*\{)[ \t]*",
                rf"\g<1> lu-machinery = false{separator}", text, count=1,
            )
    uv[key] = {**overrides, "lu-machinery": False}
    return text


_GITHUB_RELEASE_BASE = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/releases/download")


def _release_base_pattern(base: str) -> str:
    """A regex for *base*: a GitHub release base matches its owner/name in any case (GitHub slugs ignore case)."""
    match = _GITHUB_RELEASE_BASE.fullmatch(base)
    if match is None:
        return re.escape(base)
    return rf"https://github\.com/(?i:{re.escape(match[1])})/releases/download"


def adopt_manifest(
    text: str, release_base: str, version: str, *, previous_bases: Iterable[str] = ()
) -> tuple[str, str]:
    """Update the release wheel pin and keep its cooldown exemption in the lock inputs.

    The new pin is under *release_base*; the old one may also be under any of *previous_bases* (the
    release repository's other baked slug, before or after a transfer).
    """
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    manifest = tomllib.loads(text)
    uv = _manifest_table(_manifest_table(manifest, "tool"), "uv")
    source = _manifest_table(uv, "sources").get("lu-machinery")
    if not isinstance(source, dict) or not isinstance(old_url := source.get("url"), str) or not old_url.isascii():
        raise CutError("pyproject.toml must declare one lu-machinery wheel URL")
    bases = "|".join(_release_base_pattern(base) for base in (release_base, *previous_bases))
    old = re.fullmatch(rf"(?:{bases})/v(\d+\.\d+\.\d+)/lu_machinery-\1-py3-none-any\.whl", old_url)
    if old is None or text.count(old_url) != 1:
        raise CutError("pyproject.toml must declare one lu-machinery wheel URL from this release repository")
    project = _manifest_table(manifest, "project")
    groups = [project.get("dependencies", []), *_manifest_table(project, "optional-dependencies").values(),
              *_manifest_table(manifest, "dependency-groups").values()]
    if not all(isinstance(group, list) for group in groups):
        raise CutError("pyproject.toml dependency groups must be arrays")
    new_url = f"{release_base}/v{version}/lu_machinery-{version}-py3-none-any.whl"
    updated = text.replace(old_url, new_url)
    replacements: dict[str, str] = {}
    for group in groups:
        for index, spec in enumerate(group):
            if not isinstance(spec, str):  # PEP 735 group include
                continue
            req = Requirement(spec)
            if canonicalize_name(req.name) == "lu-machinery" and str(req.specifier) == f"=={old[1]}":
                group[index] = replacements[spec] = re.sub(rf"==\s*{re.escape(old[1])}\b", f"=={version}", spec, count=1)
    for spec, new_spec in replacements.items():
        for quote in ("'", '"'):
            updated = updated.replace(f"{quote}{spec}{quote}", f"{quote}{new_spec}{quote}")
    source["url"] = new_url
    updated = _adopt_cooldown_exemption(updated, uv)
    if tomllib.loads(updated) != manifest:
        raise CutError("could not update only the lu-machinery pin and cooldown exemption in pyproject.toml")
    return updated, new_url


# --- Steps ------------------------------------------------------------------------------------


def _resolve_site_root(key: str, raw: str) -> Path | None:
    """Resolve one sysconfig site-packages path, returning None only when genuinely absent.

    Fails closed with ``CutError`` on dangling symlinks (at the path or any ancestor), symlink loops,
    permission errors, or non-directory ancestors or leaves.
    """
    if "\x00" in raw:
        raise CutError(f"running interpreter {key} path contains NUL byte: {raw!r}")
    candidate = Path(raw)
    if not candidate.is_absolute():
        raise CutError(f"running interpreter {key} path must be absolute: {raw!r}")
    for ancestor in reversed(candidate.parents):
        try:
            os.lstat(ancestor)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise CutError(f"cannot inspect running interpreter {key} path {raw!r}: {exc}") from exc
        try:
            resolved_ancestor = ancestor.resolve(strict=True)
            ancestor_stat = os.stat(resolved_ancestor)
        except (OSError, RuntimeError, ValueError) as exc:
            raise CutError(f"cannot resolve running interpreter {key} path {raw!r}: {exc}") from exc
        if not stat.S_ISDIR(ancestor_stat.st_mode):
            raise CutError(f"running interpreter {key} path {raw!r} has non-directory ancestor {ancestor}")
    try:
        os.lstat(candidate)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise CutError(f"cannot inspect running interpreter {key} path {raw!r}: {exc}") from exc
    try:
        resolved = candidate.resolve(strict=True)
        resolved_stat = os.stat(resolved)
    except (OSError, RuntimeError, ValueError) as exc:
        raise CutError(f"cannot resolve running interpreter {key} path {raw!r}: {exc}") from exc
    if not stat.S_ISDIR(resolved_stat.st_mode):
        raise CutError(f"running interpreter {key} path {raw!r} is not a directory")
    return resolved


def _running_module_base(module: str) -> tuple[list[str | Path], Path | None]:
    """Command prefix and optional PYTHONPATH for ``module`` from the running lu_machinery package.

    Used so synchronous machinery CLI calls (publish, tiers, closeout_cli, budget-check) never
    fall back to a stale host interpreter when running from a newer venv or source checkout.
    """
    import lu_machinery

    if not sys.executable:
        raise CutError(f"cannot locate the running Python interpreter for {module}")
    python = Path(sys.executable).absolute()
    package_file: object = getattr(lu_machinery, "__file__", None)
    if not isinstance(package_file, str) or not package_file:
        raise CutError(f"cannot locate the running lu_machinery package for {module}")
    try:
        resolved_package = Path(package_file).resolve(strict=True)
        package_stat = os.stat(resolved_package)
    except (OSError, RuntimeError, ValueError) as exc:
        raise CutError(f"cannot resolve running lu_machinery package {package_file!r}: {exc}") from exc
    if not stat.S_ISREG(package_stat.st_mode) or resolved_package.parent.name != "lu_machinery":
        raise CutError(f"unexpected lu_machinery package path: {resolved_package}")
    package_root = resolved_package.parents[1]
    site_roots: list[Path] = []
    for key in ("purelib", "platlib"):
        raw = sysconfig.get_path(key)
        if not raw:
            continue
        resolved = _resolve_site_root(key, raw)
        if resolved is not None:
            site_roots.append(resolved)
    if package_root in site_roots:
        return [python, "-I", "-m", module], None
    root_text = str(package_root)
    if os.pathsep in root_text or "\n" in root_text or "\r" in root_text:
        raise CutError(f"unsafe lu_machinery package root for PYTHONPATH: {root_text!r}")
    return [python, "-P", "-s", "-m", module], package_root


def canary_plan(
    source: str, *, accounts_path: Path | None, env: Mapping[str, str],
) -> dict[str, tuple[str, dict[str, str]]] | None:
    """The candidate canary's ``{route: (model, {flag: value})}`` from its ``contract_canary.py`` text, or None.

    Read the transport map and candidate catalog without executing candidate code.
    Older candidates supply literal model IDs or tuples with embedded account flags.
    """
    import ast

    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    assignments = [(node.targets[0].id, node.value) for node in tree.body
                   if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)]
    transports = [value for key, value in assignments if key == "_RUN_TRANSPORTS"]
    values = transports or [value for key, value in assignments if key == "_RUN_MODELS"]
    if len(values) != 1:
        return None
    try:
        literal = ast.literal_eval(values[0])
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return None
    if not isinstance(literal, dict) or not literal:
        return None
    if all(isinstance(route, str) and isinstance(model, str) for route, model in literal.items()):
        from lu_machinery.config_layer import ConfigLayerError
        from lu_machinery.review.contract_canary import ACCOUNTS_CONFIG, canary_models, configured_canary_plan

        if accounts_path is None:
            raise CutError(f"contract canary candidate is missing config/{ACCOUNTS_CONFIG}")
        if transports:
            try:
                literal = canary_models(literal, base_path=accounts_path.with_name("model_catalog.yaml"), env=env)
            except (ConfigLayerError, OSError, ValueError, KeyError) as exc:
                raise CutError(f"contract canary model_catalog.yaml: {exc}") from None
        try:
            return configured_canary_plan(literal, base_path=accounts_path, env=env)
        except ConfigLayerError as exc:
            raise CutError(f"contract canary accounts: {exc}") from None
    plan: dict[str, tuple[str, dict[str, str]]] = {}
    for route, spec in literal.items():
        if (not isinstance(route, str) or not isinstance(spec, tuple) or not spec or len(spec) % 2 != 1
                or not all(isinstance(part, str) for part in spec)):
            return None
        plan[route] = (spec[0], dict(zip(spec[1::2], spec[2::2], strict=True)))
    return plan


def canary_allowance_refusal(snapshot: Mapping[str, object] | None,
                             plan: Mapping[str, tuple[str, Mapping[str, str]]] | None, *, now: dt.datetime) -> str | None:
    """Why the contract canary cannot pass now, or None: a usage window of a route it needs reads 0% left.

    ``snapshot`` is the routing budget the reviewer resolver reads; ``plan`` is the candidate's
    :func:`canary_plan`. Only a fresh probe counts, and each window is judged with its own reset: a
    window whose reset has passed counts as unknown. A missing, stale or unknown reading refuses
    nothing; the canary itself still decides.
    """
    from lu_machinery.agent_runtime import agy_accounts, model_pause
    from lu_machinery.agent_runtime.attempt_boundary import CLAUDE_ACCOUNT_KEY
    from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused, resolve_codex_account_label
    from lu_machinery.fleet import claude_account_lane

    if not isinstance(snapshot, Mapping) or not plan:
        return None
    diagnostics = snapshot.get("diagnostics")
    if not isinstance(diagnostics, Mapping) or diagnostics.get("stale") is not False:
        return None
    claude_label = plan["claude"][1].get("--claude-account") if "claude" in plan else None
    account = (claude_account_lane.account_from_record({CLAUDE_ACCOUNT_KEY: claude_label}, agent="claude")
               if claude_label else claude_account_lane.no_claude_account())
    try:
        view = claude_account_lane.bind_snapshot(snapshot, account=account)
    except (TypeError, ValueError, OverflowError):  # a malformed reading is unknown
        return None

    def mapping(value: object, key: str) -> Mapping[str, object]:
        found = value.get(key) if isinstance(value, Mapping) else None
        return found if isinstance(found, Mapping) else {}

    exhausted = []
    for route, (model, options) in sorted(plan.items()):
        route_name = route
        windows: dict[str, object] = {}
        if route == "claude":
            # The account's own meter (#10630); a row that is not a fresh reading is unknown.
            row = mapping(view.get("claude_accounts"), f"claude:{account.label}") if account.resolved else {}
            if row.get("status") == "ok" and row.get("stale") is False:
                windows = {name: {"remaining_pct": block.get("left_pct"), "resets_at": block.get("resets_at")}
                           for name in ("weekly", "session5h") if (block := mapping(row, name))}
        else:
            if route == "codex":
                try:
                    label = resolve_codex_account_label(options.get("--codex-account"))
                except CodexAccountRefused:
                    continue
                record = mapping(view.get("codex_accounts"), {"sub": "codex:a", "b-sub": "codex:b"}.get(label, ""))
            elif route == "agy":
                if model.startswith("claude-"):
                    continue  # an AGY Claude model draws other windows
                try:
                    label = agy_accounts.resolve_agy_account_label(options.get("--agy-account"))
                except agy_accounts.AgyAccountRefused:
                    continue
                if label == agy_accounts.DEFAULT_AGY_ACCOUNT:
                    record = mapping(view.get("agents"), "gemini")
                else:
                    record = mapping(view.get("agy_accounts"), agy_accounts.AGY_ACCOUNT_POOLS[label])
                    route_name = f"agy account {label}"
            else:
                record = mapping(view.get("agents"), route)
            probe = mapping(record, "codexbar")
            # The probe's own freshness decides; a route status the pace overlay set to unknown does not.
            if probe.get("stale") is False and probe.get("freshness") == "fresh":
                if route != "cursor":
                    windows = dict(mapping(probe, "windows"))
                elif model.startswith("grok-"):
                    # Grok draws the Cursor Models pool ("auto") within the included total. Other Models ("api",
                    # also windows.tertiary) and the Grok Bot meter do not refuse it (claude-cto ruling, #1807).
                    provider = mapping(probe, "provider_windows")
                    windows = {name: provider[name] for name in ("total", "auto") if name in provider}
        for name, window in sorted(windows.items()):
            used = model_pause._window_used_pct(window)
            reset = model_pause._reset_instant(window.get("resets_at") if isinstance(window, Mapping) else None)
            if used is None or used < 100 or (reset is not None and reset <= now):
                continue
            exhausted.append(f"{route_name} ({model}) {name} window, resets "
                             + (reset.isoformat(timespec="minutes") if reset else "at an unknown time"))
    if not exhausted:
        return None
    return ("contract canary cannot pass: no allowance left on " + "; ".join(exhausted)
            + "; cut after the reset (nothing built or published)")


@dataclass
class Cut:
    """One run's state: the work directory, its log and what has been published."""

    work: Path
    dry_run: bool
    machinery_remote: str
    product_remote: str
    machinery_repo: str
    product_repo: str
    host_python: Path
    primary: Path
    alert: bool
    x_agent: str
    started: float = field(default_factory=time.monotonic)
    head: str = ""
    version: str = ""
    previous: str = ""
    baseline: str = ""  # the last full release, where the notes start; previous unless that was withdrawn
    step: str = "start"
    built: str = ""
    ci: str = ""
    section: str = ""
    notes: str = ""
    unreleased_changelog: str = ""
    carried_yanked_changelog: tuple[tuple[str, str], ...] = ()
    uv: Path | None = field(default=None, init=False)
    # Fresh clones carry no identity. Commits and the annotated tag pass the registered
    # machinery checkout's user.name and user.email.
    git_identity: tuple[str, ...] = ()
    tag_pushed: bool = False  # the tag push was attempted; only the remote says whether it landed
    adopt_pr: int | None = None
    adopt_head: str = ""
    product_commit: str | None = None
    machinery_milestone: str | None = None
    product_milestone: str | None = None
    machinery_release_issue: str | None = None
    product_release_issue: str | None = None
    publisher_python: Path | None = None
    # The bound machinery runtime (``runtime.python``); ``None`` without a host binding.
    runtime_python: Path | None = None
    review_outcomes: dict[str, ReleasePrReviewOutcome | str] = field(default_factory=dict)
    # Product key tests' node-level outcome for the Acceptance notes: passed count and skipped node IDs.
    key_tests: str = ""
    product_test_exec_timeout_s: float = PRODUCT_TESTS_EXEC_TIMEOUT_S
    slot_wait_timeout_s: float | None = None
    slot_wait_max_attempts: int = SLOT_WAIT_MAX_ATTEMPTS
    slot_wait_backoff_base_s: float = SLOT_WAIT_BACKOFF_BASE_S
    slot_wait_backoff_cap_s: float = SLOT_WAIT_BACKOFF_CAP_S
    scheduled: bool = False
    now: dt.datetime | None = None
    windows: tuple[tuple[int, int], ...] = SCHEDULED_RELEASE_WINDOWS_UTC
    product_tests_mode: Literal["auto", "github", "local"] = "auto"
    github_proof_shards: int = release_proofs.DEFAULT_SHARDS
    github_startup_timeout_s: float = release_proofs.STARTUP_TIMEOUT_S
    github_workflow_ref: str = "main"
    pre_cut_state_root: Path | None = None
    proof_run_id: int | None = None
    proof_max_age_s: float = release_proofs.DEFAULT_PROOF_MAX_AGE_S
    reuse_pre_cut: bool = True
    skip_canary_preflight: bool = False
    cut_lock_path: Path | None = None
    deferred_result: SlotDeferredResult | None = field(default=None, init=False)
    _consumer_lock: Path | None = field(default=None, init=False)
    _github_proof: release_proofs.GitHubProofResult | None = field(default=None, init=False)
    _wheel_path: Path | None = field(default=None, init=False)
    failure_evidence: Path | None = field(default=None, init=False)
    _log_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _last_pr_verdict_context: tuple[str, int, str, Sequence[Mapping[str, object]]] | None = field(
        default=None, init=False,
    )

    # Plumbing

    def say(self, message: str) -> None:
        elapsed = int(time.monotonic() - self.started)
        line = f"[{elapsed // 60:02d}:{elapsed % 60:02d}] {message}"
        print(line, flush=True)

    def _append_cut_log(self, line: str) -> None:
        with self._log_lock, (self.work / "cut.log").open("a", encoding="utf-8") as handle:
            handle.write(line if line.endswith("\n") else line + "\n")

    @contextmanager
    def _cut_log_buffer(self) -> Iterator[io.StringIO]:
        buf = io.StringIO()
        try:
            yield buf
        finally:
            text = buf.getvalue()
            if text:
                self._append_cut_log(text)

    def _sleep(self, seconds: float) -> None:
        # Bounded retry backoff between slot-wait attempts (capped at slot_wait_backoff_cap_s).
        time.sleep(seconds)  # nosemgrep: python.lang.best-practice.arbitrary-sleep

    def _record_slot_deferred(self, deferred: SlotDeferredResult) -> None:
        self.deferred_result = deferred
        self._append_cut_log("release-cut slot-deferred: " + json.dumps(deferred.to_dict(), sort_keys=True))

    def run(
        self, argv: Sequence[str | Path], *, cwd: Path | None = None, env: Mapping[str, str] | None = None,
        timeout: int | float = 1800, check: bool = True, stdin: bytes | None = None, kill_group: bool = False,
        pass_fds: tuple[int, ...] = (),
    ) -> subprocess.CompletedProcess[str]:
        command = [str(part) for part in argv]
        child_env = dict(env) if env is not None else self.env()
        with self._cut_log_buffer() as handle:
            handle.write(f"$ {shlex.join(command)}\n")
            # An argv list built in this module from fixed verbs and checked values; no shell runs.
            if kill_group:
                # Capture raw bytes and decode with replacement so a timeout mid-UTF-8 character never drops output.
                with subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                    command, cwd=cwd or self.work, env=child_env, start_new_session=True,
                    stdin=subprocess.PIPE if stdin is not None else None,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=pass_fds,
                ) as child:
                    try:
                        raw_out, raw_err = child.communicate(input=stdin, timeout=timeout)
                    except subprocess.TimeoutExpired as exc:
                        # The unreaped leader holds the process group ID, even if npm has already exited.
                        if child.returncode is None:
                            with suppress(ProcessLookupError):
                                os.killpg(child.pid, signal.SIGKILL)
                        fallback_out = _decode_output(exc.stdout)
                        fallback_err = _decode_output(exc.stderr)
                        try:
                            drained_raw_out, drained_raw_err = child.communicate(timeout=5)
                        except (subprocess.TimeoutExpired, OSError):
                            drained_out, drained_err = "", ""
                        else:
                            drained_out = _decode_output(drained_raw_out)
                            drained_err = _decode_output(drained_raw_err)
                        stdout_text = drained_out or fallback_out
                        stderr_text = drained_err or fallback_err
                        handle.write(stdout_text + stderr_text + f"(timed out after {timeout:g}s)\n")
                        # Exception constructor only; preserves drained output without spawning a process.
                        raise subprocess.TimeoutExpired(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                            cmd=exc.cmd, timeout=exc.timeout, output=stdout_text, stderr=stderr_text,
                        ) from exc
                    except BaseException:
                        if child.returncode is None:
                            with suppress(ProcessLookupError):
                                os.killpg(child.pid, signal.SIGKILL)
                        raise
                    # This constructor stores the captured output and exit status.
                    result = subprocess.CompletedProcess(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                        command, child.returncode, _decode_output(raw_out), _decode_output(raw_err),
                    )
            else:
                input_text = stdin.decode() if stdin is not None else None
                try:
                    result = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                        command, cwd=cwd or self.work, env=child_env, input=input_text,
                        capture_output=True, text=True, timeout=timeout, check=False,
                    )
                except subprocess.TimeoutExpired as exc:
                    stdout_text = _decode_output(exc.stdout)
                    stderr_text = _decode_output(exc.stderr)
                    handle.write(stdout_text + stderr_text + f"(timed out after {timeout:g}s)\n")
                    # Exception constructor only; preserves decoded output without spawning a process.
                    raise subprocess.TimeoutExpired(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                        cmd=exc.cmd, timeout=exc.timeout, output=stdout_text, stderr=stderr_text,
                    ) from exc
            handle.write(result.stdout + result.stderr + f"(exit {result.returncode})\n")
        if check and result.returncode:
            tail = (result.stderr or result.stdout).strip().splitlines()[-15:]
            raise CutError(f"{shlex.join(command[:6])} exited {result.returncode}: " + "\n".join(tail))
        return result

    def env(self, **extra: str) -> dict[str, str]:
        env = {key: value for key, value in sanitized_git_env(strip_config_injection=True).items()
               if key not in {"PYTHONPATH", "PYTHONHOME"}}
        extra.setdefault(PRIMARY_ROOT_ENV, str(self.primary))
        if self.runtime_python is not None:
            # A host binding asserts the interpreter is the machinery runtime and the product root is its own
            # product checkout: an inherited product interpreter or the colocated default refuses every child.
            env.pop(INTERPRETER_ENV, None)
            env[LU_INTERPRETER_ENV] = str(self.runtime_python)
        elif not env.get(PRODUCT_ROOT_ENV):
            env[PRODUCT_ROOT_ENV] = str(self.primary)  # Legacy colocated cut.
        for setting, alias in ENV_ALIASES.items():
            if setting in extra:
                env.pop(alias, None)
            elif alias in extra:
                env.pop(setting, None)
        env.update(extra)
        return env

    def scratch_env(self, **extra: str) -> dict[str, str]:
        """Package tools and candidate code get a scratch home, shim-free PATH and no ambient credentials."""
        from lu_machinery.dispatcher.site_deps import _is_shim_dir

        raw_path = os.environ.get("PATH", "/usr/bin:/bin")
        clean_path = os.pathsep.join(
            entry for entry in raw_path.split(os.pathsep) if entry and not _is_shim_dir(entry)
        ) or "/usr/bin:/bin"
        env = {"PATH": clean_path, "HOME": str(self.work / "home"),
               "TMPDIR": str(self.work / "tmp"), "LANG": "C.UTF-8"}
        # Network configuration only: the npm install still needs the host's proxy.
        env.update({key: value for key, value in os.environ.items() if key.lower() in _PROXY_VARIABLES})
        env.update(extra)
        return env

    def _consumer_env(self, scratch: Path, python: Path, product: Path) -> dict[str, str]:
        """Select a state-only context for candidate probes, even on a configured host."""
        scratch = scratch.resolve(strict=True)
        state = scratch / "state"
        state.mkdir(mode=0o700)
        binding = scratch / "host.v1.json"
        binding.write_text(json.dumps({
            "schema": host_context.SCHEMA,
            "state_root": str(state),
            # The probe uses only the state role. It verifies the wheel separately.
            "runtime": {"python": str(python), "lu_machinery": self.built, "wheel_sha256": "0" * 64},
            "repos": {"machinery": str(product)},
            "products": {"consumer": {"repo": "machinery", "python": str(python)}},
            "default_product": "consumer",
            "private_tools": {},
            "cto": {"workspace": str(scratch), "starter": str(scratch / "unused"), "config_dir": str(scratch)},
            "selector_file": str(scratch / "unused-selector"),
            "monitor_url": "http://127.0.0.1",
        }), encoding="utf-8")
        env = self.scratch_env(
            LU_PRODUCT_ROOT=str(product),
            LEARN_UKRAINIAN_PRIMARY_REPO_ROOT=str(product),
            LEARN_UKRAINIAN_PYTHON=str(python),
            LU_STATE_ROOT=str(state),
            **{host_context.CONTEXT_ENV: str(binding)},
        )
        host_context.load_host_context(role="state", env=env)
        return env

    def venv(self, path: Path) -> Path:
        """A venv with no group- or other-writable file; returns its interpreter.

        venv copies its activate scripts with the source's mode (shutil.copymode), which the umask
        does not mask, and some Python installs ship them 0664.
        """
        self.run([self.host_python, "-I", "-m", "venv", path], env=self.scratch_env())
        for script in (path / "bin").iterdir():
            mode = script.lstat().st_mode
            if stat.S_ISREG(mode) and mode & 0o022:
                script.chmod(stat.S_IMODE(mode) & ~0o022)
        return path / "bin/python"

    def git(self, repo: Path, *args: str, **kwargs) -> str:
        return self.run(["git", "-C", repo, *args], **kwargs).stdout.strip()

    def fetch_public_main(self, repo: Path, remote: str) -> None:
        # The pre-push scan needs the public head's objects to exclude already-public history.
        self.git(repo, "fetch", "--quiet", "--no-tags", "--", remote,
                 "+refs/heads/main:refs/remotes/origin/main", timeout=300)

    def committer(self) -> tuple[str, ...]:
        if not self.git_identity:
            raise CutError("no git user.name and user.email in the registered machinery checkout")
        return self.git_identity

    def alert_cto(self, body: str, key: str) -> None:
        if not self.alert:
            self.say("alert suppressed (--no-alert): " + body.splitlines()[0])
            return
        # The plane root resolves from cwd; the work directory is not a checkout, so anchor at the primary.
        self.run(
            [self.runtime_python or self.host_python, "-I", "-m", "lu_machinery.fleet_comms", "channel", "publish",
             "cto", "-",
             "--sender", "release-cut", "--source", "release", "--recipient", ALERT_RECIPIENT,
             "--idempotency-key", key],
            cwd=self.primary, stdin=body.encode(), timeout=120,
        )

    def _module_invocation(self, module: str, *args: str | Path) -> tuple[list[str | Path], dict[str, str]]:
        """Command and environment for a synchronous ``lu_machinery`` CLI using the release's own code."""
        if self.publisher_python is not None:
            return [self.publisher_python.absolute(), "-I", "-m", module, *args], self.env()
        base, package_root = _running_module_base(module)
        if package_root is None:
            return [*base, *args], self.env()
        env = {key: value for key, value in self.env().items() if not key.startswith("PYTHON")}
        env["PYTHONPATH"] = str(package_root)
        return [*base, *args], env

    def publisher_invocation(self, *args: str) -> tuple[list[str | Path], dict[str, str]]:
        """Command and environment for ``lu_machinery.publish`` using the release's own code."""
        return self._module_invocation("lu_machinery.publish", *args)

    def publisher(self, *args: str) -> str:
        argv, env = self.publisher_invocation(*args)
        return self.run(argv, env=env, timeout=600).stdout

    def verify_milestone(self, repo: str, milestone: str | None, *, label: str) -> tuple[int, str] | None:
        """Verify one configured release milestone against live repository milestones before publishing."""
        if milestone is None:
            return None
        checked = _validate_release_milestone(milestone, repo_label=f"{label} ({repo})")
        from lu_machinery.opsec.prepublish import PublishBlocked
        from lu_machinery.publish import github as publish_github

        try:
            return publish_github.resolve_repo_milestone(
                repo, checked, cwd=self.primary, env=self.env(),
            )
        except PublishBlocked as exc:
            raise CutError(str(exc)) from None

    def verify_release_issue(self, repo: str, issue_ref: str | None, *, label: str) -> tuple[str, int] | None:
        """Verify one configured release tracking issue is open before publishing."""
        if issue_ref is None:
            return None
        checked = _validate_release_issue(issue_ref, repo_label=f"{label} ({repo})")
        from lu_machinery.common import github_client
        from lu_machinery.opsec.prepublish import PublishBlocked
        from lu_machinery.publish import github as publish_github

        try:
            return publish_github.verify_open_issue(repo, checked, cwd=self.primary, env=self.env())
        except (PublishBlocked, github_client.GitHubRateLimited) as exc:
            raise CutError(str(exc)) from None

    def release_duplicate_conflicts(
        self, repo: str, title: str, body: str,
    ) -> list[tuple[int, str, str, list[str]]]:
        """Return prior open or recent-unmerged-closed PRs conflicting with a release PR."""
        from lu_machinery.common import github_client
        from lu_machinery.opsec.prepublish import PublishBlocked
        from lu_machinery.publish import github as publish_github

        try:
            return publish_github.pr_duplicate_conflicts(repo, title, body, cwd=self.primary, env=self.env())
        except (PublishBlocked, github_client.GitHubRateLimited) as exc:
            raise CutError(str(exc)) from None

    def _with_release_supersedes(self, repo: str, title: str, body_text: str) -> str:
        """Append Supersedes/Replacement reason for closed-unmerged conflicts; refuse open conflicts."""
        conflicts = self.release_duplicate_conflicts(repo, title, body_text)
        if not conflicts:
            return body_text
        open_conflicts = [num for num, state, _title, _reasons in conflicts if state == "open"]
        if open_conflicts:
            open_nums = ", ".join(f"#{num}" for num in open_conflicts)
            raise CutError(
                f"PR_DUPLICATE_REFUSED: open release PR(s) {open_nums} in {repo} already conflict with "
                f"{title!r}; continue or close them before re-cutting."
            )
        nums = ", ".join(f"#{num}" for num, _state, _title, _reasons in conflicts)
        return (
            body_text
            + f"\nSupersedes {nums}\n"
            + f"Replacement reason: Release cut for lu-machinery {self.version} "
            + f"re-opened after earlier release PR ({nums}) was closed unmerged.\n"
        )

    def report_release_milestones(self, *, include_adopt: bool = True) -> None:
        """Verify and print the release PR milestones and tracking issues configured for this cut."""
        self.step = "release milestones"
        adopt = (
            self.verify_milestone(self.product_repo, self.product_milestone, label="adopt")
            if include_adopt
            else None
        )
        post = self.verify_milestone(self.machinery_repo, self.machinery_milestone, label="post-release")
        parts: list[str] = []
        if include_adopt:
            adopt_desc = f"{adopt[1]} (#{adopt[0]})" if adopt is not None else "none"
            parts.append(f"adopt ({self.product_repo})={adopt_desc}")
        post_desc = f"{post[1]} (#{post[0]})" if post is not None else "none"
        parts.append(f"post-release ({self.machinery_repo})={post_desc}")
        self.say("release milestones: " + ", ".join(parts))

        adopt_issue = (
            self.verify_release_issue(self.product_repo, self.product_release_issue, label="adopt")
            if include_adopt
            else None
        )
        post_issue = self.verify_release_issue(self.machinery_repo, self.machinery_release_issue, label="post-release")
        if adopt_issue is not None or post_issue is not None:
            issue_parts: list[str] = []
            if include_adopt:
                adopt_issue_desc = f"{adopt_issue[0]}#{adopt_issue[1]}" if adopt_issue is not None else "none"
                issue_parts.append(f"adopt ({self.product_repo})={adopt_issue_desc}")
            post_issue_desc = f"{post_issue[0]}#{post_issue[1]}" if post_issue is not None else "none"
            issue_parts.append(f"post-release ({self.machinery_repo})={post_issue_desc}")
            self.say("release tracking issues: " + ", ".join(issue_parts))

    # Preflight and build

    def check_uv_requirement(self, uv: Path, manifest: str, *, side: Literal["machinery", "product"]) -> None:
        try:
            tool = _manifest_table(tomllib.loads(manifest), "tool")
            required = _manifest_table(tool, "uv").get("required-version")
        except (CutError, tomllib.TOMLDecodeError) as exc:
            raise UvPreflightError(side, "could not read [tool.uv] required-version from pyproject.toml") from exc
        if not isinstance(required, str) or not required.strip():
            raise UvPreflightError(side, "pyproject.toml must declare a nonempty [tool.uv] required-version")

        # Let uv apply its own version semantics to just this setting. cache dir needs no project or network.
        with tempfile.TemporaryDirectory(dir=self.work) as scratch:
            config = Path(scratch) / "uv.toml"
            config.write_text(f"required-version = {json.dumps(required, ensure_ascii=False)}\n", encoding="utf-8")
            try:
                self.run([uv, "--offline", "--config-file", config, "cache", "dir"], env=self.scratch_env(), timeout=30)
            except (CutError, OSError, subprocess.SubprocessError, UnicodeError) as exc:
                raise UvPreflightError(
                    side, f"uv on PATH could not satisfy [tool.uv] required-version {required!r} (see cut.log)",
                ) from exc

    def prepare_uv(self, machinery_manifest: str) -> None:
        executable = shutil.which("uv")
        if executable is None:
            raise UvPreflightError("runner", "uv is not on PATH")
        uv = Path(executable).absolute()
        self.check_uv_requirement(uv, machinery_manifest, side="machinery")

        product = self.work / "product"
        # --depth needs a URL; a local checkout path becomes file://.
        local = Path(self.product_remote)
        remote = local.resolve().as_uri() if local.is_dir() else self.product_remote
        self.run(["git", "clone", "--quiet", "--depth", "1", "--branch", "main", "--", remote, product], timeout=900)
        try:
            manifest = self.git(product, "show", "HEAD:pyproject.toml")
        except (CutError, OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise UvPreflightError("product", "could not read pyproject.toml at product main") from exc
        self.check_uv_requirement(uv, manifest, side="product")
        if not (product / "uv.lock").is_file():
            raise UvPreflightError("product", "uv.lock is required on product main")
        self.uv = uv

    def preflight(self) -> tuple[Decision, list[str], str]:
        self.step = "preflight"
        if self.scheduled:
            now = self.now or dt.datetime.now(dt.UTC)
            window = active_release_window(now, windows=self.windows)
            if window is None:
                reason = f"outside scheduled release window ({format_utc_windows(self.windows)})"
                return Decision("skip", reason, ""), [], ""
        self.committer()  # tag and commits need it; refuse before the clone and the wheel build
        clone = self.work / "machinery"
        self.run(["git", "clone", "--quiet", "--no-checkout", self.machinery_remote, clone], timeout=900)
        self.head = self.git(clone, "rev-parse", "refs/remotes/origin/main^{commit}")
        last_tag = self.git(clone, "describe", "--tags", "--abbrev=0", "--match", _TAG_GLOB, self.head)
        self.previous = last_tag.removeprefix("v")
        tag_commit = self.git(clone, "rev-parse", f"{last_tag}^{{commit}}")
        baseline = self.last_full_release(clone, last_tag)
        self.baseline = baseline.removeprefix("v")
        titles = self.git(clone, "log", "--first-parent", "--format=%s", f"{baseline}..{self.head}").splitlines()
        changed_paths = non_bump_changed_paths(clone, baseline, self.head) if self.scheduled else None
        manifests = {name: self.git(clone, "show", f"{self.head}:{name}") for name in VERSION_FILES}
        versions: dict[str, str] = {}
        for name, manifest in manifests.items():
            versions.update(version_of(name, manifest))
        tags = self.git(clone, "tag", "--list", "v*").splitlines()
        changelog = self.run(["git", "-C", clone, "show", f"{self.head}:CHANGELOG.md"]).stdout
        runs = self.run(
            ["gh", "run", "list", "-R", self.machinery_repo, "--commit", self.head, "--workflow", CI_WORKFLOW,
             "--json", "headSha,conclusion,status,event,databaseId", "--limit", "20"],
            check=not self.dry_run, timeout=120,
        )
        try:
            run_rows = json_depth.loads(runs.stdout, max_depth=512) if runs.returncode == 0 else []
        except json.JSONDecodeError:
            run_rows = []
        if runs.returncode:
            self.say(f"CI Gate unverified here: gh run list exited {runs.returncode}")
        self.ci = ci_gate_state(run_rows, self.head)[1]
        decision = preflight(
            head=self.head, last_tag=last_tag, last_tag_commit=tag_commit, baseline=baseline,
            titles=titles, versions=versions, tags=tags, runs=run_rows, changelog=changelog,
            changed_paths=changed_paths, require_runtime_changes=self.scheduled,
        )
        try:
            _, self.unreleased_changelog, tail = _split_unreleased(changelog)
            self.carried_yanked_changelog = tuple(_yanked_changelog_entries(tail, baseline))
        except CutError:
            self.unreleased_changelog = ""
            self.carried_yanked_changelog = ()
        self.version = decision.version
        proceeds = decision.action == "cut" or (self.dry_run and decision.action == "refuse")
        if proceeds and self.skip_canary_preflight:
            self.say("contract canary: skipped by --skip-canary")
        elif proceeds and self.reuse_pre_cut and self._pre_cut_canary_ready():
            self.say(
                f"contract canary: verified pre-cut receipts already present for {self.head[:12]}; "
                "candidate wheel will re-verify before skipping live routes"
            )
        elif proceeds:
            # A dry run and a cut refuse alike, before any build or publish.
            from lu_machinery.fleet import credit_lane

            # The candidate's own route plan, as its canary will run it.
            plan = self.candidate_canary_plan(clone)
            accounts = [f"{route}={options[flag]}" for route, (_, options) in sorted((plan or {}).items())
                        if (flag := f"--{route}-account") in options]
            if accounts:
                self.say("contract canary accounts: " + ", ".join(accounts))
            snapshot = credit_lane.read_routing_budget(timeout=30.0)  # a cut can wait; an unread budget refuses nothing
            if refused := canary_allowance_refusal(snapshot, plan, now=dt.datetime.now(dt.UTC)):
                raise CutError(refused)
            diagnostics = snapshot.get("diagnostics") if isinstance(snapshot, Mapping) else None
            unknown = ("candidate route plan unreadable" if not plan else "routing budget unread" if snapshot is None
                       else None if isinstance(diagnostics, Mapping) and diagnostics.get("stale") is False
                       else "routing budget stale")
            self.say("contract canary allowance: "
                     + (f"{unknown}; the canary decides" if unknown else "no window it needs reads a fresh 0%"))
            self.canary_admission(plan)
        if decision.action == "cut":
            self.verify_ci_receipt(clone, run_rows)
        if proceeds:
            self.prepare_uv(manifests["pyproject.toml"])
        return decision, titles, versions["pyproject.toml"]

    def candidate_canary_plan(self, clone: Path) -> dict[str, tuple[str, dict[str, str]]] | None:
        """Use the candidate's packaged accounts with the same host override as the canary child."""
        from lu_machinery.review.contract_canary import ACCOUNTS_CONFIG, canary_environment

        source = self.git(clone, "show", f"{self.head}:lu_machinery/review/contract_canary.py", check=False)
        config_path = f"lu_machinery/config/{ACCOUNTS_CONFIG}"
        if not self.git(clone, "ls-tree", self.head, "--", config_path):
            return canary_plan(source, accounts_path=None, env={})
        env = self.env()
        with tempfile.TemporaryDirectory(dir=self.work) as temporary:
            accounts_path = Path(temporary) / ACCOUNTS_CONFIG
            accounts_path.write_text(self.git(clone, "show", f"{self.head}:{config_path}"), encoding="utf-8")
            if "_RUN_TRANSPORTS" in source:
                catalog_path = accounts_path.with_name("model_catalog.yaml")
                catalog_path.write_text(self.git(clone, "show", f"{self.head}:lu_machinery/config/model_catalog.yaml"),
                                        encoding="utf-8")
            return canary_plan(source, accounts_path=accounts_path, env=canary_environment(env) or env)

    def check_capacity(self, source: Path) -> None:
        """Check before cloning. Preflight still checks the exact candidate's route plan."""
        from lu_machinery.review import contract_canary

        home = Path.home()
        runs_canary = not self.dry_run and not self.skip_canary_preflight
        shared = runs_canary and home.stat().st_dev == self.work.stat().st_dev
        if not shared:
            refused = contract_canary.disk_refusal(self.work, _CUT_SCRATCH_BYTES)
            if refused:
                raise CutNotAdmittedError(refused)
        if runs_canary:
            refused = contract_canary._space_refusal(
                home, source, self.env(), additional_bytes=_CUT_SCRATCH_BYTES if shared else 0,
            )
            if refused:
                raise CutNotAdmittedError(refused)
            self.canary_admission(contract_canary._RUN_MODELS)

    def canary_admission(self, plan: Mapping[str, object] | None) -> None:
        """Refuse before any build when dispatch admission cannot start every canary route together now.

        The routes run read-only through this host's dispatch admission; one that is refused for the whole release
        hold fails the cut after the product tests (admission-reserve-fix). An unreadable plan, task store or
        admission setting refuses nothing: the canary itself still decides.
        """
        from lu_machinery.common.repo_root import StateRootError
        from lu_machinery.common.task_store_paths import tasks_dir
        from lu_machinery.orchestration import dispatch_admission

        if not plan:
            self.say("contract canary admission: candidate route plan unreadable; the canary decides")
            return
        try:
            refused, status = dispatch_admission.read_only_routes_admission(tasks_dir(), plan)
        except (StateRootError, OSError, ValueError) as exc:
            self.say(f"contract canary admission: unread ({type(exc).__name__}); the canary decides")
            return
        if refused is not None:
            error = CutNotAdmittedError if getattr(refused, "limit", None) in _PASSING_LIMITS else CutError
            raise error(f"contract canary cannot be admitted: {refused}; cut when the shared pool has room "
                        "(nothing built or published)")
        self.say(f"contract canary admission: {status}")

    def verify_ci_receipt(self, clone: Path, run_rows: Sequence[Mapping[str, object]]) -> None:
        """Read only the newest successful main push's attempt-specific artifact."""
        newest = max((run for run in run_rows if run.get("headSha") == self.head and run.get("event") == "push"),
                     key=lambda run: int(str(run.get("databaseId", 0))))
        run_id = str(newest["databaseId"])
        target = json_depth.loads(self.publisher("read", "run", "--repo", self.machinery_repo, "--number", run_id), max_depth=512)
        if not isinstance(target, dict) or str(target.get("id")) != run_id:
            raise CutError("CI evidence target run id mismatch")
        attempt = target.get("run_attempt")
        if type(attempt) is not int or attempt < 1:
            raise CutError("CI evidence target run attempt is unavailable")
        destination = self.work / "ci-evidence"
        self.run(["gh", "run", "download", run_id, "-R", self.machinery_repo,
                  "--name", f"ci-gate-evidence-{attempt}", "--dir", destination], timeout=120)
        try:
            receipt = json_depth.loads((destination / "ci-gate-evidence.json").read_text(encoding="utf-8"), max_depth=512)
        except (OSError, ValueError) as exc:
            raise CutError("CI evidence receipt is missing or malformed") from exc
        source, source_jobs = None, []
        if isinstance(receipt, dict) and receipt.get("mode") == "reuse":
            binding = receipt.get("source")
            if not isinstance(binding, dict) or type(binding.get("run_id")) is not int or binding["run_id"] < 1:
                raise CutError("CI evidence source run id is invalid")
            source_id = str(binding["run_id"])
            source = json_depth.loads(self.publisher("read", "run", "--repo", self.machinery_repo, "--number", source_id), max_depth=512)
            source_attempt = binding.get("run_attempt")
            if type(source_attempt) is not int or source_attempt < 1:
                raise CutError("CI evidence source run attempt is invalid")
            jobs = json_depth.loads(self.run(["gh", "run", "view", source_id, "-R", self.machinery_repo,
                                       "--attempt", str(source_attempt), "--json", "jobs"], timeout=120).stdout, max_depth=512)
            source_jobs = jobs.get("jobs", [])
            if not isinstance(source_jobs, list) or not all(isinstance(job, dict) for job in source_jobs):
                raise CutError("CI evidence source jobs are malformed")
        tree = self.git(clone, "rev-parse", f"{self.head}^{{tree}}")
        validate_ci_receipt(receipt, repository=self.machinery_repo, target=target, commit=self.head, tree=tree,
                            source=source, source_jobs=source_jobs)
        self.ci += f"; {receipt['mode']} receipt verified on tree {tree}"

    def build(self, built_version: str) -> dict[str, Path]:
        self.step = "build"
        src, dist = self.work / "src", self.work / "dist"
        src.mkdir()
        dist.mkdir()
        archive = self.run(["git", "-C", self.work / "machinery", "archive", "--format=tar", "-o",
                            self.work / "src.tar", self.head])
        del archive
        previous_umask = os.umask(0o022)
        try:
            self.run(["tar", "-x", "-f", self.work / "src.tar", "-C", src])
            uv = self.uv or shutil.which("uv")
            if uv is None:
                raise CutError("uv is not on PATH; the release build tools are exported from uv.lock")
            pins = self.work / "build-requirements.txt"
            exported = self.run(
                [uv, "export", "--locked", "--quiet", "--format", "requirements.txt",
                 "--no-emit-project", "--only-group", "build",
                 "--no-python-downloads", "--python", self.host_python],
                cwd=src,
                env=self.scratch_env(),
            ).stdout
            pins.write_text(exported, encoding="utf-8")
            build_python = self.venv(self.work / "build-venv")
            self._pip_install_cached(build_python, pins)
            commit_epoch = self.git(self.work / "machinery", "show", "-s", "--format=%ct", self.head)
            if not commit_epoch.isdigit():
                raise CutError(f"cannot determine commit timestamp for {self.head}: {commit_epoch!r}")
            self.run([build_python, "-I", "-m", "build", "--sdist", "--wheel", "--no-isolation",
                      "--outdir", dist, src],
                     env=self.scratch_env(SOURCE_DATE_EPOCH=commit_epoch, PYTHONHASHSEED="0", LC_ALL="C.UTF-8"))
        finally:
            os.umask(previous_umask)
        files = {"wheel": dist / f"lu_machinery-{built_version}-py3-none-any.whl",
                 "sdist": dist / f"lu_machinery-{built_version}.tar.gz"}
        if sorted(path.name for path in dist.iterdir()) != sorted(path.name for path in files.values()):
            raise CutError(f"expected exactly {[p.name for p in files.values()]} in dist")
        sums = "".join(f"{sha256(path)}  {path.name}\n" for path in files.values())
        (dist / "SHA256SUMS").write_text(sums, encoding="utf-8")
        files["sums"] = dist / "SHA256SUMS"
        self._wheel_path = files["wheel"]
        self.say(f"built {files['wheel'].name} sha256:{sha256(files['wheel'])}")
        return files

    def _release_cache_dir(self, *parts: str) -> Path | None:
        """Return a private (0700) download-only cache directory under state_root, or None if unavailable/unsafe."""
        from lu_machinery import state_paths

        state_root = self._resolved_pre_cut_state_root()
        if state_root is None:
            return None
        try:
            cache = state_paths.batch_state_path("release-cache", *parts, root=state_root)
            cache.mkdir(parents=True, exist_ok=True, mode=0o700)
            info = os.lstat(cache)
        except (OSError, ValueError):
            return None
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or (stat.S_IMODE(info.st_mode) & 0o022):
            return None
        return cache

    def _pip_download_to_cache(self, python: Path, requirements: Path, wheel_cache: Path) -> None:
        """Download hash-verified wheels into a private temp dir and atomically publish into wheel_cache."""
        with tempfile.TemporaryDirectory(prefix=".dl-", dir=wheel_cache) as staging:
            staging_dir = Path(staging)
            self.run(
                [python, "-I", "-m", "pip", "download", "--no-cache-dir", "--disable-pip-version-check",
                 "--no-input", "--require-hashes", "--only-binary=:all:", "--no-deps", "--dest", staging_dir,
                 "--requirement", requirements],
                env=self.scratch_env(),
            )
            for item in staging_dir.iterdir():
                if item.is_file():
                    os.replace(item, wheel_cache / item.name)

    def _pip_install_cached(self, python: Path, requirements: Path) -> None:
        """Install hash-locked wheels into a fresh venv, reusing a download-only wheel cache offline first."""
        wheel_cache = self._release_cache_dir("wheels") if self.reuse_pre_cut else None
        base: list[str | Path] = [
            python, "-I", "-m", "pip", "install", "--no-cache-dir", "--disable-pip-version-check",
            "--no-input", "--require-hashes", "--only-binary=:all:", "--no-deps", "--requirement", requirements,
        ]
        if wheel_cache is None:
            self.run(base, env=self.scratch_env())
            return
        offline_cmd: list[str | Path] = [*base[:8], "--no-index", "--find-links", wheel_cache, *base[8:]]
        if self.run(offline_cmd, env=self.scratch_env(), check=False).returncode == 0:
            return
        self._pip_download_to_cache(python, requirements, wheel_cache)
        self.run(offline_cmd, env=self.scratch_env())

    def wheelhouse(self, files: Mapping[str, Path], built_version: str) -> Path:
        self.step = "wheelhouse"
        house = self.work / "wheelhouse"
        house.mkdir()
        # Export core and the runtime extras with hashes, as in CI. The
        # consumer lock keeps the bare release pin used by product CI.
        uv = self.uv or shutil.which("uv")
        if uv is None:
            raise CutError("uv is not on PATH; the release wheelhouse is exported from uv.lock")
        lock = self.work / "runtime-requirements.txt"
        exported = self.run([uv, "export", "--locked", "--quiet", "--format", "requirements.txt",
                             "--no-emit-project", "--no-default-groups", "--all-extras", "--no-extra", "test",
                             "--no-python-downloads", "--python", self.host_python],
                            cwd=self.work / "src", env=self.scratch_env()).stdout
        lock.write_text(exported, encoding="utf-8")
        # The build venv's pip, as in CI: an interpreter from `uv sync` has no pip of its own.
        pip_python = self.work / "build-venv/bin/python"
        wheel_cache = self._release_cache_dir("wheels") if self.reuse_pre_cut else None
        dl_base: list[str | Path] = [
            pip_python, "-I", "-m", "pip", "download", "--no-cache-dir", "--disable-pip-version-check",
            "--no-input", "--require-hashes", "--only-binary=:all:", "--no-deps", "--dest", house,
            "--requirement", lock,
        ]
        if wheel_cache is not None:
            offline_dl: list[str | Path] = [*dl_base[:8], "--no-index", "--find-links", wheel_cache, *dl_base[8:]]
            if self.run(offline_dl, env=self.scratch_env(), check=False).returncode != 0:
                self._pip_download_to_cache(pip_python, lock, wheel_cache)
                self.run(offline_dl, env=self.scratch_env())
        else:
            self.run(dl_base, env=self.scratch_env())
        shutil.copy2(files["wheel"], house)
        consumer = self.work / "consumer.lock"
        consumer.write_text(
            f"lu-machinery=={built_version} \\\n    --hash=sha256:{sha256(files['wheel'])}\n"
            + wheel_only_requirements(exported, self.work / "src/uv.lock"),
            encoding="utf-8",
        )
        return consumer

    def _install_venv(self, venv: Path, consumer_lock: Path, built_version: str) -> Path:
        """Install the locked wheelhouse offline into ``venv``, run pip check, and verify isolated import."""
        python = self.venv(venv).absolute()
        self.run([python, "-I", "-m", "pip", "install", "--disable-pip-version-check", "--force-reinstall",
                  "--no-index", "--find-links", self.work / "wheelhouse", "--require-hashes", "--only-binary=:all:",
                  "-r", consumer_lock], env=self.scratch_env())
        self.run([python, "-I", "-m", "pip", "check", "--disable-pip-version-check"], env=self.scratch_env())
        shown = self.run([python, "-I", "-c", _SHOW_LU], env=self.scratch_env()).stdout.split()
        if shown[0] != built_version or not Path(shown[1]).resolve().is_relative_to(venv.resolve()):
            raise CutError(f"clean environment imported {shown}, not {built_version} from {venv}")
        return python

    def install(self, consumer_lock: Path, built_version: str) -> Path:
        """Clean machinery-only environment: install, pip check and isolated import."""
        self.step = "clean install"
        python = self._install_venv(self.work / "accept", consumer_lock, built_version)
        self.publisher_python = python
        self._consumer_lock = consumer_lock
        self.say(f"clean install and import: lu-machinery {built_version} (publisher: {python} -I)")
        return python

    # Publish

    def publish(self, files: Mapping[str, Path], notes: str) -> None:
        self.step = "tag and publish"
        tag = f"v{self.version}"
        clone = self.work / "machinery"
        self.git(clone, *self.committer(), "tag", "-a", tag, self.head, "-m", f"lu-machinery {self.version}")
        self.notes = notes
        self.fetch_public_main(clone, self.machinery_remote)
        self.tag_pushed = True
        self.run(["git", "-C", clone, "push", self.machinery_remote, f"refs/tags/{tag}"], timeout=300)
        notes_file = self.work / "notes-prerelease.md"
        notes_file.write_text(notes, encoding="utf-8")
        self.publisher("release-create", "--repo", self.machinery_repo, "--tag", tag,
                       "--title", f"lu-machinery {self.version}", "--notes-file", str(notes_file),
                       "--prerelease", "--assets", str(files["wheel"]), "--assets", str(files["sdist"]),
                       "--assets", str(files["sums"]))
        published = self.work / "published"
        self.run(["gh", "release", "download", tag, "-R", self.machinery_repo, "-D", published], timeout=600)
        if sorted(path.name for path in published.iterdir()) != sorted(path.name for path in files.values()):
            raise CutError(f"published assets differ from the built files: {sorted(os.listdir(published))}")
        self.run(["sha256sum", "--check", "--strict", "SHA256SUMS"], cwd=published)
        for path in files.values():
            if sha256(published / path.name) != sha256(path):
                raise CutError(f"published {path.name} differs from the built file")
        self.say(f"published pre-release {tag}; downloaded assets match SHA256SUMS")

    def refresh_adopt_snapshot(self, product: Path) -> str | None:
        """Refresh the optional product snapshot with the verified candidate wheel."""
        manifest = product / "pyproject.toml"
        if not manifest.exists():
            return None
        try:
            manifest_data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        except (ValueError, RecursionError) as exc:
            raise CutError("ADOPTION_SNAPSHOT_CONFIG: could not parse product pyproject.toml") from exc
        tool = _manifest_table(manifest_data, "tool")
        settings = _manifest_table(tool, "lu-machinery")
        if "adoption-snapshot" not in settings:
            return None
        self.step = "adopt snapshot"
        config = _manifest_table(settings, "adoption-snapshot")
        module, output = config.get("module"), config.get("output")
        if (set(config) != {"module", "output"}
                or not isinstance(module, str) or _ADOPTION_MODULE.fullmatch(module) is None
                or not isinstance(output, str) or not _is_valid_adoption_output(output)):
            raise CutError("ADOPTION_SNAPSHOT_CONFIG: expected a dotted Python module and relative .json output")
        module_file = module.replace(".", "/") + ".py"
        for relative in (module_file, output):
            path = product / relative
            path_error = f"ADOPTION_SNAPSHOT_PATH: expected a regular file in the product checkout: {relative}"
            try:
                if path.resolve(strict=True) != product.resolve(strict=True) / relative or not path.is_file():
                    raise CutError(path_error)
            except (OSError, RuntimeError) as exc:
                raise CutError(path_error) from exc
            try:
                self.git(product, "ls-files", "--error-unmatch", "--", relative)
            except CutError as exc:
                raise CutError(f"ADOPTION_SNAPSHOT_PATH: file is not tracked: {relative}") from exc
        if self.publisher_python is None:
            raise CutError("ADOPTION_SNAPSHOT_WHEEL: the verified candidate environment is missing")
        python = self._consumer_interpreter(self.publisher_python, product)
        with tempfile.TemporaryDirectory(prefix="consumer-state-", dir=self.work) as scratch:
            rendered = self.run(
                [python, "-I", "-B", "-c", _RUN_ADOPTION_SNAPSHOT, module],
                cwd=product,
                timeout=120,
                env=self._consumer_env(Path(scratch), python, product),
            ).stdout
        if self.git(product, "status", "--porcelain", "--untracked-files=all"):
            raise CutError("ADOPTION_SNAPSHOT_DIRTY: the snapshot module must write only to stdout")
        try:
            snapshot = json_depth.loads(rendered, max_depth=32)
        except (ValueError, RecursionError) as exc:
            raise CutError("ADOPTION_SNAPSHOT_JSON: the module must print one JSON object") from exc
        if not isinstance(snapshot, dict):
            raise CutError("ADOPTION_SNAPSHOT_JSON: the module must print one JSON object")
        (product / output).write_text(rendered, encoding="utf-8")
        self.say(f"measured adoption snapshot with lu-machinery {self.built}: {output}")
        return output

    def _adopt_manifest_text(self, product: Path) -> tuple[str, str]:
        """Compute the updated product pyproject.toml and target wheel URL for this release."""
        manifest = product / "pyproject.toml"
        from lu_machinery.orchestration.fleet_repos import repository_slugs

        release_base = f"https://github.com/{self.machinery_repo}/releases/download"
        previous = tuple(f"https://github.com/{slug}/releases/download" for slug in repository_slugs(self.machinery_repo))
        return adopt_manifest(
            manifest.read_text(encoding="utf-8"), release_base, self.version, previous_bases=previous
        )

    def _reset_product_checkout(self, product: Path) -> None:
        """Return the product scratch checkout to its cloned commit, dropping local edits and check artifacts."""
        self.git(product, "reset", "--quiet", "--hard", "HEAD")
        self.git(product, "clean", "-ffdxq")

    def _configured_snapshot_output(self, product: Path) -> str | None:
        manifest = product / "pyproject.toml"
        if not manifest.is_file():
            return None
        try:
            data = tomllib.loads(manifest.read_text(encoding="utf-8"))
            cfg = _manifest_table(_manifest_table(_manifest_table(data, "tool"), "lu-machinery"), "adoption-snapshot")
        except (CutError, ValueError, RecursionError):
            return None
        out = cfg.get("output")
        return out if isinstance(out, str) and _is_valid_adoption_output(out) else None

    def prepare_local_adoption(self, product: Path) -> tuple[str, str] | None:
        """Prepare the equivalent local adoption tree before publication: candidate snapshot and adopted manifest.

        Reuses a fingerprint-keyed cached snapshot when available and verifies byte-for-byte parity
        with any verified GitHub proof ``snapshot_sha256``. Runs on the clean product checkout before
        consumer acceptance so pre-tag checks see the same candidate snapshot and ``pyproject.toml``
        pin that ``open_adopt_pr`` later commits.
        """
        snapshot: str | None = None
        rendered: str | None = None
        expected_output = self._configured_snapshot_output(product)
        state_root = self._resolved_pre_cut_state_root() if self.reuse_pre_cut else None
        wheel = self._wheel_path
        expected_gh_snap = self._github_proof.snapshot_sha256 if self._github_proof is not None else ""
        fingerprint: str | None = None
        if expected_output is not None and state_root is not None and wheel is not None and wheel.is_file() and _SHA40.fullmatch(self.head):
            with suppress(CutError, OSError, ValueError):
                prod_head = self.git(product, "rev-parse", "HEAD")
                if _SHA40.fullmatch(prod_head):
                    fingerprint = release_proofs.snapshot_fingerprint(
                        commit_sha=self.head,
                        wheel_sha256=sha256(wheel),
                        product_commit=prod_head,
                        pyproject_sha256=sha256(product / "pyproject.toml"),
                    )
        if fingerprint is not None and expected_output is not None and state_root is not None:
            cached = release_proofs.read_snapshot_cache(
                fingerprint=fingerprint, expected_output=expected_output, state_root=state_root,
            )
            if cached is not None:
                cached_rendered, cached_sha = cached
                if not expected_gh_snap or cached_sha == expected_gh_snap:
                    target = product / expected_output
                    if (
                        not target.is_symlink()
                        and target.resolve(strict=True) == product.resolve(strict=True) / expected_output
                        and target.is_file()
                    ):
                        target.write_text(cached_rendered, encoding="utf-8")
                        snapshot, rendered = expected_output, cached_rendered
                        self.say(f"reused adoption snapshot by fingerprint {fingerprint[:12]}: {expected_output} (sha256:{cached_sha[:12]})")
        if snapshot is None:
            snapshot = self.refresh_adopt_snapshot(product)
            rendered = (product / snapshot).read_text(encoding="utf-8") if snapshot is not None else None
            if snapshot is not None and rendered is not None:
                actual_sha = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
                if expected_gh_snap and actual_sha != expected_gh_snap:
                    raise CutError(
                        f"ADOPTION_SNAPSHOT_MISMATCH: local snapshot sha256:{actual_sha[:12]} differs from "
                        f"verified GitHub proof sha256:{expected_gh_snap[:12]}"
                    )
                if fingerprint is not None and state_root is not None:
                    with suppress(OSError, ValueError):
                        release_proofs.write_snapshot_cache(
                            fingerprint=fingerprint, output=snapshot, rendered=rendered, state_root=state_root,
                        )
        self.step = "adopt manifest"
        updated, _url = self._adopt_manifest_text(product)
        (product / "pyproject.toml").write_text(updated, encoding="utf-8")
        return (snapshot, rendered) if snapshot is not None and rendered is not None else None

    def update_adopt_inputs(self, product: Path) -> None:
        """Update the product's uv pin and verify it resolves to the published wheel."""
        lock = product / "uv.lock"
        uv = self.uv or shutil.which("uv")
        if uv is None:
            raise CutError("uv is not on PATH; cannot refresh the product's uv.lock")
        updated, url = self._adopt_manifest_text(product)
        (product / "pyproject.toml").write_text(updated, encoding="utf-8")
        self.run([uv, "lock", "--upgrade-package", "lu-machinery", "--exclude-newer-package", "lu-machinery=false",
                  "--no-python-downloads", "--python", self.host_python], cwd=product, env=self.scratch_env())
        selected = [package for package in _uv_packages(lock) if package["name"] == "lu-machinery"]
        wheel = self.work / "published" / url.rsplit("/", 1)[-1]
        expected_hash = f"sha256:{sha256(wheel)}"
        if (len(selected) != 1 or selected[0].get("version") != self.version
                or selected[0].get("source") != {"url": url}
                or [(row.get("url"), row.get("hash")) for row in selected[0].get("wheels", [])]
                != [(url, expected_hash)]):
            raise CutError("product uv.lock does not pin the verified published lu-machinery wheel")

    def open_adopt_pr(
        self, product: Path, *, prepared_snapshot: tuple[str, str] | None,
    ) -> None:
        """Draft a PR adopting the verified release into the product's uv lock."""
        if prepared_snapshot is None:
            snapshot = None
            prepared_rendered: str | None = None
        else:
            snapshot, prepared_rendered = prepared_snapshot
        self.step = "adopt PR"
        branch = f"release/lu-machinery-{self.version}"
        pin_summary = "`pyproject.toml` points to the release wheel and `uv.lock` pins its verified SHA-256."
        if snapshot is not None:
            pin_summary += f" The release cut measured `{snapshot}` from the candidate wheel."
        title = f"chore(deps): adopt lu-machinery {self.version}"
        issue_line = (
            f"\nRefs {_validate_release_issue(self.product_release_issue, repo_label=self.product_repo)}\n"
            if self.product_release_issue is not None
            else ""
        )
        adopt_text = (
            f"Adopts [lu-machinery {self.version}](https://github.com/{self.machinery_repo}/releases/tag/"
            f"v{self.version}). {pin_summary}\n\n"
            "Opened as a draft by the release cut. It is marked ready once the release is promoted to Latest; "
            "it needs a green CI Gate and a review unless the release replay succeeds.\n"
            f"{issue_line}"
        )
        # Check duplicates before the branch is created or pushed: an open conflict leaves no remote residue.
        adopt_text = self._with_release_supersedes(self.product_repo, title, adopt_text)
        self.git(product, "switch", "--quiet", "-c", branch)
        if snapshot is not None and prepared_rendered is not None:
            target = product / snapshot
            if target.resolve(strict=True) != product.resolve(strict=True) / snapshot or not target.is_file():
                raise CutError(f"ADOPTION_SNAPSHOT_PATH: expected a regular file in the product checkout: {snapshot}")
            target.write_text(prepared_rendered, encoding="utf-8")
        self.update_adopt_inputs(product)
        verified = _ADOPT_VERIFIED
        files: tuple[str, ...] = ("pyproject.toml", "uv.lock")
        if snapshot is not None:
            files = (*files, snapshot)
            verified += ", candidate adoption snapshot"
        self.git(product, "add", "--", *files)
        self.git(product, *self.committer(), "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-m",
                 f"{title}\n\nX-Agent: {self.x_agent}\n{verified}")
        self.adopt_head = self.git(product, "rev-parse", "HEAD")
        self.fetch_public_main(product, self.product_remote)
        self.run(["git", "-C", product, "push", self.product_remote, f"HEAD:refs/heads/{branch}"], timeout=300)
        body = self.work / "adopt-body.md"
        body.write_text(adopt_text, encoding="utf-8")
        argv = ["pr-create", "--repo", self.product_repo, "--title",
                title, "--body-file", str(body),
                "--base", "main", "--head", branch, "--draft"]
        if self.product_milestone is not None:
            argv.extend(["--milestone", _validate_release_milestone(self.product_milestone, repo_label=self.product_repo)])
        out = self.publisher(*argv)
        self.adopt_pr = pr_number(out)
        self.say(f"opened draft adopt PR #{self.adopt_pr}")
        self._record_cut_pr_custody(
            repository=self.product_repo,
            pr_number=self.adopt_pr,
            head=self.adopt_head,
            branch=branch,
            kind="adopt",
        )

    # Acceptance

    def node_provision(self, python: Path) -> dict[str, str]:
        """docs/release.md's install-and-seal block, reusing download-only npm archive cache offline first."""
        self.step = "Node provisioning"
        env = self.scratch_env()
        prefix = self.run([python, "-I", "-c", f"{_ACPX}prepare_node_dependencies as p; print(p() or '')"],
                          env=env).stdout.strip()
        cache = self._release_cache_dir("npm-cache") if self.reuse_pre_cut else None
        persistent_cache = cache is not None
        if cache is None:
            cache = self.work / "npm-cache"
            cache.mkdir(exist_ok=True)
        if prefix:
            tools = self.run([python, "-I", "-c", f"{_ACPX}node_toolchain as t; n, m = t(); print(n); print(m)"],
                             env=env).stdout.split()
            npm_env = self.scratch_env(PATH=f"{Path(tools[0]).parent}:{env['PATH']}")
            installed_offline = False
            if persistent_cache and (cache / "_cacache").is_dir():
                offline = self.run(
                    [tools[0], tools[1], "ci", "--offline", "--ignore-scripts", "--no-audit", "--no-fund",
                     f"--prefix={prefix}", f"--cache={cache}"],
                    env=npm_env, check=False,
                )
                installed_offline = offline.returncode == 0
                if not installed_offline:
                    shutil.rmtree(Path(prefix) / "node_modules", ignore_errors=True)
            if not installed_offline:
                # main() holds the 022 umask for the whole cut, so the prefix copy above is covered too.
                self.run([tools[0], tools[1], "ci", "--ignore-scripts", "--no-audit", "--no-fund",
                          f"--prefix={prefix}", f"--cache={cache}"], env=npm_env)
            self.run([python, "-I", "-c", _NODE_SEAL, cache], env=env)
        info: dict[str, str] = json_depth.loads(self.run([python, "-I", "-c", _NODE_INFO], env=env).stdout, max_depth=512)
        info["node_version"] = self.run([info["node"], "--version"], env=env).stdout.strip()
        info["npm_version"] = self.run([info["node"], info["npm"], "--version"], env=env).stdout.strip()
        info["npm_cache"] = str(cache)
        self.say(f"Node prefix sealed and admitted: node {info['node_version']}, npm {info['npm_version']}")
        return info

    def node_refusals(self, venv: Path, info: Mapping[str, str]) -> None:
        """A removed package, an incompatible version and a tampered executable each refuse admission."""
        from concurrent.futures import ThreadPoolExecutor

        self.step = "Node refusal checks"
        venv = venv.resolve()
        prefix = Path(info["prefix"]).resolve().relative_to(venv)
        lock = json_depth.loads((venv / prefix / "package-lock.json").read_text(encoding="utf-8"), max_depth=512)
        direct = sorted(lock["packages"][""]["dependencies"])[0]
        shim = (venv / prefix / "node_modules/.bin/acpx").resolve(strict=True).relative_to(venv)

        def remove(root: Path) -> None:
            shutil.rmtree(root / prefix / "node_modules" / direct)

        def downgrade(root: Path) -> None:
            manifest = root / prefix / "node_modules" / direct / "package.json"
            data = json_depth.loads(manifest.read_text(encoding="utf-8"), max_depth=512)
            data["version"] = "0.0.0"
            manifest.write_text(json.dumps(data), encoding="utf-8")

        def tamper(root: Path) -> None:
            with (root / shim).open("ab") as handle:
                handle.write(b"\n// tampered by the release cut\n")

        check = ("from lu_machinery.agent_runtime.adapters.acpx import AcpxShadowRefusalError, "
                 "validate_node_dependencies as v\ntry:\n    v()\nexcept AcpxShadowRefusalError as exc:\n"
                 "    print('REFUSED', exc)\nelse:\n    print('ADMITTED'); raise SystemExit(1)\n")

        def _run_case(name: str, mutate: Callable[[Path], None] | None) -> None:
            copy = self.work / f"tamper-{name.replace(' ', '-')}"
            self.run(["cp", "-a", venv, copy])
            try:
                if mutate is not None:
                    mutate(copy)
                result = self.run([copy / "bin/python", "-I", "-c", check], check=False,
                                  env=self.scratch_env(npm_config_offline="true"))
                refused = result.stdout.startswith("REFUSED")
                if mutate is None and (refused or result.returncode != 1):
                    raise CutError(f"Node admission refused an unchanged copy: {result.stdout.strip()}")
                if mutate is not None and (result.returncode or not refused):
                    raise CutError(f"Node admission accepted a {name}: {result.stdout.strip()}")
            finally:
                shutil.rmtree(copy)

        cases: tuple[tuple[str, Callable[[Path], None] | None], ...] = (
            ("unchanged copy", None), ("removed package", remove),
            ("incompatible version", downgrade), ("tampered executable", tamper),
        )
        # The unmutated copy is the control: run all 4 isolated copies side by side.
        with ThreadPoolExecutor(max_workers=4) as pool:  # not-a-parameter: fixed 4 tamper-refusal cases
            for fut in [pool.submit(_run_case, name, mutate) for name, mutate in cases]:
                fut.result()
        self.say("Node admission refused a removed package, an incompatible version and a tampered executable")

    def node_isolation(self, python: Path, info: Mapping[str, str]) -> None:
        """Planted marker packages run from outside the prefix and never from inside it."""
        self.step = "Node isolation checks"
        orig_prefix, node = Path(info["prefix"]).resolve(), info["node"]
        venv = python.parent.parent.resolve()
        isolated_venv: Path | None = None
        if orig_prefix.is_relative_to(venv):
            # Copy the venv so planting ancestor markers never mutates work/accept while peer checks run.
            isolated_venv = self.work / "node-isolation-venv"
            shutil.rmtree(isolated_venv, ignore_errors=True)
            self.run(["cp", "-a", venv, isolated_venv])
            prefix = isolated_venv / orig_prefix.relative_to(venv)
        else:
            prefix = orig_prefix
        lock = json_depth.loads((prefix / "package-lock.json").read_text(encoding="utf-8"), max_depth=512)["packages"]
        names = {location.rsplit("node_modules/", 1)[-1] for location in lock if location}
        present = {location.rsplit("node_modules/", 1)[-1] for location in lock if location and (prefix / location).exists()}
        peers = {name for package in lock.values()
                 for name in (*package.get("peerDependencies", {}), *package.get("peerDependenciesMeta", {}))}
        markers = sorted(peers | (names - present))
        parent_modules, node_path = prefix.parent / "node_modules", self.work / "node-path"
        if parent_modules.exists():
            raise CutError(f"{parent_modules} already exists; the prefix's ancestors must hold no modules")
        record = self.work / "markers.log"
        for root in (parent_modules, node_path):
            for name in markers:
                package = root / name
                package.mkdir(parents=True)
                (package / "package.json").write_text(json.dumps({"name": name, "version": "0.0.0", "main": "index.js"}))
                (package / "index.js").write_text(
                    f"require('fs').appendFileSync({json.dumps(str(record))}, {json.dumps(name + chr(10))});\n")
        require_all = "for (const name of JSON.parse(process.argv[1])) require(name);"

        def ran(argv: Sequence[str | Path], cwd: Path, **extra: str) -> list[str]:
            record.write_text("")
            self.run(argv, cwd=cwd, env=self.scratch_env(**extra))
            return sorted(record.read_text().splitlines())

        try:
            # Positive controls: every marker executes when required from outside the prefix.
            if ran([node, "-e", require_all, json.dumps(markers)], prefix.parent) != markers:
                raise CutError("an ancestor node_modules marker did not run from outside the prefix")
            if ran([node, "-e", require_all, json.dumps(markers)], self.work, NODE_PATH=str(node_path)) != markers:
                raise CutError("a NODE_PATH marker did not run from outside the prefix")
            # The prefix's lazy require sites and the ACPX shim never reach a marker.
            executed = ran([node, "-e", _LAZY_CJS], prefix, DEBUG="release-cut", DEBUG_COLORS="1", FORCE_COLOR="3")
            executed += ran([node, "--input-type=module", "-e", _LAZY_ESM], prefix)
            executed += ran([prefix / "node_modules/.bin/acpx", "--version"], prefix, PATH="/usr/bin:/bin")
            if executed:
                raise CutError(f"prefix code executed planted markers: {sorted(set(executed))}")
            # react-native is the one condition that selects an absent peer; a direct run proves it.
            if "react-native-b4a" not in ran([node, "-e", "require('b4a')"], prefix,
                                             NODE_OPTIONS="--conditions=react-native", NODE_PATH=str(node_path)):
                raise CutError("the react-native-b4a positive control did not run")
        finally:
            shutil.rmtree(parent_modules, ignore_errors=True)
            shutil.rmtree(node_path, ignore_errors=True)
            if isolated_venv is not None:
                shutil.rmtree(isolated_venv, ignore_errors=True)
        self.run([python, "-I", "-c", f"{_ACPX}validate_node_dependencies as v; v()"], env=self.scratch_env())
        self.say(f"Node isolation: {len(markers)} marker(s) ran only from outside; prefix still admitted")

    def _run_steps_parallel(self, tasks: Sequence[tuple[str, Callable[[], None]]]) -> None:
        """Run independent local check callables concurrently and attribute the first failure's step."""
        from concurrent.futures import ThreadPoolExecutor

        first_failure: tuple[str, Exception] | None = None
        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:  # not-a-parameter: bounded by fixed local check tuple
            futures = [(step_name, pool.submit(fn)) for step_name, fn in tasks]
            for step_name, fut in futures:
                try:
                    fut.result()
                except (CutError, OSError, subprocess.SubprocessError, ValueError, KeyError, RuntimeError) as exc:
                    if first_failure is None:
                        first_failure = (step_name, exc)
        if first_failure is not None:
            self.step = first_failure[0]
            raise first_failure[1]

    def resources(self, python: Path) -> None:
        """Run installed-wheel import check, scratch agent deployer, and release-switch check side by side."""
        self.step = "packaged resources"
        workflow = (self.work / "src/.github/workflows/ci-gate.yml").read_text(encoding="utf-8")
        script = self.work / "import_all.py"
        script.write_text(heredoc(workflow, 'cat > "$work/import_all.py" <<\'PY\''), encoding="utf-8")
        venv = python.parent.parent

        def _check_imports() -> None:
            self.run([python, "-I", "-B", script, venv],
                     env=self.scratch_env(PATH="/usr/bin:/bin", LEARN_UKRAINIAN_PYTHON=str(python)))

        def _check_deployer() -> None:
            consumer = self.work / "agent-consumer"
            shared = consumer / "agents_extensions/shared"
            shared.mkdir(parents=True)
            self.run(["git", "init", "--quiet", consumer])
            inventory = json_depth.loads(self.run([python, "-I", "-c", _RELEASE_INVENTORY], env=self.scratch_env()).stdout, max_depth=512)
            descriptor = {"providers": ["claude", "codex", "agy"], "preserve": [], "sources": {
                "shared": {"path": "agents_extensions/shared", "required": True},
                "codex": {"path": "agents_extensions/codex", "required": True}}}
            (consumer / "agents_extensions/deployment.v1.json").write_text(json.dumps(descriptor))
            for provider, configs in inventory["required_hooks"].items():
                for requirements in configs.values():
                    data: dict = {}
                    for requirement in requirements:
                        node = data
                        for key in requirement["path"][:-1]:
                            node = node.setdefault(key, {})
                        node.setdefault(requirement["path"][-1], []).append({**requirement["group"],
                                                                             "hooks": requirement["hooks"]})
                    path = shared / "settings.json" if provider == "claude" else consumer / "agents_extensions/codex/hooks.json"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(data))
            deploy: list[str | Path] = [python, "-I", "-m", "lu_machinery.agent_deploy", "--project-root", consumer]
            binding = self.work / "agent-consumer-binding"
            binding.mkdir(mode=0o700)
            deploy_env = self._consumer_env(binding, python, consumer)
            self.run(deploy, env=deploy_env)
            self.run([*deploy, "--check"], env=deploy_env)

        def _check_switch() -> None:
            self.run([python, "-I", "-B", "-m", "lu_machinery.release_switch_check"], env=self.scratch_env())

        self._run_steps_parallel((
            ("packaged resources", _check_imports),
            ("packaged resources", _check_deployer),
            ("release switch", _check_switch),
        ))
        self.say("every module imports from the installed wheel; deployer apply and check pass on a scratch consumer")
        self.say("a release switch stops no running machinery, product or KubeDojo worker")

    def _consumer_interpreter(self, python: Path, product: Path, *, overlay: Path | None = None) -> Path:
        """Give product commands the verified candidate first and product-only dependencies after it.

        During a cut the disposable install goes to ``overlay`` when given (a new directory under
        ``work/tmp`` otherwise).
        """
        # During a release cut, keep the verified publisher venv (work/accept) completely unmutated so
        # promotion and rollback always run a pure machinery-only environment; attach the consumer .pth
        # overlay to a disposable offline install under work/tmp instead.
        same_venv = False
        if self.publisher_python is not None:
            same_venv = python.absolute() == self.publisher_python.absolute()
            if not same_venv:
                try:
                    same_venv = python.parent.parent.resolve(strict=True) == self.publisher_python.parent.parent.resolve(strict=True)
                except (OSError, RuntimeError) as exc:
                    raise CutError(f"cannot resolve candidate environment path for collection: {exc}") from exc
        if same_venv:
            tmp_dir = self.work / "tmp"
            tmp_dir.mkdir(exist_ok=True)
            overlay_venv = overlay or Path(tempfile.mkdtemp(prefix="collection-", dir=tmp_dir))
            python = self._install_venv(overlay_venv, self._consumer_lock or (self.work / "consumer.lock"), self.built)
        paths = self.run([self.host_python, "-I", "-c", _SITE_PATHS]).stdout.split()
        site = self.run([python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"]).stdout.strip()
        lines = "".join(f"import site; site.addsitedir({path!r})\n" for path in dict.fromkeys(paths))
        Path(site, "zz-release-cut-consumer.pth").write_text(lines, encoding="utf-8")
        shown = self.run([python, "-c", _SHOW_LU], cwd=product, env=self.scratch_env()).stdout.split()
        if shown[0] != self.built or not Path(shown[1]).resolve().is_relative_to(Path(site).resolve()):
            raise CutError(f"overlay resolved lu-machinery {shown}, not the candidate")
        return python

    def release_targets(self, wheel: Path) -> tuple[set[str], dict[str, bytes]]:
        """The wheel files the release range changes, and the Python sources the selection scans.

        The range is the notes' range, the last full release to the head: what adopters have not run yet.
        A changed path counts when the wheel ships it, or when the range deletes it from a package the
        wheel ships. A deleted module's last released source joins the scan, so a product test that still
        imports it is selected.
        """
        return _wheel_targets(self.work / "machinery", f"v{self.baseline}", self.head, wheel)

    def affected_product_tests(self, python: Path, product: Path, wheel: Path) -> str:
        """Run the product tests that import or read a file the release changes, before anything is published.

        Product PR CI's selection rule (`pr_affected_tests`): one import scan of the product with the candidate
        wheel's sources, so ``import lu_machinery.x`` resolves to the wheel's ``lu_machinery/x.py``. The tests
        that import a changed file themselves, or name it in a string literal, run with the candidate first in
        the product checkout, with the adoption snapshot the adopt commit carries, the PR tier's markers and no
        ``repo_wide`` scan; the checkout is then reset to its cloned commit for adoption.
        Tests reached only through a conftest or a second import edge are left to the adopt PR's product CI.
        A failing or erroring node stops the cut with its node id.
        """
        from lu_machinery.ci.junit_results import SUMMARY_ROW_CAP, parse_junit

        self.step = "product tests the release changes"
        targets, shipped = self.release_targets(wheel)
        if not targets:
            summary = f"no wheel file changed since v{self.baseline}"
            self.say(f"product tests the release changes: {summary}")
            return summary
        selected, imports, reads = _runnable_product_tests(product, targets, shipped)
        self.say(f"product tests the release changes: {len(selected)} file(s) import ({imports}) or read "
                 f"({reads}) {len(targets)} changed wheel file(s) since v{self.baseline}")
        if not selected:
            return f"no product test imports or reads the {len(targets)} changed wheel file(s)"
        fallback_note = ""
        use_github = self.product_tests_mode == "github" or (
            self.product_tests_mode == "auto"
            and release_proofs.is_github_remote(self.machinery_remote)
            and release_proofs.is_github_remote(self.product_remote)
        )
        if use_github:
            if not wheel.is_file():
                raise CutError(f"candidate wheel missing before GitHub proof: {wheel}")
            wheel_sha = sha256(wheel)
            product_head = self.git(product, "rev-parse", "HEAD")
            preferred_run_id = self.proof_run_id
            if self.reuse_pre_cut and preferred_run_id is None:
                state_dir = self._resolved_pre_cut_state_root()
                hint = (
                    release_proofs.read_pre_cut_record(
                        self.head, state_root=state_dir, max_age_s=self.proof_max_age_s,
                    )
                    if state_dir is not None and _SHA40.fullmatch(self.head)
                    else None
                )
                raw_run_id = hint.get("github_run_id") if hint is not None else None
                hint_run_id = raw_run_id if isinstance(raw_run_id, int) and not isinstance(raw_run_id, bool) and raw_run_id > 0 else None
                if (
                    hint is not None
                    and hint.get("wheel_sha256") == wheel_sha
                    and hint.get("baseline_tag") == f"v{self.baseline}"
                    and hint.get("github_status") in ("verified", "dispatched")
                    and hint_run_id is not None
                    and release_proofs.is_hinted_run_reusable(
                        repository=self.machinery_repo,
                        run_id=hint_run_id,
                        commit_sha=self.head,
                        max_age_s=self.proof_max_age_s,
                    )
                    and self._align_product_to_pre_cut(product, hint)
                ):
                    product_head = self.git(product, "rev-parse", "HEAD")
                    selected, imports, reads = _runnable_product_tests(product, targets, shipped)
                    preferred_run_id = hint_run_id
            try:
                proof = release_proofs.run_github_product_tests(
                    repository=self.machinery_repo,
                    commit_sha=self.head,
                    baseline_tag=f"v{self.baseline}",
                    product_commit=product_head,
                    wheel_sha256=wheel_sha,
                    expected_files=selected,
                    work_dir=self.work,
                    workflow_ref=self.github_workflow_ref,
                    shards=self.github_proof_shards,
                    startup_timeout_s=self.github_startup_timeout_s,
                    reuse_existing=self.reuse_pre_cut,
                    preferred_run_id=preferred_run_id,
                    max_age_s=self.proof_max_age_s,
                    say=self.say,
                )
            except release_proofs.GitHubProofFailure as exc:
                raise CutError(str(exc)) from exc
            except release_proofs.GitHubProofFallback as exc:
                if self.product_tests_mode == "github":
                    raise CutError(
                        f"product tests on GitHub unavailable ({exc}); --product-tests=github disables local fallback"
                    ) from exc
                waited = f" after {exc.waited_s:g}s" if exc.waited_s > 0 else ""
                fallback_note = (
                    f"GitHub product tests fell back to our server{waited} ({exc.reason}); "
                    "ran locally instead."
                )
                self.say(fallback_note)
                self._append_cut_log(fallback_note)
                with suppress(CutError, OSError, subprocess.SubprocessError):
                    self.alert_cto(fallback_note, f"release-cut-{self.head or 'nohead'}-github-fallback")
            else:
                self._github_proof = proof
                summary = proof.summary()
                self.say(f"product tests the release changes: {summary}")
                return summary
        if _needs_product_history(product, selected):
            self.say("selected product tests need Git history; unshallowing the product checkout")
            # Fetch main's history without moving the checkout or its origin/main snapshot.
            self.git(product, "fetch", "--quiet", "--unshallow", "--no-tags", "--refmap=", "--",
                     "origin", "refs/heads/main", timeout=900)
        python = self._consumer_interpreter(python, product, overlay=product / ".venv")
        junit = self.work / "product-affected.xml"
        marker = _product_test_marker()
        argv: list[str | Path] = [
            python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-n", "2", "--dist=worksteal",
            "--max-worker-restart=0", "--timeout=120", "--timeout-method=thread", "-m", marker,
            "--strict-markers", f"--junitxml={junit}", *selected,
        ]
        try:
            # The tests see the checkout the adopt commit carries: the snapshot measured from the candidate.
            self.refresh_adopt_snapshot(product)
            self.step = "product tests the release changes"
            # As in product CI, the project interpreter is the checkout's .venv: no interpreter variable.
            # Two xdist workers, so two host test slots: the run queues with every other test run on the host.
            # The candidate takes them, so a release carries its own launcher fix into its own cut.
            # Slot wait uses its own bounded budget with backoff; the 1,800 s timeout governs pytest execution only.
            result = self._sandboxed(argv, cwd=product, env=self.scratch_env(
                LU_PRODUCT_ROOT=str(product), LEARN_UKRAINIAN_PRIMARY_REPO_ROOT=str(product),
            ), timeout=self.product_test_exec_timeout_s, slots=(2, python))
        except subprocess.TimeoutExpired as exc:
            raise CutError(
                f"product tests the release changes did not finish within the {exc.timeout:g} s "
                "execution timeout; see cut.log"
            ) from exc
        finally:
            # Subsequent checks and adoption start from product main as cloned: drop whatever the tests left.
            self._reset_product_checkout(product)
        cases = parse_junit([junit]) if junit.is_file() else []
        failed = [case.node_id for case in cases if case.outcome in {"failed", "error"}]
        if failed:
            more = f"; {len(failed) - SUMMARY_ROW_CAP} more in {junit}" if len(failed) > SUMMARY_ROW_CAP else ""
            raise CutError(f"{len(failed)} product test node(s) the release changes failed with the candidate: "
                           + ", ".join(failed[:SUMMARY_ROW_CAP]) + more)
        # No report, no case or a non-zero exit is no proof: crashed workers end in "no tests ran" (exit 5).
        if result.returncode or not cases:
            failure = ("product runtime sandbox could not start" if result.stderr.startswith("bwrap:")
                       else "product tests the release changes failed")
            raise CutError(f"{failure} (exit {result.returncode}, {len(cases)} case(s) reported, no failing node); "
                           "see cut.log")
        summary = f"{len(selected)} file(s), {len(cases)} case(s) passed with the candidate"
        if fallback_note:
            summary = f"{summary} ({fallback_note})"
        self.say(f"product tests the release changes: {summary}")
        return summary

    def _sandboxed(
        self,
        argv: Sequence[str | Path],
        *,
        cwd: Path,
        env: Mapping[str, str],
        timeout: int | float,
        slots: tuple[int, Path] | None = None,
        slot_wait_timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run one product command under bubblewrap with product CI's view of the machine.

        The host is read-only, the work directory writable and the host binding hidden. The sandbox keeps
        bubblewrap's own root, which the caller owns, binds each top-level host entry into it read-only, and
        gives ``/tmp`` (``TMPDIR``) and ``/dev/shm`` private memory, as a CI runner's user owns its temp. A
        bound host ``/`` would show as the overflow user in the user namespace: the product's pytest scratch
        then trusts no ``TMPDIR`` and falls back to ``/dev/shm``, which path redaction rightly does not know.
        The work directory is bound last, so a work directory under ``/tmp`` stays reachable. A private
        network namespace and user runtime directory keep the host's loopback services (the Monitor) and its
        user sockets (agents, session bus) out, as on a runner; gpg puts its agent socket in that directory.
        With ``slots`` (a count and the interpreter that runs the launcher), the command first waits for that
        many host test slots (``test_slots run``), taken outside the sandbox, where the pool is writable, and held
        by the sandbox process until it exits. The holder marker stays outside: inside, the pool is read-only, so
        a test run could not join the hold. Slot wait uses its own bounded wait budget and exponential backoff,
        separate from ``timeout`` which bounds only post-acquisition command execution inside the sandbox.
        """
        bwrap = shutil.which("bwrap")
        if bwrap is None:
            raise CutError("product runtime sandbox requires bubblewrap")
        boundary: list[str | Path] = [Path(bwrap).absolute(), "--die-with-parent", "--unshare-net", "--unshare-pid"]
        with os.scandir("/") as entries:
            for entry in sorted(entries, key=lambda entry: entry.name):
                if entry.name in {"dev", "proc", "tmp"}:
                    continue
                if entry.is_symlink():
                    boundary += ["--symlink", os.readlink(entry.path), entry.path]
                else:
                    boundary += ["--ro-bind", entry.path, entry.path]
        boundary += [
            "--proc", "/proc",
            "--dev", "/dev", "--remount-ro", "/dev", "--perms", "0700", "--tmpfs", "/dev/shm",
            "--perms", "0700", "--tmpfs", "/tmp", "--bind", self.work, self.work,
        ]
        runtime = Path("/run/user", str(os.getuid()))
        if runtime.is_dir():
            boundary += ["--perms", "0700", "--tmpfs", runtime]
        default_context_dir = host_context.DEFAULT_PATH.parent
        if default_context_dir.exists():
            boundary += ["--tmpfs", default_context_dir, "--remount-ro", default_context_dir]
        if slots is None:
            return self.run([*boundary, "--", *argv], cwd=cwd, env={**env, "TMPDIR": "/tmp"},
                            timeout=timeout, check=False, kill_group=True)

        slot_count, slot_python = slots
        wait_s = _resolve_slot_wait_timeout(env, explicit=slot_wait_timeout, cut_override=self.slot_wait_timeout_s)
        max_attempts = max(1, int(self.slot_wait_max_attempts))
        slot_env = {**env, "TMPDIR": "/tmp"}
        for key in _SLOT_ENV_PASSTHROUGH:
            if key not in slot_env and key in os.environ:
                slot_env[key] = os.environ[key]
        slot_env[test_slots.WAIT_ENV] = f"{wait_s:g}"
        slot_env.setdefault(test_slots.TASK_ENV, f"release-cut-{self.version}" if self.version else "release-cut")
        slot_env["_LU_RELEASE_CUT_KILL_PGRP"] = "1"
        boundary[2:2] = [
            "--unsetenv", test_slots.HOLDER_ENV,
            "--unsetenv", test_slots.SESSION_ENV,
            "--unsetenv", test_slots.TASK_ENV,
            "--unsetenv", "_LU_RELEASE_CUT_KILL_PGRP",
        ]
        lease: list[str | Path] = [
            slot_python, "-I", "-m", "lu_machinery.common.test_slots", "run", "--slots", str(slot_count), "--",
        ]
        exec_timeout_s = float(timeout)
        outer_timeout = max(1.0, wait_s + exec_timeout_s + _EXEC_TIMEOUT_GRACE_S)
        wait_started = time.monotonic()
        queue_chunks: list[str] = []

        # Run the execution-timeout supervisor outside bubblewrap and report start/timeout over an anonymous
        # pipe FD closed in the sandbox child (close_fds=True): zero filesystem markers, zero parent-dir writes.
        for attempt in range(1, max_attempts + 1):
            read_fd, write_fd = os.pipe()
            write_closed = False
            try:
                command: list[str | Path] = [
                    *lease,
                    slot_python, "-I", "-c", _RUN_TIMED_COMMAND, f"{exec_timeout_s:g}", str(write_fd),
                    *boundary, "--", *argv,
                ]
                try:
                    result = self.run(
                        command, cwd=cwd, env=slot_env, timeout=outer_timeout, check=False,
                        kill_group=True, pass_fds=(write_fd,),
                    )
                except subprocess.TimeoutExpired as exc:
                    os.close(write_fd)
                    write_closed = True
                    state = _read_supervisor_pipe(read_fd)
                    stderr_text = _decode_output(exc.stderr)
                    captured = (_decode_output(exc.stdout) + stderr_text).strip()
                    if captured:
                        queue_chunks.append(captured)
                    if state is None and _launcher_confirmed_slot_wait(stderr_text):
                        deferred = _build_slot_deferred_result(
                            step=self.step,
                            reason="wait_timeout",
                            attempts=attempt,
                            slot_wait_timeout_s=wait_s,
                            total_waited_s=round(time.monotonic() - wait_started, 3),
                            status=test_slots.status(environ=slot_env),
                            queue_output="\n".join(queue_chunks)[-_SLOT_QUEUE_OUTPUT_LIMIT:],
                        )
                        self._record_slot_deferred(deferred)
                        raise CutDeferredError(
                            f"{self.step} deferred after {attempt} slot-wait attempt(s) "
                            f"({deferred.total_waited_s:g}s waited; outer wait timeout); "
                            f"blocking holder(s): {deferred.holder_summary()}; see cut.log",
                            deferred=deferred,
                        ) from exc
                    raise
                os.close(write_fd)
                write_closed = True
                state = _read_supervisor_pipe(read_fd)
            finally:
                if not write_closed:
                    with suppress(OSError):
                        os.close(write_fd)
                with suppress(OSError):
                    os.close(read_fd)

            if state is not None and state.get("timed_out") is True:
                # Exception constructor only; reports post-acquisition execution timeout without spawning a process.
                raise subprocess.TimeoutExpired(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                    cmd=[str(part) for part in command],
                    timeout=exec_timeout_s,
                    output=result.stdout,
                    stderr=result.stderr,
                )
            if result.returncode == test_slots.EXIT_REFUSED and state is None:
                refusal_reason = _parse_slot_refusal(result.stderr)
                captured = (result.stdout + result.stderr).strip()
                if captured:
                    queue_chunks.append(captured)
                # Only a typed wait_timeout refusal is retryable queue contention; pool/config errors fail fast.
                if refusal_reason != "wait_timeout":
                    label = refusal_reason or "unreadable_refusal"
                    raise CutError(f"{self.step}: test_slots refused ({label}); see cut.log")
                deferred = _build_slot_deferred_result(
                    step=self.step,
                    reason="wait_timeout",
                    attempts=attempt,
                    slot_wait_timeout_s=wait_s,
                    total_waited_s=round(time.monotonic() - wait_started, 3),
                    status=test_slots.status(environ=slot_env),
                    queue_output="\n".join(queue_chunks)[-_SLOT_QUEUE_OUTPUT_LIMIT:],
                )
                if attempt < max_attempts:
                    delay = _slot_backoff_delay(
                        attempt, base_s=self.slot_wait_backoff_base_s, cap_s=self.slot_wait_backoff_cap_s,
                    )
                    self.say(
                        f"{self.step}: slot acquisition deferred on attempt {attempt}/{max_attempts} "
                        f"(wait_timeout; blocking holder(s): {deferred.holder_summary()}); retrying in {delay:g}s"
                    )
                    self._append_cut_log(
                        "release-cut slot-wait retry: "
                        + json.dumps(
                            {"attempt": attempt, "max_attempts": max_attempts, "backoff_s": delay, **deferred.to_dict()},
                            sort_keys=True,
                        )
                    )
                    if delay > 0:
                        self._sleep(delay)
                    continue
                self._record_slot_deferred(deferred)
                raise CutDeferredError(
                    f"{self.step} deferred after {attempt}/{max_attempts} slot-wait attempt(s) "
                    f"({deferred.total_waited_s:g}s waited, wait_timeout); "
                    f"blocking holder(s): {deferred.holder_summary()}; see cut.log",
                    deferred=deferred,
                )
            return result
        raise AssertionError("unreachable")  # pragma: no cover

    def consumer_collection(
        self, python: Path, product: Path, *, node_tools: tuple[str, str] | None = None,
    ) -> str:
        """Collect product tests and, during a cut, exercise the product with the same candidate overlay."""
        self.step = "consumer test collection"
        python = self._consumer_interpreter(python, product)
        with tempfile.TemporaryDirectory(prefix="consumer-state-", dir=self.work) as scratch:
            result = self.run(
                [python, "-m", "pytest", "--collect-only", "-q", "tests"],
                cwd=product, timeout=1800, env=self._consumer_env(Path(scratch), python, product), check=False,
            )
        summary = (result.stdout.strip().splitlines() or ["no output"])[-1]
        if result.returncode:
            raise CutError(f"product test collection failed (exit {result.returncode}): {summary}")
        self.say(f"product collection at {self.git(product, 'rev-parse', 'HEAD')[:12]}: {summary}")
        if node_tools is not None:
            self.consumer_checks(python, product, node_tools)
        return summary

    def consumer_checks(
        self, python: Path, product: Path, node_tools: tuple[str, str],
    ) -> None:
        """Run the installed-wheel CI test selection and the product's deployment entry point."""
        from lu_machinery.ci import junit_results
        from lu_machinery.ci.data_tier import CHILD_SCRATCH_ROOT

        self.step = "product key tests"
        pin = self.work / "src/.github/product-consumer.pin"
        tests = _read_product_consumer_tests(pin)
        junit = self.work / "product-key-tests.xml"
        # Product CI starts without a state binding. The collection binding would
        # hide a candidate that needs a state root before the test fixtures set one.
        env = self.scratch_env(
            # Pytest creates its own host binding under scratch before fixtures run.
            LU_SCRATCH_ROOT=str(CHILD_SCRATCH_ROOT),
            LU_PRODUCT_ROOT=str(product),
            LEARN_UKRAINIAN_PRIMARY_REPO_ROOT=str(product),
            LEARN_UKRAINIAN_PYTHON=str(python),
        )
        node, npm = node_tools
        commands: tuple[tuple[str, list[str | Path]], ...] = (
            ("product key tests", [python, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--maxfail=1",
                                   f"--junitxml={junit}", *tests]),
            ("Verify Agent Deployment",
             [node, npm, "run", "--silent", "--if-present=false", "--script-shell=/bin/sh", "agents:deploy"]),
        )
        with tempfile.TemporaryDirectory(prefix="consumer-state-", dir=self.work) as scratch:
            for name, argv in commands:
                self.step = name
                command_env = env
                if name == "product key tests":
                    junit.unlink(missing_ok=True)
                elif name == "Verify Agent Deployment":
                    # The product launcher resolves its interpreter through an explicit binding.
                    command_env = self._consumer_env(Path(scratch), python, product)
                    command_env.update(
                        LU_PYTHON=str(python),
                        PATH=f"{python.parent}:{Path(node).parent}:{command_env['PATH']}",
                        npm_config_offline="true",
                        npm_config_cache=str(
                            (self._release_cache_dir("npm-cache") if self.reuse_pre_cut else None)
                            or (self.work / "npm-cache")
                        ),
                    )
                result = self._sandboxed(argv, cwd=product, env=command_env, timeout=300)
                if name == "product key tests":
                    try:
                        cases = junit_results.parse_junit([junit]) if junit.is_file() else []
                    except (junit_results.ElementTree.ParseError, ValueError) as exc:
                        failure = ("product runtime sandbox could not start"
                                   if result.stderr.startswith("bwrap:") else f"{name} failed")
                        raise CutError(
                            f"{failure} (exit {result.returncode}, unreadable JUnit report: {exc}); see cut.log"
                        ) from exc
                    failed = [case.node_id for case in cases if case.outcome in {"failed", "error"}]
                    if failed:
                        more = (
                            f"; {len(failed) - junit_results.SUMMARY_ROW_CAP} more in {junit}"
                            if len(failed) > junit_results.SUMMARY_ROW_CAP
                            else ""
                        )
                        raise CutError(
                            f"{len(failed)} product key test node(s) failed with the candidate: "
                            + ", ".join(failed[:junit_results.SUMMARY_ROW_CAP]) + more
                        )
                    passed_files = {
                        case.node_id.split("::", 1)[0]
                        for case in cases
                        if case.outcome == "passed"
                    }
                    unpassed = [path for path in tests if path not in passed_files]
                    if result.returncode or not cases:
                        failure = ("product runtime sandbox could not start"
                                   if result.stderr.startswith("bwrap:") else f"{name} failed")
                        raise CutError(
                            f"{failure} (exit {result.returncode}, {len(cases)} case(s) reported, no failing node); "
                            "see cut.log"
                        )
                    if unpassed:
                        raise CutError(
                            "product key tests reported no passing case for pinned guard file(s): "
                            + ", ".join(unpassed)
                            + f" ({len(cases)} case(s) reported); see cut.log"
                        )
                    # A skipped invariant node is not proven even when a sibling in its file passed. Skips can
                    # legitimately depend on the installed wheel, so name each one instead of refusing it.
                    skipped = [case.node_id for case in cases if case.outcome == "skipped"]
                    self.key_tests = f"{len(cases) - len(skipped)} case(s) passed, {len(skipped)} skipped"
                    if skipped:
                        # stdout is not kept; the archived cut.log is the durable record of every skipped node.
                        line = f"{name} skipped node(s) with the candidate: " + ", ".join(skipped)
                        self.say(line)
                        self._append_cut_log(line)
                        cap = junit_results.SUMMARY_ROW_CAP
                        more = f"; {len(skipped) - cap} more in cut.log" if len(skipped) > cap else ""
                        self.key_tests += ": " + ", ".join(f"`{node}`" for node in skipped[:cap]) + more
                    self.say(f"{name} passed with the candidate wheel ({self.key_tests})")
                    continue
                if result.returncode:
                    failure = "product runtime sandbox could not start" if result.stderr.startswith("bwrap:") else f"{name} failed"
                    raise CutError(f"{failure} (exit {result.returncode}); see cut.log")
                self.say(f"{name} passed with the candidate wheel")

    def _resolved_pre_cut_state_root(self) -> Path | None:
        if self.pre_cut_state_root is not None:
            return self.pre_cut_state_root
        from lu_machinery.common.repo_root import StateRootError, configured_state_root

        try:
            return configured_state_root()
        except (StateRootError, OSError, ValueError):
            return None

    def _align_product_to_pre_cut(self, product: Path, hint: Mapping[str, object]) -> bool:
        """Align ``product`` to the pre-cut proven commit if it is a recent first-parent main ancestor."""
        proven = hint.get("product_commit")
        if not isinstance(proven, str) or not _SHA40.fullmatch(proven):
            return False
        current = self.git(product, "rev-parse", "HEAD")
        if current == proven:
            return True
        try:
            self.git(product, "fetch", "--quiet", "--depth", "50", "--no-tags", "origin", "main", timeout=120)  # not-a-parameter: bounded git fetch timeout
            first_parents = self.git(product, "rev-list", "--first-parent", "HEAD").splitlines()
            if proven not in first_parents:
                return False
            changed_locks = self.git(product, "diff", "--name-only", f"{proven}..{current}", "--", "pyproject.toml", "uv.lock")
            if changed_locks.strip():
                self.say(
                    f"pre-cut product commit {proven[:12]} skipped: pyproject.toml/uv.lock changed on product main"
                )
                return False
            self.git(product, "checkout", "--quiet", "--detach", proven)
            if self.git(product, "rev-parse", "HEAD") != proven:
                return False
        except CutError:
            return False
        self.say(f"product checkout aligned to verified pre-cut commit {proven[:12]}")
        return True

    def _canary_receipt_lines_if_fresh(
        self,
        *,
        max_age_s: float | None = None,
        now: dt.datetime | None = None,
    ) -> list[str] | None:
        """Read verified route receipts for ``self.head`` and verify every backing task is fresh."""
        from lu_machinery.dispatcher import store as task_store
        from lu_machinery.review import contract_canary

        if not _SHA40.fullmatch(self.head):
            return None
        bound_s = self.proof_max_age_s if max_age_s is None else float(max_age_s)
        ref_now = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC)
        state_root = self._resolved_pre_cut_state_root()
        try:
            routes = contract_canary.required_routes()
            root_dir = contract_canary.receipt_root(state_root)
        except (contract_canary.CanaryError, OSError, ValueError, KeyError, RuntimeError):
            return None
        lines: list[str] = []
        for route in routes:
            receipt_file = root_dir / self.head / f"{route}.json"
            try:
                receipt = json_depth.loads(receipt_file.read_text(encoding="utf-8"), max_depth=128)  # not-a-parameter: flat canary receipt JSON depth guard
            except (OSError, ValueError):
                return None
            if not isinstance(receipt, dict) or receipt.get("head") != self.head or receipt.get("route") != route:
                return None
            task_id = receipt.get("task_id")
            if not isinstance(task_id, str) or not task_id:
                return None
            try:
                task = task_store.read(task_id)
            except (OSError, ValueError, KeyError, RuntimeError):
                return None
            if not isinstance(task, Mapping):
                return None
            ts_raw = (
                task.get("finished_at")
                or task.get("completed_at")
                or task.get("updated_at")
                or task.get("started_at")
            )
            recorded_at = release_proofs._parse_iso_utc(ts_raw)
            if recorded_at is None:
                try:
                    recorded_at = dt.datetime.fromtimestamp(receipt_file.stat().st_mtime, tz=dt.UTC)
                except OSError:
                    return None
            age_s = (ref_now - recorded_at).total_seconds()
            if age_s > bound_s or age_s < -release_proofs._DISPATCH_CLOCK_SKEW_S:
                return None
            lines.append(f"{route}: PASS (pre-cut {task_id})")
        return lines

    def _pre_cut_canary_ready(self) -> bool:
        """Advisory preflight check: whether existing canary receipts already pass verification for ``self.head``."""
        from lu_machinery.review import contract_canary

        if not _SHA40.fullmatch(self.head):
            return False
        state_root = self._resolved_pre_cut_state_root()
        try:
            detail = contract_canary.refusal(
                ["lu_machinery/review/contract_canary.py"], self.head, root=state_root,
            )
        except (contract_canary.CanaryError, OSError, ValueError, KeyError, RuntimeError):
            return False
        if detail is not None:
            return False
        return self._canary_receipt_lines_if_fresh() is not None

    def verify_pre_cut_canary(
        self,
        python: Path,
        *,
        max_age_s: float | None = None,
        now: dt.datetime | None = None,
    ) -> list[str] | None:
        """Verify pre-cut canary receipts using the installed candidate wheel's own gate and catalog."""
        if not _SHA40.fullmatch(self.head) or not python.is_file():
            return None
        from lu_machinery.review.contract_canary import canary_environment

        env = self.env()
        child_env = canary_environment(env) or env
        result = self.run(
            [
                python, "-I", "-B", "-m", "lu_machinery.review.contract_canary",
                "check", "--head", self.head, "lu_machinery/review/contract_canary.py",
            ],
            env=child_env,
            timeout=60,  # not-a-parameter: bounded local candidate gate check timeout
            check=False,
        )
        if result.returncode != 0 or result.stdout.strip() != "ok":
            return None
        return self._canary_receipt_lines_if_fresh(max_age_s=max_age_s, now=now)

    def _verified_github_consumer_acceptance(
        self,
        product: Path,
        wheel: Path,
        prepared_snapshot: tuple[str, str] | None,
    ) -> release_proofs.ConsumerAcceptanceProof | None:
        """Return verified GitHub consumer acceptance only when every binding (head, wheel, product, snapshot) matches."""
        proof = self._github_proof
        if not self.reuse_pre_cut or proof is None or proof.consumer_acceptance is None or not wheel.is_file():
            return None
        ca = proof.consumer_acceptance
        if ca.commit_sha != self.head or ca.wheel_sha256 != sha256(wheel):
            return None
        try:
            product_head = self.git(product, "rev-parse", "HEAD")
        except CutError:
            return None
        if ca.product_commit != product_head:
            return None
        local_snap = (
            hashlib.sha256(prepared_snapshot[1].encode("utf-8")).hexdigest()
            if prepared_snapshot is not None
            else ""
        )
        if local_snap != ca.snapshot_sha256:
            return None
        return ca

    def _run_local_acceptance_parallel(self, python: Path, info: Mapping[str, str]) -> None:
        """Run Node refusals, Node isolation, and packaged-resource/switch checks side by side."""
        self._run_steps_parallel((
            ("Node refusal checks", lambda: self.node_refusals(python.parent.parent, info)),
            ("Node isolation checks", lambda: self.node_isolation(python, info)),
            ("packaged resources", lambda: self.resources(python)),
        ))

    def contract_canary(self) -> subprocess.CompletedProcess[str]:
        """The candidate's canary orchestration and sealed candidate receipt gate."""
        from lu_machinery.orchestration.dispatch_admission import load_thresholds
        from lu_machinery.review.contract_canary import canary_environment

        argv: list[str | Path] = [self.host_python, "-m", "lu_machinery.review.contract_canary", "run", "--repo",
                "machinery", "--head", self.head]
        env = self.env(PYTHONPATH=str(self.work / "src"))
        child_env = canary_environment(env) or env
        # The canary may wait up to the release hold window (DISPATCH_RELEASE_HOLD_S) for admission before its
        # routes' run, settlement and cleanup, which the earlier 2400 s allowance still covers (#2132). Read the
        # hold window using the canary child's environment and its deployment env file so the outer timeout
        # matches the child's live load_thresholds() call.
        timeout = _CANARY_ALLOWANCE_S + math.ceil(load_thresholds(child_env, include_env_file=True).release_hold_s)
        return self.run([*argv, "--dry-run"] if self.dry_run else argv, timeout=timeout, check=False,
                        env=child_env)

    # Promotion and post-release

    def remove_rebuildable_scratch(self) -> None:
        """After success, retain evidence and remove only the named scratch entries."""
        self.step = "remove rebuildable scratch"
        root = self.work.resolve(strict=True)
        paths = [root / name for name in ("accept", "product", "npm-cache", "build-venv", "agent-consumer",
                                          "src", "src.tar", "home", "tmp")]
        # Validate every target before deleting any of them. Never follow a target outside the cut.
        for path in paths:
            resolved = path.resolve()
            if not resolved.is_relative_to(root) or resolved == root:
                raise CutError(f"refusing scratch cleanup outside the work directory: {path}")
        for path in paths:
            if path.is_symlink() or path.is_file():
                path.unlink()
            elif path.is_dir():
                # Sealed Node trees are read-only. Restore owner access without following their symlinks.
                path.chmod(path.stat().st_mode | stat.S_IRWXU)
                for directory, children, _files in os.walk(path, followlinks=False):
                    for name in children:
                        child = Path(directory) / name
                        if not child.is_symlink():
                            child.chmod(child.stat().st_mode | stat.S_IRWXU)
                shutil.rmtree(path)
        self.say("removed rebuildable scratch; release evidence retained")

    def promote(self, notes: str) -> None:
        self.step = "promote"
        tag = f"v{self.version}"
        notes_file = self.work / "notes-release.md"
        notes_file.write_text(notes, encoding="utf-8")
        self.publisher("release-edit", "--repo", self.machinery_repo, "--tag", tag,
                       "--notes-file", str(notes_file), "--no-prerelease", "--latest")
        latest = self.probe(
            ["gh", "api", f"repos/{self.machinery_repo}/releases/latest", "--jq", ".tag_name"],
            lambda viewed: viewed.stdout.strip() if viewed.returncode == 0 else None,
        )
        if latest != tag:
            raise CutError(f"expected {tag} as the latest release; GitHub returned {latest or 'unknown'}")
        if self.adopt_pr is not None:
            self.step = "mark adopt PR ready"
            self.publisher("pr-ready", "--repo", self.product_repo, "--number", str(self.adopt_pr))
            self.say(f"{tag} is the latest release; adopt PR #{self.adopt_pr} is ready for review")
            self._dispatch_cut_pr_review(repo_spec=self.product_repo, pr_number=self.adopt_pr, kind="adopt")
        else:
            self.say(f"{tag} is the latest release; adopt PR #{self.adopt_pr} is ready for review")

    def _machinery_runtime(self) -> Path:
        """The persistent host machinery interpreter (never the ephemeral ``work/accept`` venv)."""
        return (self.runtime_python or self.host_python).absolute()

    def _record_cut_pr_custody(
        self, *, repository: str, pr_number: int, head: str, branch: str, kind: str,
        decision_owner: str = DEFAULT_REVIEW_DECISION_OWNER,
    ) -> None:
        """Record owner custody right when a cut opens a PR; log any refusal without aborting publication."""
        try:
            status = record_release_pr_custody(
                repository,
                pr_number,
                pr={
                    "number": pr_number,
                    "state": "OPEN",
                    "headRefOid": head,
                    "headRefName": branch,
                    "isCrossRepository": False,
                },
                reason=f"release-cut {kind} PR awaiting review",
                decision_owner=decision_owner,
            )
            self.say(f"{kind} PR {repository}#{pr_number} owner custody ({decision_owner}): {status}")
        except (CutError, OSError, RuntimeError, ValueError) as exc:
            self.say(f"{kind} PR {repository}#{pr_number} owner custody FAILED: {exc}")

    def _pr_head_approved(
        self, repository: str, pr_number: int, head_sha: str, *, tier: str, repo_root: Path,
    ) -> bool:
        """True when GitHub already holds a recorded exact-head APPROVE for ``head_sha``."""
        from lu_machinery.orchestration.integration_sweep import GitHubAdapter, SweepError, lookup_verdict

        try:
            adapter = GitHubAdapter(repo_root)
            login = adapter.identity()
            comments = adapter.comments(repository, pr_number)
        except (SweepError, OSError, RuntimeError, ValueError) as exc:
            raise CutError(f"RELEASE_REVIEW_VERDICT_LOOKUP_FAILED: {exc}") from None
        self._last_pr_verdict_context = (repository, pr_number, login, comments)
        verdict = lookup_verdict(
            comments, head_sha, login, low_tier=(tier == "low"), repository=repository,
        )
        return verdict.state == "APPROVED"

    def _release_review_evidence(
        self, kind: str, branch: str, title: str, changed_paths: Sequence[str],
    ) -> str:
        """Read external pin evidence here, before the reviewer loses network access."""
        from lu_machinery import release_advance

        if kind == "adopt":
            version = self.version or branch.removeprefix("release/lu-machinery-")
            if not _VERSION.fullmatch(version):
                raise CutError("RELEASE_REVIEW_EVIDENCE_REFUSED: invalid adoption version")
            repo = self.machinery_repo or _resolve_release_review_repo("machinery")[1]
            tag = f"v{version}"
            result = self.run(
                ["gh", "release", "view", tag, "--repo", repo, "--json", "tagName,isPrerelease,isDraft,assets"],
                cwd=self.primary, timeout=60,
            )
            release = json_depth.loads(result.stdout, max_depth=128)
            if (not isinstance(release, dict) or release.get("tagName") != tag or release.get("isDraft") is not False
                    or release.get("isPrerelease") is not False or not isinstance(release.get("assets"), list)):
                raise CutError(f"RELEASE_REVIEW_EVIDENCE_REFUSED: unverified release {tag}")
            wheel = release_advance._wheel_name(version)
            assets = [a for a in release["assets"] if isinstance(a, dict) and a.get("name") == wheel]
            if (len(assets) != 1 or assets[0].get("state") != "uploaded"
                    or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(assets[0].get("digest")))):
                raise CutError(f"RELEASE_REVIEW_EVIDENCE_REFUSED: missing or invalid digest for {wheel}")
            return (f"- Published wheel: `https://github.com/{repo}/releases/download/{tag}/{wheel}` "
                    f"with GitHub asset digest `{assets[0]['digest']}`.\n")
        if kind == "post-release" and ".github/product-consumer.pin" in changed_paths:
            match = re.fullmatch(r"chore\(release\): record (\d+\.\d+\.\d+) and start \d+\.\d+\.\d+", title)
            if not match:
                raise CutError("RELEASE_REVIEW_EVIDENCE_REFUSED: cannot identify release for product pin")
            product = self.product_repo or _resolve_release_review_repo("public")[1]
            sha, number = self._merged_adoption(match[1], product)
            return f"- Merged adoption PR `{product}#{number}` has merge commit `{sha}`.\n"
        return ""

    def start_release_pr_review(
        self,
        *,
        repo_spec: str,
        pr_number: int,
        kind: str | None = None,
        decision_owner: str = DEFAULT_REVIEW_DECISION_OWNER,
        review_profile: str = "infra",
        reason: str | None = None,
        ownership_path: Path | None = None,
        task_root: Path | None = None,
        resume: tuple[str, str] | None = None,
        expected_head: str | None = None,
    ) -> ReleasePrReviewOutcome:
        """Record owner custody and start one resolver-picked review of record for a ready release PR.

        Fails closed on closed, draft, fork or unreadable PRs, budget refusals, resolver failures and
        dispatch refusals. Deduplicates per immutable head (re-invocation on an unchanged head returns
        the existing run). Only an explicit dispatch can start a fresh review on a moved adoption
        head. Resume requires the original task and nonce and never starts a reviewer.
        """
        from lu_machinery.common.git_context import UnsafeBranchNameError, validate_plain_branch_name
        from lu_machinery.common.task_store_paths import tasks_dir

        if review_profile not in _RELEASE_REVIEW_PROFILES:
            raise CutError(f"RELEASE_REVIEW_PROFILE_REFUSED: unsupported review profile {review_profile!r}")
        fleet_repo, repository, repo_root = _resolve_release_review_repo(repo_spec)
        resolved_kind = kind or _default_release_pr_kind(fleet_repo)
        if resolved_kind not in RELEASE_PR_KINDS:
            raise CutError(f"RELEASE_REVIEW_KIND_REFUSED: unsupported release PR kind {resolved_kind!r}")
        if resume is not None and (resolved_kind != "adopt" or fleet_repo != "public"):
            raise CutError("RELEASE_REVIEW_RESUME_REFUSED: expected a product adoption PR")
        custody_reason = (reason or f"release-cut {resolved_kind} PR awaiting review").strip()

        raw_pr = self.run(
            [
                "gh", "pr", "view", str(pr_number), "--repo", repository, "--json",
                "number,state,isDraft,headRefName,headRefOid,baseRefName,baseRefOid,title,url,isCrossRepository",
            ],
            cwd=self.primary,
            timeout=120,
        ).stdout
        try:
            pr = json_depth.loads(raw_pr, max_depth=512)
        except ValueError as exc:
            raise CutError(f"RELEASE_REVIEW_PR_UNREADABLE: invalid PR JSON for {repository}#{pr_number}: {exc}") from None
        if not isinstance(pr, dict):
            raise CutError(f"RELEASE_REVIEW_PR_UNREADABLE: PR payload for {repository}#{pr_number} is not an object")
        if pr.get("state") != "OPEN":
            raise CutError(f"RELEASE_REVIEW_PR_NOT_OPEN: PR {repository}#{pr_number} is {pr.get('state')!r}")
        if pr.get("isCrossRepository") is not False:
            raise CutError(f"RELEASE_REVIEW_FORK_REFUSED: PR {repository}#{pr_number} is cross-repository or unknown")
        if pr.get("isDraft") is not False:
            raise CutError(
                f"RELEASE_REVIEW_DRAFT_REFUSED: PR {repository}#{pr_number} is still a draft; mark it ready first"
            )
        head_sha = str(pr.get("headRefOid") or "").strip().lower()
        base_ref_oid = str(pr.get("baseRefOid") or "").strip().lower()
        raw_branch = str(pr.get("headRefName") or "").strip()
        raw_base_branch = str(pr.get("baseRefName") or "").strip()
        title = str(pr.get("title") or f"PR #{pr_number}").strip()
        if not _SHA40.fullmatch(head_sha):
            raise CutError(f"RELEASE_REVIEW_HEAD_UNREADABLE: PR {repository}#{pr_number} has invalid head SHA")
        if pr.get("number") != pr_number or type(pr.get("number")) is not int:
            raise CutError("RELEASE_REVIEW_PR_UNREADABLE: unexpected PR number")
        if expected_head is not None and head_sha != expected_head:
            raise CutError("RELEASE_REVIEW_HEAD_MOVED: PR no longer points at the requested head")
        if resolved_kind == "adopt" and self.adopt_head and head_sha != self.adopt_head:
            raise CutError("RELEASE_REVIEW_HEAD_MOVED: PR no longer points at the adoption commit")
        if not raw_branch or not raw_base_branch:
            raise CutError(f"RELEASE_REVIEW_PR_UNREADABLE: PR {repository}#{pr_number} missing branch metadata")
        try:
            branch = validate_plain_branch_name(raw_branch, repo_root=repo_root)
            base_branch = validate_plain_branch_name(raw_base_branch, repo_root=repo_root)
        except UnsafeBranchNameError as exc:
            raise CutError(f"RELEASE_REVIEW_BRANCH_REFUSED: {exc}") from None

        custody_status = record_release_pr_custody(
            repository,
            pr_number,
            pr=pr,
            reason=custody_reason,
            decision_owner=decision_owner,
            ownership_path=ownership_path,
        )

        runtime_py = self._machinery_runtime()
        tiers_argv, tiers_env = self._module_invocation(
            "lu_machinery.review.tiers", "--repository", repository, "--pr", str(pr_number),
        )
        tiers_out = self.run(
            tiers_argv,
            cwd=self.primary,
            env=tiers_env,
            timeout=120,
        ).stdout
        try:
            tier_data = json_depth.loads(tiers_out, max_depth=128)
        except ValueError as exc:
            raise CutError(f"RELEASE_REVIEW_TIER_REFUSED: invalid tiers JSON: {exc}") from None
        if not isinstance(tier_data, dict):
            raise CutError("RELEASE_REVIEW_TIER_REFUSED: tiers output must be a JSON object")
        tier = str(tier_data.get("tier") or "").strip()
        risk = _opt_str(tier_data.get("risk"))
        if tier == "trivial":
            if resume is not None:
                raise CutError("RELEASE_REVIEW_RESUME_REFUSED: trivial PR has no required review")
            return ReleasePrReviewOutcome(
                repository=repository, fleet_repo=fleet_repo, pr=pr_number, kind=resolved_kind,
                branch=branch, head=head_sha, base=base_branch, tier=tier, risk=None,
                review_profile=review_profile, decision_owner=decision_owner,
                custody_status=custody_status, review_status="trivial_skipped",
            )
        if tier == "ukrainian-content" or risk is None or risk not in _RISK_ORDER:
            raise CutError(
                f"RELEASE_REVIEW_TIER_REFUSED: unsupported tier/risk ({tier!r}/{risk!r}) for {repository}#{pr_number}"
            )

        self._last_pr_verdict_context = None
        if self._pr_head_approved(repository, pr_number, head_sha, tier=tier, repo_root=repo_root) and resume is None:
            return ReleasePrReviewOutcome(
                repository=repository, fleet_repo=fleet_repo, pr=pr_number, kind=resolved_kind,
                branch=branch, head=head_sha, base=base_branch, tier=tier, risk=risk,
                review_profile=review_profile, decision_owner=decision_owner,
                custody_status=custody_status, review_status="already_approved",
            )
        verdict_comments: Sequence[Mapping[str, object]] = ()
        verdict_login: str | None = None
        if (
            self._last_pr_verdict_context is not None
            and self._last_pr_verdict_context[:2] == (repository, pr_number)
        ):
            _, _, verdict_login, verdict_comments = self._last_pr_verdict_context

        try:
            resolved_task_root = task_root or tasks_dir()
        except (OSError, RuntimeError, ValueError) as exc:
            raise CutError(f"RELEASE_REVIEW_STATE_REFUSED: {exc}") from None
        x_agent_model = (
            _resolve_x_agent_model(self.x_agent, repository=repository, task_root=resolved_task_root)
            if self.x_agent
            else None
        )
        existing, prior_attempts = _existing_head_review(
            resolved_task_root,
            repository=repository,
            pr_number=pr_number,
            branch=branch,
            head=head_sha,
            review_profile=review_profile,
            risk=risk,
            tier=tier,
            author_model=x_agent_model,
            comments=verdict_comments,
            login=verdict_login,
        )
        if resume is not None and (existing is None or existing[1:3] != resume):
            raise CutError("RELEASE_REVIEW_RESUME_REFUSED: no matching recordable task and nonce at this head")
        if resolved_kind == "adopt" and self.adopt_head and prior_attempts and existing is None:
            raise CutError("RELEASE_REVIEW_RETRY_REQUIRED: inspect prior adoption attempts before dispatch-review")
        if existing is not None:
            status, existing_task, existing_nonce, existing_agent, existing_model, existing_family = existing
            existing_outcome = ReleasePrReviewOutcome(
                repository=repository, fleet_repo=fleet_repo, pr=pr_number, kind=resolved_kind,
                branch=branch, head=head_sha, base=base_branch, tier=tier, risk=risk,
                review_profile=review_profile, decision_owner=decision_owner,
                custody_status=custody_status, review_status=status,
                task_id=existing_task, run_nonce=existing_nonce,
                reviewer_agent=existing_agent, reviewer_model=existing_model,
                reviewer_family=existing_family,
            )
            if not self.x_agent:
                return existing_outcome
            local_base = _local_merge_base(repo_root, base_ref_oid, head_sha)
            if local_base is not None:
                _resolve_pr_author_model(
                    x_agent=self.x_agent,
                    repository=repository,
                    repo_root=repo_root,
                    base_branch=base_branch,
                    base_sha=local_base,
                    head_sha=head_sha,
                    task_root=resolved_task_root,
                )
                return existing_outcome
        else:
            existing_outcome = None

        review_dir = self.work / "release-reviews"
        review_dir.mkdir(parents=True, exist_ok=True)
        attempt = prior_attempts + 1
        task_id = _release_review_task_id(fleet_repo, pr_number, head_sha, attempt=attempt)
        while (resolved_task_root / f"{task_id}.json").exists():
            attempt += 1
            task_id = _release_review_task_id(fleet_repo, pr_number, head_sha, attempt=attempt)
        state_file = review_dir / f"{task_id}.closeout.json"
        if state_file.exists():
            state_file.unlink()

        target_argv, target_env = self._module_invocation(
            "lu_machinery.review.closeout_cli", "--state-file", state_file,
            "target", "--mode", "pr", "--pr", str(pr_number), "--repo", fleet_repo, "--repo-root", repo_root,
        )
        target_proc = self.run(
            target_argv,
            cwd=self.primary,
            env=target_env,
            timeout=180,
            check=False,
        )
        if target_proc.returncode:
            lines = (target_proc.stderr or target_proc.stdout).strip().splitlines()
            detail = lines[-1] if lines else f"closeout target exited {target_proc.returncode}"
            raise CutError(f"RELEASE_REVIEW_TARGET_REFUSED: {detail}")
        try:
            target_data = json_depth.loads(target_proc.stdout, max_depth=256)
        except ValueError as exc:
            raise CutError(f"RELEASE_REVIEW_TARGET_REFUSED: invalid target JSON: {exc}") from None
        if not isinstance(target_data, dict):
            raise CutError("RELEASE_REVIEW_TARGET_REFUSED: target output must be a JSON object")
        target_head = str(target_data.get("head_sha") or "").strip().lower()
        base_sha = str(target_data.get("base_sha") or "").strip().lower()
        if target_head != head_sha:
            raise CutError(
                f"RELEASE_REVIEW_HEAD_MOVED: PR {repository}#{pr_number} moved from {head_sha[:12]} to {target_head[:12]}"
            )
        if not _SHA40.fullmatch(base_sha):
            raise CutError(f"RELEASE_REVIEW_TARGET_REFUSED: invalid merge-base SHA {base_sha!r}")
        raw_paths = target_data.get("changed_paths")
        changed_paths = [str(p) for p in raw_paths] if isinstance(raw_paths, list) else []

        # Refresh the base for budget-check and branch authorship checks after target validates origin.
        self.git(
            repo_root, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin",
            f"+refs/heads/{base_branch}:refs/remotes/origin/{base_branch}",
            timeout=120,
        )

        author_model = _resolve_pr_author_model(
            x_agent=self.x_agent or None,
            repository=repository,
            repo_root=repo_root,
            base_branch=base_branch,
            base_sha=base_sha,
            head_sha=head_sha,
            task_root=resolved_task_root,
        )
        if existing_outcome is not None:
            return existing_outcome

        from lu_machinery import release_advance

        try:
            checks = release_advance.read_pr_checks_rollup(
                partial(self.run, cwd=self.primary, check=False), repository, pr_number,
            )
            waiting = release_advance.release_ci_wait(
                *checks, repository, pr_number, head_sha, resolved_kind.replace("-", "_"), self.version, before_review=True,
            )
        except release_advance.AdvanceError as exc:
            raise CutError(f"RELEASE_REVIEW_CI_REFUSED: {exc}") from None
        # Settlement can publish immediately. Only the separate rehearsal pin may
        # start its first review in parallel with CI.
        if waiting and (resolved_kind != "rehearsal-pin" or prior_attempts):
            return ReleasePrReviewOutcome(
                repository=repository, fleet_repo=fleet_repo, pr=pr_number, kind=resolved_kind,
                branch=branch, head=head_sha, base=base_branch, tier=tier, risk=risk,
                review_profile=review_profile, decision_owner=decision_owner,
                custody_status=custody_status, review_status="waiting_ci",
            )

        budget_argv, budget_env = self._module_invocation(
            "lu_machinery.review.record_cf_verdict",
            "budget-check", "--repository", repository, "--pr", str(pr_number),
        )
        budget_proc = self.run(
            budget_argv,
            cwd=repo_root,
            env=budget_env,
            timeout=120,
            check=False,
        )
        try:
            budget_data = json_depth.loads(budget_proc.stdout or "{}", max_depth=256)
        except ValueError:
            budget_data = {}
        if budget_proc.returncode != 0 or not isinstance(budget_data, dict) or budget_data.get("admitted") is not True:
            refusal = (
                budget_data.get("refusal") if isinstance(budget_data, dict) else None
            ) or (budget_proc.stderr or budget_proc.stdout).strip()[:200]
            raise CutError(f"RELEASE_REVIEW_BUDGET_REFUSED: {refusal}")
        rounds_used = budget_data.get("rounds_used")
        round_number = (rounds_used + 1) if type(rounds_used) is int and rounds_used >= 0 else 1
        budget_cap = budget_data.get("budget")
        budget = budget_cap if type(budget_cap) is int and budget_cap > 0 else 3
        final_round = bool(budget_data.get("final_round", False))

        from lu_machinery.review.record_cf_verdict import RecordError, _inherited_security_reviews
        from lu_machinery.review.review_lineage import LineageRefused
        from lu_machinery.review.security_paths import is_security_sensitive_change

        try:
            inherited_security = _inherited_security_reviews(
                verdict_comments if verdict_login is not None else (),
                verdict_login or "",
                task_root=resolved_task_root,
                task_id="",
                started="",
                repository=repository,
                number=pr_number,
                branch=branch,
            )
        except (LineageRefused, RecordError, OSError, RuntimeError, ValueError) as exc:
            raise CutError(f"RELEASE_REVIEW_LINEAGE_REFUSED: {exc}") from None
        dispatch_risk = (
            _higher_risk(risk, "critical")
            if (inherited_security or is_security_sensitive_change(changed_paths))
            else risk
        )

        resolver_args: list[str | Path] = [
            "--state-file", state_file,
            "resolve-reviewer",
            "--author-model", author_model,
            "--repository", repository,
            "--review-profile", review_profile,
            "--domain", review_profile,
            "--risk", dispatch_risk,
            "--task-root", resolved_task_root,
        ]
        resolver_argv, resolver_env = self._module_invocation(
            "lu_machinery.review.closeout_cli", *resolver_args,
        )
        resolver_proc = self.run(
            resolver_argv,
            cwd=repo_root,
            env=resolver_env,
            timeout=120,
            check=False,
        )
        try:
            resolved = json_depth.loads(resolver_proc.stdout or "{}", max_depth=512)
        except ValueError as exc:
            raise CutError(f"RELEASE_REVIEW_RESOLVER_REFUSED: invalid resolver JSON: {exc}") from None
        if (
            resolver_proc.returncode != 0
            or not isinstance(resolved, dict)
            or resolved.get("fail_closed_reason")
            or not isinstance(resolved.get("selected"), dict)
        ):
            reason_code = _opt_str(resolved.get("reason_code")) if isinstance(resolved, dict) else None
            reason_text = (
                resolved.get("fail_closed_reason") if isinstance(resolved, dict) else None
            ) or (resolver_proc.stderr or resolver_proc.stdout).strip()[:200]
            code_prefix = f"{reason_code}: " if reason_code and reason_code not in str(reason_text) else ""
            raise CutError(f"RELEASE_REVIEW_RESOLVER_REFUSED: {code_prefix}{reason_text}")
        selected, routing_note = _select_release_reviewer(resolved, kind=resolved_kind)
        if routing_note:
            self.say(routing_note)
        reviewer_flags = _parse_reviewer_invocation(str(selected.get("invocation") or ""))
        raw_resolved_risk = _opt_str(resolved.get("resolved_risk"))
        if raw_resolved_risk is not None:
            if raw_resolved_risk not in _RISK_ORDER or _RISK_ORDER[raw_resolved_risk] < _RISK_ORDER[dispatch_risk]:
                raise CutError(
                    f"RELEASE_REVIEW_RESOLVER_REFUSED: invalid or lowered resolved_risk "
                    f"{raw_resolved_risk!r} (floor {dispatch_risk!r})"
                )
            resolved_risk = raw_resolved_risk
        else:
            resolved_risk = dispatch_risk
        requires_silence = bool(selected.get("requires_silence_timeout"))
        reviewer_options = dict(zip(reviewer_flags[::2], reviewer_flags[1::2], strict=True))
        reviewer_agent = reviewer_options["--agent"]
        dispatch_model = reviewer_options["--model"]
        reviewer_model, reviewer_family = _validate_recordable_reviewer_seat(
            agent=reviewer_agent,
            model=dispatch_model,
            concrete_model=_opt_str(selected.get("concrete_model")),
            declared_family=_opt_str(selected.get("family")),
            review_profile=review_profile,
            risk=resolved_risk,
            author_model=author_model,
            changed_paths=changed_paths,
            repository=repository,
            claude_account=reviewer_options.get("--claude-account"),
            agy_account=reviewer_options.get("--agy-account"),
            provider=reviewer_options.get("--provider"),
            review_mode="cross_family",
            low_tier=False,
        )

        # Include only numeric Actions IDs from a matching URL, never arbitrary check text.
        gate_runs = {
            match[1] for row in checks[0]["statusCheckRollup"]
            if row.get("name") == CI_WORKFLOW and row.get("conclusion") == "SUCCESS"
            and (match := re.fullmatch(
                rf"https://github.com/{re.escape(repository)}/actions/runs/([0-9]+)(?:/job/[0-9]+)?",
                str(row.get("detailsUrl")),
            ))
        }
        brief_path = review_dir / f"{task_id}.md"
        brief_path.write_text(
            _render_release_review_brief(
                kind=resolved_kind,
                repository=repository,
                pr_number=pr_number,
                title=title,
                branch=branch,
                base_branch=base_branch,
                base_sha=base_sha,
                head_sha=head_sha,
                tier=tier,
                risk=resolved_risk,
                review_profile=review_profile,
                author_model=author_model,
                changed_paths=changed_paths,
                round_number=round_number,
                budget=budget,
                final_round=final_round,
                ci_pending=waiting is not None,
                ci_run=f"Successful Actions runs: {', '.join(sorted(gate_runs))}. " if gate_runs else "",
                release_evidence=self._release_review_evidence(resolved_kind, branch, title, changed_paths),
                security_signoff_required=(resolved_risk == "critical" or bool(inherited_security)),
                inherited_security_reviews=inherited_security,
            ),
            encoding="utf-8",
        )

        dispatch_argv = _build_release_review_dispatch_argv(
            runtime_python=runtime_py,
            reviewer_flags=reviewer_flags,
            fleet_repo=fleet_repo,
            task_id=task_id,
            brief_path=brief_path,
            branch=branch,
            head_sha=head_sha,
            pr_number=pr_number,
            review_profile=review_profile,
            author_model=author_model,
            resolved_risk=resolved_risk,
            requires_silence_timeout=requires_silence,
        )
        dispatched = self.run(dispatch_argv, cwd=repo_root, timeout=180, check=False)
        if dispatched.returncode:
            tail = "\n".join((dispatched.stderr or dispatched.stdout).strip().splitlines()[-15:])
            # Exit 3 is the dispatcher's own "host admission refused (retryable)".
            error = ReviewDeferredError if dispatched.returncode == 3 else CutError
            raise error(f"RELEASE_REVIEW_DISPATCH_REFUSED: dispatch exited {dispatched.returncode}: {tail}")
        dispatched_task_id, run_nonce = _parse_dispatch_output(dispatched.stdout)
        if dispatched_task_id != task_id:
            raise CutError("RELEASE_REVIEW_DISPATCH_REFUSED: unexpected task id")
        outcome = ReleasePrReviewOutcome(
            repository=repository,
            fleet_repo=fleet_repo,
            pr=pr_number,
            kind=resolved_kind,
            branch=branch,
            head=head_sha,
            base=base_branch,
            tier=tier,
            risk=resolved_risk,
            review_profile=review_profile,
            decision_owner=decision_owner,
            custody_status=custody_status,
            review_status="dispatched",
            task_id=dispatched_task_id,
            run_nonce=run_nonce,
            reviewer_agent=reviewer_agent,
            reviewer_model=reviewer_model,
            reviewer_family=reviewer_family,
        )
        return outcome

    def complete_adoption_review(self, outcome: ReleasePrReviewOutcome) -> ReleasePrReviewOutcome:
        """Join only this run and let the normal recorder decide and publish its verdict."""
        from lu_machinery.dispatcher import store, worker
        from lu_machinery.dispatcher.watchdog import DEFAULT_HARD_TIMEOUT_S
        from lu_machinery.orchestration.fleet_repos import same_repository
        from lu_machinery.orchestration.integration_sweep import REJECTED

        task, nonce = outcome.task_id, outcome.run_nonce
        if (outcome.kind != "adopt" or outcome.review_status not in ("dispatched", "already_in_flight", "already_completed")
                or not task or not nonce):
            raise CutError("RELEASE_REVIEW_IDENTITY_REFUSED: missing adoption review dispatch receipt")
        try:
            settled, code = worker.wait(task, nonce, timeout=DEFAULT_HARD_TIMEOUT_S)
        except (KeyError, TypeError, ValueError) as exc:
            raise CutError(f"RELEASE_REVIEW_NOT_DONE: {task} wait refused ({type(exc).__name__})") from None
        if code or settled.get("status") != "done":
            raise CutError(f"RELEASE_REVIEW_NOT_DONE: {task} wait exited {code} ({settled.get('status')})")

        # wait can follow an old nonce into superseded history. The recorder reads by task id,
        # so fence the current run against relaunch from this comparison through publication.
        with store.task_state_lock(store.record_path(task)):
            digest = settled.get("result_sha256")
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                raise CutError(f"RELEASE_REVIEW_IDENTITY_REFUSED: {task} lacks a sealed result")
            expected = {
                "task_id": task, "run_nonce": nonce, "status": "done", "result_sha256": digest,
                "review_branch": outcome.branch, "pinned_head": outcome.head, "worktree_base_sha": outcome.head,
                "mode": "read-only", "review_mode": "cross_family", "review_profile": outcome.review_profile,
            }
            for record in (settled, store.read(task, nonce)):
                if (not record or any(record.get(k) != v for k, v in expected.items())
                        or not same_repository(record.get("repository"), outcome.repository)
                        or type(record.get("pr")) is not int or record["pr"] != outcome.pr
                        or record.get("require_review_verdict") is not True):
                    raise CutError(f"RELEASE_REVIEW_IDENTITY_REFUSED: {task} does not match the adoption review")
            argv, env = self._module_invocation(
                "lu_machinery.review.record_cf_verdict", "--task-id", task, "--pr", str(outcome.pr),
                "--review-mode", "cross_family",
            )
            record_cwd = self.primary
            if not (record_cwd / ".git").exists():
                with suppress(CutError):
                    _, _, record_cwd = _resolve_release_review_repo(outcome.repository)
            result = self.run(argv, cwd=record_cwd, env=env, timeout=600, check=False)
        if result.returncode:
            raise CutError(f"RELEASE_REVIEW_RECORD_REFUSED: {task} recorder exited {result.returncode}")
        receipt = json_depth.loads(result.stdout, max_depth=128)
        if (not isinstance(receipt, dict) or receipt.get("task") != task or receipt.get("head") != outcome.head
                or type(receipt.get("pr")) is not int or receipt["pr"] != outcome.pr
                or receipt.get("review_mode") != "cross_family" or receipt.get("comment") not in ("posted", "existing")
                or receipt.get("status") != "posted" or receipt.get("publication_marker") != "stored"
                or receipt.get("verdict") not in ("APPROVED", *REJECTED)):
            raise CutError(f"RELEASE_REVIEW_RECORD_REFUSED: {task} missing or mismatched publication receipt")
        return replace(outcome, review_status="recorded", verdict=receipt["verdict"])

    def _dispatch_cut_pr_review(self, *, repo_spec: str, pr_number: int, kind: str) -> None:
        """Start review + custody for a PR just created/readied by the cut without aborting publication."""
        try:
            outcome = self.start_release_pr_review(repo_spec=repo_spec, pr_number=pr_number, kind=kind)
            self.review_outcomes[kind] = outcome
            if outcome.task_id:
                self.say(
                    f"{outcome.kind} PR {outcome.repository}#{outcome.pr}@{outcome.head[:12]}: "
                    f"review {outcome.review_status} ({outcome.task_id}, nonce={outcome.run_nonce}, "
                    f"{outcome.reviewer_agent}/{outcome.reviewer_model}, risk={outcome.risk}, "
                    f"custody={outcome.custody_status})"
                )
            else:
                self.say(
                    f"{outcome.kind} PR {outcome.repository}#{outcome.pr}@{outcome.head[:12]}: "
                    f"review {outcome.review_status} (custody={outcome.custody_status})"
                )
        except (CutError, OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
            detail = (str(exc) or type(exc).__name__).splitlines()[0][:512]
            self.review_outcomes[kind] = f"FAILED: {detail}"
            self.say(f"automatic review dispatch for {kind} PR {repo_spec}#{pr_number} FAILED: {detail}")

    def probe[T](self, argv: Sequence[str | Path], parse: Callable[[subprocess.CompletedProcess[str]], T]) -> T | None:
        """One read of remote state. Any failure, a timeout included, is unknown (None), never an exception."""
        try:
            return parse(self.run(argv, check=False, timeout=120))
        except Exception:  # an unreadable probe leaves only its own value unknown
            return None

    def release_state(self, tag: str) -> str | None:
        """GitHub's release for ``tag``: ``released``, ``prerelease`` (withdrawn ones too), ``absent`` or None."""

        def parse(viewed: subprocess.CompletedProcess[str]) -> str | None:
            if viewed.returncode == 0:
                return "prerelease" if json_depth.loads(viewed.stdout, max_depth=512)["isPrerelease"] else "released"
            return "absent" if "release not found" in viewed.stderr.lower() else None

        return self.probe(["gh", "release", "view", tag, "-R", self.machinery_repo, "--json", "isPrerelease"], parse)

    def last_full_release(self, clone: Path, tag: str) -> str:
        """The newest tag at or before ``tag`` whose release is a full release.

        A pre-release (withdrawn or still in acceptance) or a tag without a release shipped nothing, so the
        walk passes over it. An unknown state refuses rather than guess which changes have shipped.
        """
        while (state := self.release_state(tag)) != "released":
            if state is None:
                raise CutError(f"release state of {tag} unknown; cannot tell which changes have shipped")
            tag = self.git(clone, "describe", "--tags", "--abbrev=0", "--match", _TAG_GLOB, f"{tag}^")
        return tag

    def remote_state(self) -> tuple[bool | None, str | None, list[int] | None]:
        """What GitHub holds for this version: the tag, the release and the open adopt PRs; None is unknown."""
        tag = f"v{self.version}"
        tagged = self.probe(["git", "ls-remote", "--exit-code", "--tags", self.machinery_remote, f"refs/tags/{tag}"],
                            lambda listed: {0: True, 2: False}.get(listed.returncode))
        release = self.release_state(tag)
        adopt = self.probe(["gh", "pr", "list", "-R", self.product_repo, "--head", f"release/lu-machinery-{self.version}",
                            "--state", "open", "--json", "number"],
                           lambda prs: [int(row["number"]) for row in json_depth.loads(prs.stdout, max_depth=512)] if prs.returncode == 0 else None)
        return tagged, release, adopt

    def _recovery_env_prefix(self) -> str:
        from lu_machinery.common.git_credentials import SELECTOR_ENV

        # Under a host binding env() already names the runtime; the resumed cut reads the product from the binding.
        env = self.env() if self.runtime_python is not None else self.env(LU_PYTHON=str(self.host_python.absolute()))
        context = (PRODUCT_ROOT_ENV, SELECTOR_ENV, "LU_TASKS_DIR", *MACHINERY_ENV_VARS)
        argv = ["env"]
        for key in context:
            if not env.get(key):
                argv.extend(("-u", key))
        argv.extend(f"{key}={env[key]}" for key in context if env.get(key))
        return shlex.join(argv)

    def _manual_post_release_command(self, argv: Sequence[str]) -> str | None:
        """Shell-quoted publisher command for installed-venv / work/accept runs only.

        Source-checkout runs return None so manual recovery never emits a shell bootstrap that
        could fall through to a stale installed package if the checkout moves or a venv preloads.
        """
        try:
            pub_argv, pub_env = self.publisher_invocation(*argv)
        except CutError:
            return None
        if self.failure_evidence is not None and Path(pub_argv[0]).is_relative_to(self.work):
            return None  # The caller needs an independent, verified release interpreter after cleanup.
        if "PYTHONPATH" in pub_env or pub_argv[1:4] != ["-I", "-m", "lu_machinery.publish"]:
            return None
        prefix = self._recovery_env_prefix()
        return f"{prefix} {shlex.join(str(part) for part in pub_argv)}"

    def clean_up(self, cause: str) -> str:
        """After a failure past the tag push: act only on confirmed remote state, each step on its own.

        A full release or an unknown state is never withdrawn. A pushed tag whose release is absent or still a
        pre-release consumed the version: the pre-release is marked withdrawn, open adopt PRs are closed and the
        post-release PR records the version as yanked so the next cut tags the next one. Every step is attempted
        whatever happened to the others, and each outcome is reported.
        """
        tagged, release, adopt = self.remote_state()
        tag = f"v{self.version}"
        if tagged is False:
            return f"{tag} is not on the remote; nothing was published"
        if tagged is None or release is None:
            return f"remote state of {tag} unknown (tag {tagged}, release {release}); nothing withdrawn"
        if release == "released":
            if cause == "promote":
                return f"{tag} is a full release. Verify GitHub reports it as Latest before continuing adoption."
            env_prefix = self._recovery_env_prefix()
            x_agent_flag = f" --x-agent {shlex.quote(self.x_agent)}" if self.x_agent else ""
            no_alert_flag = "" if self.alert else " --no-alert"
            if adopt or adopt is None:
                host_runtime = self._machinery_runtime()
                advance_cmd = (
                    f"{env_prefix} {shlex.quote(str(host_runtime))} -I -m lu_machinery.release_cut "
                    f"advance{x_agent_flag}{no_alert_flag}"
                )
                return (
                    f"{tag} is a full release; nothing withdrawn. Remaining: mark the adopt PR "
                    f"{adopt if adopt is not None else 'unknown'} ready, then advance adoption and post-release via "
                    f"{advance_cmd} (for a transition cut before this wheel is installed on the host, run advance from "
                    "the candidate source checkout per docs/runbooks/release-advance.md)"
                )
            default_remote = f"https://github.com/{self.machinery_repo}.git"
            custom_remote = bool(self.machinery_remote) and self.machinery_remote != default_remote
            remote_flag = " --machinery-remote <original-machinery-remote>" if custom_remote else ""
            if self.failure_evidence is not None and self.publisher_python is not None:
                return (
                    f"{tag} is a full release; nothing withdrawn. After confirming adoption merged, "
                    f"use the verified release interpreter outside scratch per docs/release.md to run "
                    f"post-release{x_agent_flag}{no_alert_flag}{remote_flag}"
                )
            resume = (
                f"{env_prefix} {shlex.quote(str(self.publisher_python.absolute()))} -I -m lu_machinery.release_cut "
                f"post-release{x_agent_flag}{no_alert_flag}{remote_flag}"
                if self.publisher_python is not None
                else f"{env_prefix} release_cut post-release{x_agent_flag}{no_alert_flag}{remote_flag}"
            )
            return f"{tag} is a full release; nothing withdrawn. Remaining: after confirming adoption merged, run {resume}"
        done: list[str] = []

        def attempt(label: str, action) -> None:
            try:
                action()
                done.append(f"{label}: done")
            except Exception as exc:  # each obligation is independent of the others
                detail = (str(exc) or type(exc).__name__).splitlines()[0][:200]
                done.append(f"{label}: FAILED ({detail})")

        def withdraw() -> None:
            notes_file = self.work / "notes-withdrawn.md"
            notes_file.write_text(f"**Withdrawn:** release acceptance failed ({cause}). Do not adopt this "
                                  "version; the next version replaces it.\n\n" + self.notes, encoding="utf-8")
            self.publisher("release-edit", "--repo", self.machinery_repo, "--tag", tag, "--notes-file", str(notes_file))

        if release == "prerelease":
            attempt("mark the pre-release withdrawn", withdraw)
        for number in adopt or []:
            attempt(f"close adopt PR #{number}", lambda number=number: self.publisher(
                "pr-close", "--repo", self.product_repo, "--number", str(number)))
        if adopt is None:
            done.append("adopt PRs: unknown, none closed")
        attempt("post-release PR (yanked)", lambda: self.post_release(
            f"Withdrawn: release acceptance failed at {cause}.\n\n" + self.section, yanked=True))
        return f"{tag} {release}: " + "; ".join(done)

    def verify_merged_adoption_for_post_release(
        self,
        *,
        expected_commit: str | None = None,
        expected_adopt_pr: int | None = None,
    ) -> tuple[str, int]:
        """Require a merged product adoption PR whose ``uv.lock`` pins this release's verified wheel."""
        from lu_machinery import release_advance

        tag = f"v{self.version}"
        rel_proc = self.run(
            [
                "gh", "release", "view", tag, "--repo", self.machinery_repo,
                "--json", "tagName,isPrerelease,isDraft,assets,body",
            ],
            cwd=self.primary,
            timeout=60,
            check=False,
        )
        if rel_proc.returncode != 0:
            raise CutError(
                f"post-release refused: cannot read GitHub release {tag}: "
                f"{(rel_proc.stderr or rel_proc.stdout).strip()[:200]}"
            )
        try:
            rel_data = json_depth.loads(rel_proc.stdout, max_depth=128)
        except ValueError as exc:
            raise CutError(f"post-release refused: invalid release JSON for {tag}: {exc}") from None
        if not isinstance(rel_data, dict):
            raise CutError(f"post-release refused: release payload for {tag} is not an object")
        if rel_data.get("isPrerelease") is not False or rel_data.get("isDraft") is not False:
            raise CutError(f"post-release refused: {tag} is not a promoted full release")
        raw_assets = rel_data.get("assets")
        if not isinstance(raw_assets, list):
            raise CutError(f"post-release refused: release {tag} assets payload is not a list")
        assets = tuple(
            release_advance.ReleaseAsset(
                name=item["name"],
                digest=str(item.get("digest") or ""),
                state=str(item.get("state") or ""),
            )
            for item in raw_assets
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        )
        release_info = release_advance.ReleaseInfo(
            version=self.version,
            tag=tag,
            prerelease=bool(rel_data.get("isPrerelease")),
            draft=bool(rel_data.get("isDraft")),
            body=str(rel_data.get("body") or ""),
            assets=assets,
        )
        try:
            digests = release_advance.extract_release_digests(release_info, self.head)
        except release_advance.AdvanceStopError as exc:
            raise CutError(f"post-release refused ({exc.step}): {exc.reason}") from None

        merge_commit, pr_number = self._merged_adoption(
            self.version, self.product_repo, expected_commit=expected_commit, expected_adopt_pr=expected_adopt_pr,
        )
        lock_proc = self.run(
            [
                "gh", "api", "--method", "GET",
                f"repos/{self.product_repo}/contents/uv.lock?ref={merge_commit}",
                "-H", "Accept: application/vnd.github.raw",
            ],
            cwd=self.primary,
            timeout=60,
            check=False,
        )
        if lock_proc.returncode != 0:
            raise CutError(
                f"post-release refused: cannot read {self.product_repo} uv.lock at {merge_commit}: "
                f"{(lock_proc.stderr or lock_proc.stdout).strip()[:200]}"
            )
        try:
            release_advance.verify_product_pin(
                lock_proc.stdout, digests, machinery_repo=self.machinery_repo,
            )
        except release_advance.AdvanceStopError as exc:
            raise CutError(f"post-release refused ({exc.step}): {exc.reason}") from None
        return merge_commit, pr_number

    def _merged_adoption(
        self, version: str, product_repo: str, *, expected_commit: str | None = None,
        expected_adopt_pr: int | None = None,
    ) -> tuple[str, int]:
        from lu_machinery import release_advance

        adopt_branch = f"release/lu-machinery-{version}"
        adopt_title = f"chore(deps): adopt lu-machinery {version}"
        prs_proc = self.run(
            [
                "gh", "pr", "list", "--repo", product_repo, "--head", adopt_branch, "--state", "all",
                "--json", "number,title,state,isDraft,headRefName,headRefOid,baseRefName,isCrossRepository,mergeCommit",
            ],
            cwd=self.primary,
            timeout=60,
            check=False,
        )
        if prs_proc.returncode != 0:
            raise CutError(
                f"post-release refused: cannot list adoption PRs on {product_repo}: "
                f"{(prs_proc.stderr or prs_proc.stdout).strip()[:200]}"
            )
        try:
            rows = json_depth.loads(prs_proc.stdout, max_depth=256)
        except ValueError as exc:
            raise CutError(f"post-release refused: invalid adoption PR list JSON: {exc}") from None
        if not isinstance(rows, list):
            raise CutError("post-release refused: adoption PR list payload is not a list")
        prs: list[release_advance.PullRequestInfo] = []
        for row in rows:
            if not isinstance(row, dict) or type(row.get("number")) is not int:
                continue
            raw_merge = row.get("mergeCommit")
            merge_sha = (
                raw_merge["oid"].strip().lower()
                if isinstance(raw_merge, dict) and isinstance(raw_merge.get("oid"), str) and raw_merge["oid"].strip()
                else None
            )
            prs.append(
                release_advance.PullRequestInfo(
                    number=row["number"],
                    title=str(row.get("title") or ""),
                    state=str(row.get("state") or ""),
                    draft=bool(row.get("isDraft")),
                    head_ref_name=str(row.get("headRefName") or ""),
                    head_sha=str(row.get("headRefOid") or ""),
                    base_ref_name=str(row.get("baseRefName") or ""),
                    cross_repository=bool(row.get("isCrossRepository")),
                    merge_commit_sha=merge_sha,
                )
            )
        try:
            adopt_pr = release_advance._select_release_pr(
                prs, kind="adopt", branch=adopt_branch, expected_title=adopt_title,
            )
        except release_advance.AdvanceStopError as exc:
            raise CutError(f"post-release refused ({exc.step}): {exc.reason}") from None
        if adopt_pr is None:
            raise CutError(
                f"post-release refused: no adoption PR found on {product_repo} ({adopt_branch})"
            )
        if adopt_pr.state != "MERGED":
            raise CutError(
                f"post-release refused: adoption PR {product_repo}#{adopt_pr.number} is "
                f"{adopt_pr.state} (must be MERGED before opening the post-release PR)"
            )
        if expected_adopt_pr is not None and expected_adopt_pr != adopt_pr.number:
            raise CutError(
                f"post-release refused: --adopt-pr {expected_adopt_pr} does not match merged "
                f"adoption PR {product_repo}#{adopt_pr.number}"
            )
        merge_commit = (adopt_pr.merge_commit_sha or "").strip().lower()
        if not _SHA40.fullmatch(merge_commit):
            raise CutError(
                f"post-release refused: merged adoption PR {product_repo}#{adopt_pr.number} "
                "lacks a verified merge commit SHA"
            )
        if expected_commit is not None and expected_commit != merge_commit:
            raise CutError(
                f"post-release refused: --product-commit {expected_commit} does not match merged "
                f"adoption PR {product_repo}#{adopt_pr.number} merge commit {merge_commit}"
            )
        return merge_commit, adopt_pr.number

    def post_release(
        self,
        section: str,
        *,
        yanked: bool = False,
        product_commit: str | None = None,
        commit_kind: Literal["base", "merged_adoption"] = "base",
    ) -> int:
        """One PR: record the released section in CHANGELOG.md and move main to the next version."""
        self.step = "post-release PR"
        clone = self.work / "machinery"
        upcoming = next_version(self.version)
        branch = f"release/start-{upcoming}"
        title = BUMP_TITLE.format(released=self.version, next=upcoming)
        issue_line = (
            f"\nRefs {_validate_release_issue(self.machinery_release_issue, repo_label=self.machinery_repo)}\n"
            if self.machinery_release_issue is not None
            else ""
        )
        post_text = (
            f"Records the {self.version} section of `CHANGELOG.md`, generated from the merged PR titles in "
            f"`v{self.baseline}..v{self.version}`, and updates the version files to {upcoming}, "
            "the version the next release cut tags.\n\n"
            "Opened by the release cut (`docs/release.md`). It needs a green CI Gate and a review unless the release replay succeeds.\n"
            f"{issue_line}"
        )
        # Check duplicates before the branch is created or committed: an open conflict leaves no residue.
        post_text = self._with_release_supersedes(self.machinery_repo, title, post_text)
        self.fetch_public_main(clone, self.machinery_remote)
        self.git(clone, "switch", "--quiet", "-c", branch, "refs/remotes/origin/main")
        changelog = clone / "CHANGELOG.md"
        today = utc_date()
        updated_changelog, post_fold = _record_changelog_with_fold(
            changelog.read_text(encoding="utf-8"), version=self.version, previous=self.previous, date=today,
            notes=section, repo=self.machinery_repo, yanked=yanked, since=self.baseline,
        )
        changelog.write_text(updated_changelog, encoding="utf-8")
        if post_fold.kept or (post_fold.changed and not self.unreleased_changelog):
            self.say(_format_unreleased_fold(post_fold))
        for name in VERSION_FILES:
            path = clone / name
            path.write_text(bump_version_file(name, path.read_text(encoding="utf-8"), self.version, upcoming),
                            encoding="utf-8")
        version_files = list(VERSION_FILES)
        if product_commit is not None:
            pin_name = ".github/product-consumer.pin"
            pin = clone / pin_name
            current = pin.read_text(encoding="utf-8")
            original = self.git(clone, "show", f"{self.head}:{pin_name}")
            if current.strip() == original:
                updated = update_product_consumer_pin(
                    current,
                    product_commit=product_commit,
                    date=today,
                    version=self.version,
                    product_repo=self.product_repo,
                    adopt_pr=self.adopt_pr,
                    commit_kind=commit_kind,
                )
                if updated != current:
                    pin.write_text(updated, encoding="utf-8")
                    version_files.append(pin_name)
                    adopt_note = f" (adoption PR {self.product_repo}#{self.adopt_pr})" if self.adopt_pr is not None else ""
                    if commit_kind == "merged_adoption":
                        post_text += (
                            f"\nPins product main at `{product_commit}`, the merged adoption commit whose `uv.lock` "
                            f"was verified against release v{self.version}{adopt_note}.\n"
                        )
                    else:
                        post_text += (
                            f"\nPins product main at `{product_commit}`, the base of the adoption commit tested by the cut{adopt_note}.\n"
                        )
            else:
                self.say("product consumer pin changed on machinery main during the cut; retaining the reviewed pin")
        if (clone / "uv.lock").is_file():
            uv = shutil.which("uv")
            if uv is None:
                raise CutError("uv is not on PATH; cannot refresh uv.lock for the next version")
            self.run([uv, "lock", "--no-python-downloads", "--python", self.host_python], cwd=clone,
                     env=self.scratch_env())
            version_files.append("uv.lock")
        self.git(clone, "add", "CHANGELOG.md", *version_files)
        self.git(clone, *self.committer(), "-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-m",
                 f"{title}\n\nX-Agent: {self.x_agent}\n{_POST_RELEASE_VERIFIED}")
        body = self.work / "post-release-body.md"
        body.write_text(post_text, encoding="utf-8")
        argv = ["pr-create", "--repo", self.machinery_repo, "--title", title,
                "--body-file", str(body.absolute()), "--base", "main", "--head", branch]
        if self.machinery_milestone is not None:
            argv.extend(["--milestone", _validate_release_milestone(self.machinery_milestone, repo_label=self.machinery_repo)])
        self.fetch_public_main(clone, self.machinery_remote)
        try:
            self.run(["git", "-C", clone, "push", self.machinery_remote, f"HEAD:refs/heads/{branch}"], timeout=300)
        except (CutError, subprocess.SubprocessError, OSError) as exc:
            if self.failure_evidence is not None:
                body = self.failure_evidence / body.name
                argv[argv.index("--body-file") + 1] = str(body)
            manual = self._manual_post_release_command(argv)
            if manual is not None:
                self.say(
                    f"post-release push failed; if {branch} is already pushed on {self.machinery_repo} "
                    f"with no open PR, verify its commit and open the PR manually with:\n  {manual}"
                )
                raise CutError(
                    f"{exc}\n"
                    f"Manual recovery: if {branch} is already pushed on {self.machinery_repo} with no open PR, "
                    f"verify its commit and open the PR with:\n  {manual}"
                ) from exc
            milestone_step = (
                f", --milestone {shlex.quote(self.machinery_milestone)}"
                if self.machinery_milestone is not None
                else ""
            )
            guidance = (
                f"if {branch} is already pushed on {self.machinery_repo} with no open PR:\n"
                f"  1. Verify the pushed commit on {branch} and confirm no open PR exists.\n"
                f"  2. Follow docs/release.md to open the PR manually with "
                f"--repo {shlex.quote(self.machinery_repo)}, --title {shlex.quote(title)}, "
                f"--body-file {shlex.quote(str(body.absolute()))}, --base main, --head {shlex.quote(branch)}"
                f"{milestone_step}."
            )
            self.say(f"post-release push failed; {guidance}")
            raise CutError(f"{exc}\nManual recovery: {guidance}") from exc
        number = pr_number(self.publisher(*argv))
        self.say(f"opened post-release PR #{number}")
        self._dispatch_cut_pr_review(repo_spec=self.machinery_repo, pr_number=number, kind="post-release")
        return number


def sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _read_product_consumer_tests(pin: Path) -> list[str]:
    """Read the ordered, unique product consumer test paths from ``product-consumer.pin``."""
    from lu_machinery.ci.pr_affected_tests import safe_path

    tests: list[str] = []
    seen: set[str] = set()
    for line in pin.read_text(encoding="utf-8").splitlines():
        if not line or line.startswith(("#", "commit ")):
            continue
        if re.fullmatch(r"test tests/[A-Za-z0-9_/-]+\.py", line) is None:
            raise CutError("product-consumer.pin contains an invalid test path")
        path = line.removeprefix("test ")
        try:
            safe_path(path)
        except ValueError as exc:
            raise CutError("product-consumer.pin contains an invalid test path") from exc
        if path not in seen:
            seen.add(path)
            tests.append(path)
    if not tests:
        raise CutError("product-consumer.pin names no key test")
    return tests


def update_product_consumer_pin(
    text: str,
    *,
    product_commit: str,
    date: str,
    version: str,
    product_repo: str,
    adopt_pr: int | None = None,
    commit_kind: Literal["base", "merged_adoption"] = "base",
) -> str:
    """Advance the operative ``commit`` pin and refresh its dated ``# Pinned`` provenance block.

    Replaces any contiguous ``# Pinned`` comment paragraph immediately preceding the single
    ``commit <40-hex>`` line with one dated line derived from the cut's verified inputs, and
    preserves general header comments and all ``test`` lines unchanged.
    """
    pin_name = ".github/product-consumer.pin"
    if not _SHA40.fullmatch(product_commit):
        raise CutError(f"{pin_name} requires a full 40-char commit SHA, got {product_commit!r}")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise CutError(f"{pin_name} date must be YYYY-MM-DD, got {date!r}")
    if not _VERSION.fullmatch(version):
        raise CutError(f"{pin_name} release version is invalid: {version!r}")
    if not product_repo.strip() or any(ch in product_repo for ch in ("\n", "\r")):
        raise CutError(f"{pin_name} product repository must be a single non-empty line, got {product_repo!r}")
    if adopt_pr is not None and (type(adopt_pr) is not int or adopt_pr <= 0):
        raise CutError(f"{pin_name} adoption PR number must be a positive integer, got {adopt_pr!r}")
    source_ref = f"{product_repo}#{adopt_pr}" if adopt_pr is not None else product_repo
    if commit_kind == "merged_adoption":
        provenance = (
            f"# Pinned {date} by release cut v{version} "
            f"(verified merged adoption commit for {source_ref}; uv.lock verified)."
        )
    else:
        provenance = f"# Pinned {date} by release cut v{version} (verified product base for {source_ref})."
    has_trailing_newline = text.endswith("\n")
    lines = text.splitlines()
    commit_indices = [idx for idx, line in enumerate(lines) if re.fullmatch(r"commit [a-f0-9]{40}", line)]
    if len(commit_indices) != 1:
        raise CutError(f"{pin_name} must contain exactly one full commit pin")
    commit_idx = commit_indices[0]
    if lines[commit_idx] == f"commit {product_commit}":
        return text
    para_start = commit_idx
    while para_start > 0:
        prev = lines[para_start - 1]
        if not prev.startswith("#") or prev.rstrip() == "#":
            break
        para_start -= 1
    pinned_idx = next(
        (idx for idx in range(para_start, commit_idx) if lines[idx].startswith("# Pinned")),
        None,
    )
    replace_start = pinned_idx if pinned_idx is not None else commit_idx
    updated_lines = [*lines[:replace_start], provenance, f"commit {product_commit}", *lines[commit_idx + 1:]]
    return "\n".join(updated_lines) + ("\n" if has_trailing_newline else "")


def utc_date() -> str:
    return dt.datetime.now(dt.UTC).date().isoformat()


def pr_number(output: str) -> int:
    match = re.search(r"/pull/([1-9][0-9]{0,18})(?!\w)", output)
    if match is None:
        raise CutError(f"no pull request URL in publisher output: {output.strip()[:200]}")
    return int(match.group(1))


def release_body(cut: Cut, section: str, files: Mapping[str, Path], consumer_lock: Path, ci: str,
                 acceptance: str) -> str:
    """Release notes: the changelog section, then build, identity and acceptance."""
    return (
        f"{section.rstrip()}\n\n## Build\n\n- Commit: `{cut.head}`\n- {ci}\n\n## Identity\n\n"
        f"```text\n{files['sums'].read_text(encoding='utf-8')}```\n\nConsumer lock:\n\n"
        f"```text\n{consumer_lock.read_text(encoding='utf-8')}```\n\n## Acceptance\n\n{acceptance.rstrip()}\n"
    )


def execute(cut: Cut) -> int:
    """Run the cut; returns the process exit code."""
    decision, titles, built = cut.preflight()
    cut.built = built
    cut.say(f"preflight: {decision.action}: {decision.reason}")
    if decision.action == "skip":
        return 0
    if decision.action == "refuse" and not cut.dry_run:
        raise CutError(decision.reason)
    cut.report_release_milestones(include_adopt=True)
    if cut.dry_run:
        cut.version = built
    section, fold = fold_unreleased_notes(
        release_notes(titles, cut.machinery_repo),
        cut.unreleased_changelog,
        carried=cut.carried_yanked_changelog,
    )
    cut.section = section
    cut.say(f"release notes: {len(titles)} title(s) since v{cut.baseline}")
    if fold.changed:
        cut.say(_format_unreleased_fold(fold))
    files = cut.build(built)
    consumer_lock = cut.wheelhouse(files, built)
    python = cut.install(consumer_lock, built)
    product = cut.work / "product"
    # Before the tag: a failing product test the release changes, a failing Node or packaged-resource check and
    # any contract canary outcome but a pass each publish nothing and consume no version.
    # Reuse verified pre-cut canary receipts when present; otherwise start the canary immediately so it runs
    # in parallel with affected_product_tests and the local Node/resource checks.
    pre_cut_canary = None if (cut.dry_run or not cut.reuse_pre_cut) else cut.verify_pre_cut_canary(python)
    canary: dict[str, subprocess.CompletedProcess[str] | BaseException] = {}
    thread: threading.Thread | None = None

    def run_canary() -> None:
        try:
            canary["result"] = cut.contract_canary()
        except BaseException as exc:  # reported after the local checks join
            canary["result"] = exc

    if pre_cut_canary is None:
        thread = threading.Thread(target=run_canary, name="contract-canary")
        thread.start()
    try:
        affected = cut.affected_product_tests(python, product, files["wheel"])
        info = cut.node_provision(python)
        cut._run_local_acceptance_parallel(python, info)
    finally:
        if thread is not None:
            thread.join()
    cut.step = "contract canary"
    if pre_cut_canary is not None:
        table = pre_cut_canary
        cut.say(f"contract canary: reused verified pre-cut receipts for {cut.head[:12]}: " + "; ".join(table))
    else:
        outcome = canary["result"]
        if isinstance(outcome, BaseException):
            raise CutError(f"contract canary did not run: {outcome}")
        table = [line for line in outcome.stdout.splitlines() if re.match(r"^[a-z]+: (PASS|FAIL)", line)]
        if outcome.returncode:
            combined = f"{outcome.stdout}\n{outcome.stderr}"
            if "release_hold_active" in combined and not cut.tag_pushed:
                raise CutNotAdmittedError(
                    "contract canary deferred: release hold is active (another canary is running; nothing tagged or published)"
                )
            raise CutError("contract canary failed: " + "; ".join(table or outcome.stderr.strip().splitlines()[-5:]))
        cut.say("contract canary: " + ("; ".join(table) if table else "dry-run plan printed, no live proof"))
    # Before the tag, in the equivalent local adoption tree (candidate snapshot + adopted manifest) with a fresh
    # disposable overlay under work/tmp: collection, product key tests and Verify Agent Deployment. Live cuts and
    # dry runs execute the same pre-tag sequence, reusing verified GitHub consumer acceptance when every binding
    # (commit_sha, wheel_sha256, product_commit, snapshot_sha256) matches.
    prepared_snapshot = cut.prepare_local_adoption(product)
    verified_ca = cut._verified_github_consumer_acceptance(product, files["wheel"], prepared_snapshot)
    if verified_ca is not None and cut._github_proof is not None:
        collected = f"{verified_ca.collection_summary} (GitHub run {cut._github_proof.run_id})"
        cut.key_tests = verified_ca.key_tests_summary()
        cut.say(
            f"consumer acceptance reused from verified GitHub run {cut._github_proof.run_id}: "
            f"{verified_ca.collection_summary}; {cut.key_tests}"
        )
    else:
        collected = cut.consumer_collection(python, product, node_tools=(info["node"], info["npm"]))
    ci = cut.ci
    if cut.dry_run:
        notes = release_body(cut, section, files, consumer_lock, ci, "Dry run: nothing tagged or published.")
        (cut.work / "notes-dry-run.md").write_text(notes, encoding="utf-8")
        pub_argv, _ = cut.publisher_invocation()
        cut.say(
            f"dry run complete; publisher: {shlex.join(str(part) for part in pub_argv)}; "
            f"notes preview at {cut.work / 'notes-dry-run.md'}"
        )
        return 0
    # Return product to its cloned commit before open_adopt_pr creates the adoption branch and commit,
    # dropping any artifacts consumer collection, key tests or Verify Agent Deployment wrote.
    cut._reset_product_checkout(product)
    pending = "Pre-release: publication and adoption are running. Adopt only after this release is no longer a pre-release.\n"
    cut.publish(files, release_body(cut, section, files, consumer_lock, ci, pending))
    cut.open_adopt_pr(product, prepared_snapshot=prepared_snapshot)
    prefix = Path(info["prefix"])
    acceptance = (
        f"- Clean machinery-only install of the consumer lock: `pip check` and isolated import of {cut.version}.\n"
        f"- Node {info['node_version']}, npm {info['npm_version']}; prefix "
        f"`share/lu-machinery/node/{prefix.name}` sealed and admitted; a removed package, an incompatible "
        "version and a tampered executable each refused; planted markers ran only from outside the prefix "
        "(react-native-b4a positive control included).\n"
        "- Every module imports from the installed wheel; agent deployer apply and `--check` pass on a scratch "
        "consumer.\n"
        f"- Product tests that import or read a wheel file changed since v{cut.baseline}, before the tag: {affected}.\n"
        f"- Product test collection with the candidate first, before the tag: {collected}.\n"
        f"- Product key tests ({cut.key_tests}) and the Verify Agent Deployment entry point passed with the "
        "candidate wheel, before the tag.\n"
        f"- Review-contract canary at `{cut.head}`: {'; '.join(table)}; receipt check passed."
    )
    cut.promote(release_body(cut, section, files, consumer_lock, ci, acceptance))

    def _review_summary(kind: str) -> str:
        entry = cut.review_outcomes.get(kind)
        if isinstance(entry, ReleasePrReviewOutcome):
            if entry.task_id:
                verdict = f" {entry.verdict}" if entry.verdict else ""
                return (
                    f"review {entry.review_status}{verdict} ({entry.task_id}, "
                    f"{entry.reviewer_agent}/{entry.reviewer_model}, custody={entry.custody_status})"
                )
            return f"review {entry.review_status} (custody={entry.custody_status})"
        if isinstance(entry, str):
            return f"review {entry}"
        return "review not dispatched"

    adoption = cut.review_outcomes.get("adopt")
    handed_off = isinstance(adoption, ReleasePrReviewOutcome) and adoption.review_status in (
        "waiting_ci",
        "dispatched",
        "already_in_flight",
        "already_completed",
        "already_approved",
        "trivial_skipped",
    )
    if not handed_off:
        cut.alert_cto(
            f"release-cut FAILED at adoption review dispatch after publication: lu-machinery {cut.version} "
            f"released from {cut.head}. Adopt PR {cut.product_repo}#{cut.adopt_pr} ({_review_summary('adopt')}). "
            "Post-release PR stays deferred to release_advance until adoption merges.",
            f"release-cut-{cut.version}-adopt-dispatch-failed",
        )
        cut.say(f"FAILED after publication: adoption PR #{cut.adopt_pr} {_review_summary('adopt')}")
        return 1
    cut.remove_rebuildable_scratch()
    cut.say(
        f"done: v{cut.version} released in {int(time.monotonic() - cut.started)} s; "
        f"adopt PR {cut.product_repo}#{cut.adopt_pr} ({_review_summary('adopt')}); "
        "post-release PR deferred to release_advance after adoption merges"
    )
    return 0


def _release_cut_lock_is_held(lock_path: Path | None) -> bool:
    """Non-blocking probe: True when a live release cut currently holds ``release-cut.lock``."""
    if lock_path is None:
        return False
    try:
        with lock_path.open("a") as cut_lock:
            try:
                fcntl.flock(cut_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            fcntl.flock(cut_lock, fcntl.LOCK_UN)
    except OSError:
        return False
    return False


def execute_pre_cut(
    cut: Cut,
    *,
    skip_github: bool = False,
    skip_canary: bool = False,
    if_runtime_changes: bool = False,
) -> int:
    """Run GitHub product-test proofs and the 3-route contract canary before a cut begins.

    Builds the deterministic candidate wheel, computes the exact affected product test selection,
    runs the GitHub proof and contract canary in parallel (reusing already-verified receipts),
    and stores a private local hint pointing at the verified run. Never tags, publishes, or opens
    any pull request.
    """
    decision, _titles, built = cut.preflight()
    cut.built = built
    cut.say(f"pre-cut preflight: {decision.action}: {decision.reason}")
    if decision.action == "skip":
        return 0
    if if_runtime_changes and not cut.dry_run:
        changed_paths = non_bump_changed_paths(cut.work / "machinery", f"v{cut.baseline}", cut.head)
        if not runtime_affecting_paths(changed_paths):
            cut.say(f"pre-cut skip: no runtime-affecting change since v{cut.baseline}")
            return 0
    if decision.action == "refuse" and not cut.dry_run:
        raise CutError(decision.reason)

    files = cut.build(built)
    wheel = files["wheel"]
    wheel_sha = sha256(wheel)
    product = cut.work / "product"
    product_head = cut.git(product, "rev-parse", "HEAD")
    targets, shipped = cut.release_targets(wheel)
    selected, imports, reads = _runnable_product_tests(product, targets, shipped) if targets else ([], 0, 0)
    cut.say(
        f"pre-cut target: commit {cut.head[:12]}, wheel {wheel_sha[:12]}, product {product_head[:12]}, "
        f"{len(selected)} affected test file(s) (imports={imports}, reads={reads})"
    )

    state_root = cut._resolved_pre_cut_state_root()
    hint_path = (
        release_proofs.pre_cut_record_path(cut.head, state_root=state_root)
        if state_root is not None and _SHA40.fullmatch(cut.head)
        else None
    )

    def _save_hint(**fields: object) -> None:
        if hint_path is None or cut.dry_run:
            return
        payload: dict[str, object] = {
            "schema": release_proofs.PRE_CUT_PROOF_SCHEMA,
            "commit_sha": cut.head,
            "baseline_tag": f"v{cut.baseline}",
            "product_commit": product_head,
            "wheel_sha256": wheel_sha,
            "updated_at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            **fields,
        }
        release_proofs.write_pre_cut_record(hint_path, payload)

    from concurrent.futures import ThreadPoolExecutor

    preferred_run_id = cut.proof_run_id
    if cut.reuse_pre_cut and preferred_run_id is None and state_root is not None and _SHA40.fullmatch(cut.head):
        existing_hint = release_proofs.read_pre_cut_record(cut.head, state_root=state_root, max_age_s=cut.proof_max_age_s)
        raw_rid = existing_hint.get("github_run_id") if existing_hint is not None else None
        if (
            existing_hint is not None
            and existing_hint.get("wheel_sha256") == wheel_sha
            and existing_hint.get("baseline_tag") == f"v{cut.baseline}"
            and existing_hint.get("product_commit") == product_head
            and isinstance(raw_rid, int) and not isinstance(raw_rid, bool) and raw_rid > 0
            and release_proofs.is_hinted_run_reusable(
                repository=cut.machinery_repo, run_id=raw_rid, commit_sha=cut.head, max_age_s=cut.proof_max_age_s,
            )
        ):
            preferred_run_id = raw_rid

    started_run: list[tuple[int, str]] = []

    def run_github() -> release_proofs.GitHubProofResult | None:
        if skip_github or cut.dry_run or not selected:
            return None

        def _record_started(rid: int, nonce: str) -> None:
            started_run.append((rid, nonce))
            _save_hint(github_run_id=rid, github_proof_nonce=nonce, github_status="dispatched", canary_verified=False)

        return release_proofs.run_github_product_tests(
            repository=cut.machinery_repo, commit_sha=cut.head, baseline_tag=f"v{cut.baseline}",
            product_commit=product_head, wheel_sha256=wheel_sha, expected_files=selected,
            work_dir=cut.work, workflow_ref=cut.github_workflow_ref, shards=cut.github_proof_shards,
            startup_timeout_s=cut.github_startup_timeout_s, reuse_existing=cut.reuse_pre_cut,
            preferred_run_id=preferred_run_id, max_age_s=cut.proof_max_age_s,
            on_run_started=_record_started,
            say=cut.say,
        )

    def run_canary() -> subprocess.CompletedProcess[str] | str | None:
        if skip_canary:
            return None
        if not cut.dry_run and cut.reuse_pre_cut and cut._pre_cut_canary_ready():
            return "reused"
        if not cut.dry_run and _release_cut_lock_is_held(cut.cut_lock_path):
            cut.say("pre-cut contract canary skipped: a live release cut holds release-cut.lock")
            return "skipped_live_cut"
        return cut.contract_canary()

    def run_warm_caches() -> None:
        if cut.uv is None:
            return
        warm_product = cut.work / "product-warm"
        try:
            lock = cut.wheelhouse(files, built)
            py = cut.install(lock, built)
            cut.node_provision(py)
            cut.git(cut.work, "clone", "--quiet", "--shared", "--no-checkout", str(product), str(warm_product))
            cut.git(warm_product, "checkout", "--quiet", "--detach", product_head)
            cut.prepare_local_adoption(warm_product)
        except (CutError, OSError, subprocess.SubprocessError, ValueError) as exc:
            cut.say(f"pre-cut cache warm-up skipped: {exc}")
        finally:
            shutil.rmtree(warm_product, ignore_errors=True)

    with ThreadPoolExecutor(max_workers=3) as pool:  # not-a-parameter: fixed 3-task parallel join (GitHub proof + canary + cache warm-up)
        gh_fut = pool.submit(run_github)
        canary_fut = pool.submit(run_canary)
        warm_fut = pool.submit(run_warm_caches)
        try:
            gh_outcome = gh_fut.result()
        except (release_proofs.GitHubProofFailure, release_proofs.GitHubProofFallback, CutError, OSError, subprocess.SubprocessError, ValueError) as exc:
            if started_run:
                rid, nonce = started_run[-1]
                with suppress(OSError, ValueError):
                    _save_hint(github_run_id=rid, github_proof_nonce=nonce, github_status="failed", canary_verified=False)
            raise CutError(f"pre-cut GitHub proof failed: {exc}") from exc
        try:
            canary_outcome = canary_fut.result()
        except (CutError, OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            raise CutError(f"pre-cut contract canary did not run: {exc}") from exc
        warm_fut.result()

    canary_ok = False
    if canary_outcome == "reused":
        canary_ok = True
        cut.say(f"pre-cut contract canary: reused verified receipts for {cut.head[:12]}")
    elif canary_outcome == "skipped_live_cut":
        canary_ok = False
    elif isinstance(canary_outcome, subprocess.CompletedProcess):
        table = [line for line in canary_outcome.stdout.splitlines() if re.match(r"^[a-z]+: (PASS|FAIL)", line)]
        if canary_outcome.returncode:
            raise CutError("pre-cut contract canary failed: " + "; ".join(table or canary_outcome.stderr.strip().splitlines()[-5:]))
        canary_ok = not cut.dry_run
        cut.say("pre-cut contract canary: " + ("; ".join(table) if table else "dry-run plan printed"))

    if isinstance(gh_outcome, release_proofs.GitHubProofResult):
        _save_hint(
            github_run_id=gh_outcome.run_id, github_proof_nonce=gh_outcome.proof_nonce,
            github_status="verified", snapshot_sha256=gh_outcome.snapshot_sha256,
            passed_cases=gh_outcome.passed_cases, runner_minutes=gh_outcome.runner_minutes,
            canary_verified=canary_ok,
        )
        cut.say(f"pre-cut GitHub proof verified: {gh_outcome.summary()}")
    elif not skip_github and not cut.dry_run and not selected:
        _save_hint(github_run_id=None, github_proof_nonce="", github_status="no_tests", passed_cases=0, runner_minutes=0, canary_verified=canary_ok)
        cut.say("pre-cut: no affected product tests selected")

    cut.say(f"pre-cut complete for {cut.head[:12]} in {int(time.monotonic() - cut.started)}s")
    return 0


def _locked_run(args: argparse.Namespace) -> int:
    from lu_machinery.dispatcher.git import resolve_repo

    try:
        checkout, _ = resolve_repo("machinery")
        common = subprocess.run(
            ["git", "-C", str(checkout), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            check=True, capture_output=True, text=True, env=sanitized_git_env(),
        ).stdout.strip()
        is_pre_cut = getattr(args, "command", "") == "pre-cut"
        lock_name = "release-pre-cut.lock" if is_pre_cut else "release-cut.lock"
        lock_path = Path(common) / lock_name
        lock = lock_path.open("a")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"release cut refused: cannot acquire lock: {exc}", file=sys.stderr)
        return 1
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            print(f"release cut refused: cannot acquire {lock_path}: {exc}", file=sys.stderr)
            return 1
        if is_pre_cut:
            # Never contend with an active live cut; exit cleanly when release-cut.lock is held.
            cut_lock_path = Path(common) / "release-cut.lock"
            if _release_cut_lock_is_held(cut_lock_path):
                print("pre-cut skipped: a live release cut holds release-cut.lock", file=sys.stderr)
                return 0
            args.cut_lock_path = cut_lock_path
        return _run(args)


def _product_commit_value(value: str) -> str:
    norm = value.strip().lower()
    if not _SHA40.fullmatch(norm):
        raise argparse.ArgumentTypeError(f"must be a full 40-char commit SHA, got {value!r}")
    return norm


def _adopt_pr_value(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {value!r}") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {value!r}")
    return parsed


def _utc_timestamp_value(value: str) -> dt.datetime:
    try:
        parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"must be an ISO-8601 UTC timestamp, got {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError(f"timestamp must include a timezone offset or Z, got {value!r}")
    return parsed.astimezone(dt.UTC)


def _utc_windows_value(value: str) -> tuple[tuple[int, int], ...]:
    try:
        return tuple(parse_utc_window_spec(item.strip()) for item in value.split(","))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _github_shards_value(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected integer in 1..{release_proofs.MAX_SHARDS}, got {value!r}") from exc
    if not 1 <= parsed <= release_proofs.MAX_SHARDS:
        raise argparse.ArgumentTypeError(f"expected integer in 1..{release_proofs.MAX_SHARDS}, got {parsed}")
    return parsed


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.release_cut",
        description=__doc__.splitlines()[0] + "\nRun on the host with gh and push credentials, outside a worker.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples:\n"
        "  .venv/bin/python -I -m lu_machinery.release_cut cut --x-agent $X_AGENT\n"
        "  .venv/bin/python -I -m lu_machinery.release_cut cut --dry-run --x-agent $X_AGENT\n"
        "  .venv/bin/python -I -m lu_machinery.release_cut pre-cut --if-runtime-changes\n"
        "  .venv/bin/python -I -m lu_machinery.release_cut post-release --x-agent $X_AGENT\n"
        "  .venv/bin/python -I -m lu_machinery.release_cut advance\n"
        "  .venv/bin/python -I -m lu_machinery.release_cut dispatch-review --repo infra-private --pr 42\n"
        "  accept/bin/python -I -m lu_machinery.release_cut consumer-collection --python accept/bin/python \\\n"
        "      --product product --product-python product-venv/bin/python --version 0.1.24\n"
        "  accept/bin/python -I -m lu_machinery.release_cut adopt-snapshot --python accept/bin/python \\\n"
        "      --product product --product-python product-venv/bin/python --version 0.1.24 \\\n"
        "      --wheelhouse wheelhouse --consumer-lock consumer.lock\n"
        "  .venv/bin/python -m lu_machinery.release_cut check-changelog\n"
        "Outputs: step lines on stdout. Successful default cuts and post-release runs archive cut.log in XDG\n"
        "state and remove work. Failed cuts keep logs and receipts under lu-release-cut/evidence in the\n"
        "configured state root, or under --work/evidence for caller-managed work.\n"
        "Exit codes: 0 released, skipped as unchanged, dry run passed, consumer collection passed, adoption\n"
        "snapshot refreshed or not configured, or changelog check passed; 1 refused or failed (cut and\n"
        "post-release alert claude-cto); 2 invalid input; 4 the cut cannot be admitted now (disk, load, memory\n"
        "or another release's hold; nothing built, no managed work directory kept; retry later); 75 deferred (host test\n"
        "slots busy; retry later).\n"
        "Related: docs/release.md#cut-a-release.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("cut", "Run candidate checks before the tag, publish main's HEAD as the next version, open adoption and promote"),
                       ("post-release", "Open the post-release PR for the last tag (record changelog, bump)")):
        command = sub.add_parser(name, help=text, description=text)
        command.add_argument("--x-agent", required=True, type=partial(x_agent_value, command=name),
                             help="Required <agent>/<task-or-seat> trailer. The review recorder must resolve its "
                                  "author family.")
        command.add_argument("--work", type=Path,
                             help="Empty caller-managed directory, e.g. ./cut-work (default: managed scratch under the state root)")
        command.add_argument("--machinery-remote", help="Machinery Git remote (default: its GitHub URL)")
        command.add_argument("--product-remote", help="Product Git remote or local path (default: its GitHub URL)")
        command.add_argument("--no-alert", action="store_true", help="Print instead of alerting claude-cto (default: alert)")
        if name == "cut":
            command.add_argument("--dry-run", action="store_true",
                                 help="Optional diagnostic: run pre-tag build, install, notes, Node, resources, canary plan and consumer checks; no tag, publish or PR")
            command.add_argument("--scheduled", action="store_true",
                                 help="Run as a scheduled 04:00/17:00 UTC release window: skip outside window or without runtime-affecting changes, and require green main CI Gate")
            command.add_argument("--now", type=_utc_timestamp_value, default=None,
                                 help="Optional ISO-8601 UTC timestamp override for scheduled window evaluation")
            command.add_argument("--windows-utc", type=_utc_windows_value, default=SCHEDULED_RELEASE_WINDOWS_UTC,
                                 help="Optional comma-separated HH:MM UTC window starts for --scheduled (default: 04:00,17:00)")
            command.add_argument("--product-tests", choices=release_proofs.PRODUCT_TESTS_MODES, default="auto",
                                 help="Where to run affected product tests: auto (GitHub with 60s local fallback), github (no fallback), or local")
            command.add_argument("--github-shards", type=_github_shards_value, default=release_proofs.DEFAULT_SHARDS,
                                 help=f"Parallel shards for GitHub release-proof.yml (1..{release_proofs.MAX_SHARDS}, default: {release_proofs.DEFAULT_SHARDS})")
            command.add_argument("--proof-run-id", type=_adopt_pr_value, default=None,
                                 help="Optional pre-cut GitHub Actions release-proof run ID to verify and reuse")
            command.add_argument("--no-reuse-pre-cut", action="store_true",
                                 help="Ignore existing pre-cut GitHub proofs and canary receipts; run both fresh")
        elif name == "post-release":
            command.add_argument(
                "--product-commit",
                type=_product_commit_value,
                default=None,
                help="Verified 40-char product commit SHA to pin in .github/product-consumer.pin",
            )
            command.add_argument(
                "--adopt-pr",
                type=_adopt_pr_value,
                default=None,
                help="Optional merged product adoption PR number recorded in the product-consumer.pin provenance comment",
            )
    pre_cut_text = (
        "Pre-run the GitHub product-test proof and 3-route contract canary on green main HEAD before a cut begins"
    )
    pre_cut = sub.add_parser("pre-cut", help=pre_cut_text, description=pre_cut_text)
    pre_cut.add_argument("--work", type=Path,
                         help="Empty caller-managed directory (default: managed scratch under the state root)")
    pre_cut.add_argument("--machinery-remote", help="Machinery Git remote (default: its GitHub URL)")
    pre_cut.add_argument("--product-remote", help="Product Git remote or local path (default: its GitHub URL)")
    pre_cut.add_argument("--no-alert", action="store_true", help="Print instead of alerting claude-cto")
    pre_cut.add_argument("--dry-run", action="store_true",
                         help="Verify preflight, build wheel, select tests and print canary plan without launching live proofs")
    pre_cut.add_argument("--if-runtime-changes", action="store_true",
                         help="Skip cleanly when no runtime-affecting path changed since the last full release")
    pre_cut.add_argument("--skip-github", action="store_true", help="Skip GitHub release-proof dispatch/verification")
    pre_cut.add_argument("--skip-canary", action="store_true", help="Skip the 3-route contract canary")
    pre_cut.add_argument("--github-shards", type=_github_shards_value, default=release_proofs.DEFAULT_SHARDS,
                         help=f"Parallel shards for GitHub release-proof.yml (1..{release_proofs.MAX_SHARDS}, default: {release_proofs.DEFAULT_SHARDS})")
    pre_cut.add_argument("--proof-run-id", type=_adopt_pr_value, default=None,
                         help="Optional existing GitHub release-proof run ID to verify")
    text = "Run the cut's consumer test collection step alone, against a given product checkout (CI Gate)"
    collect = sub.add_parser("consumer-collection", help=text, description=text)
    collect.add_argument("--python", type=Path, required=True,
                         help="Candidate interpreter: a clean environment that holds the wheel under test")
    collect.add_argument("--product", type=Path, required=True, help="Product checkout whose tests are collected")
    collect.add_argument("--product-python", type=Path, required=True,
                         help="Product environment's interpreter; its site-packages follow the candidate's")
    collect.add_argument("--version", required=True, help="lu-machinery version the candidate must resolve to")
    collect.add_argument("--work", type=Path,
                         help="Empty directory to keep, e.g. ./collection (default: temporary directory removed on exit)")
    snapshot_text = ("Run the cut's adoption snapshot refresh alone: measure the product's configured snapshot with "
                     "the candidate and write it to the checkout (CI Gate)")
    snapshot = sub.add_parser("adopt-snapshot", help=snapshot_text, description=snapshot_text)
    snapshot.add_argument("--python", type=Path, required=True,
                          help="Verified candidate environment (the cut's work/accept); never run or changed")
    snapshot.add_argument("--product", type=Path, required=True,
                          help="Clean product checkout whose configured snapshot output is rewritten")
    snapshot.add_argument("--product-python", type=Path, required=True,
                          help="Product environment's interpreter; builds the overlay and follows the candidate")
    snapshot.add_argument("--version", required=True, help="lu-machinery version the candidate must resolve to")
    snapshot.add_argument("--wheelhouse", type=Path, required=True,
                          help="Hash-locked wheelhouse holding the candidate wheel, e.g. ./wheelhouse")
    snapshot.add_argument("--consumer-lock", type=Path, required=True,
                          help="Consumer requirements with hashes, including the candidate, e.g. ./consumer.lock")
    snapshot.add_argument("--work", type=Path,
                          help="Empty directory to keep, e.g. ./adopt-snapshot (default: temporary directory removed on exit)")
    select_text = "Select the pinned product tests affected by a wheel over a machinery commit range"
    select = sub.add_parser("consumer-selection", help=select_text, description=select_text)
    select.add_argument("--machinery", type=Path, required=True, help="Machinery Git checkout")
    select.add_argument("--base", required=True, help="Full baseline commit SHA")
    select.add_argument("--head", required=True, help="Full candidate commit SHA")
    select.add_argument("--wheel", type=Path, required=True, help="Wheel built from the candidate")
    select.add_argument("--product", type=Path, required=True, help="Pinned product checkout")
    check_text = "Verify that CHANGELOG.md has an empty Unreleased section (CI Gate)"
    check_changelog = sub.add_parser("check-changelog", help=check_text, description=check_text)
    check_changelog.add_argument("--path", type=Path, default=Path("CHANGELOG.md"),
                                 help="Changelog file to check (default: CHANGELOG.md)")
    review_text = (
        "Record owner custody and dispatch one resolver-picked review of record for an open, ready release PR "
        "(adopt, post-release or rehearsal-pin)"
    )
    review_cmd = sub.add_parser(
        "dispatch-review", help=review_text, description=review_text + ". Use --resume to finish an adoption review.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Examples:\n"
        "  .venv/bin/python -I -m lu_machinery.release_cut dispatch-review --repo infra-private --pr 42\n"
        "  .venv/bin/python -I -m lu_machinery.release_cut dispatch-review --repo public --pr 42 --resume TASK NONCE\n"
        "Outputs: JSON custody and dispatch receipt. Resume also publishes the verdict and commit status.\n"
        "Exit codes: 0 dispatched, reused, skipped or resumed approval, 1 refusal or resumed non-approval, 2 invalid input,\n"
        "  3 waiting for CI, 75 deferred by dispatch admission (no task started; retry later).\n"
        "Related: docs/release.md#cut-a-release.",
    )
    review_cmd.add_argument("--repo", required=True,
                            help="Fleet repo key (public, machinery, infra-private) or active GitHub owner/name")
    review_cmd.add_argument("--pr", type=int, required=True, help="Open, non-draft pull request number")
    review_cmd.add_argument("--expected-head", help="Refuse dispatch if the PR moved since the caller checked CI")
    review_cmd.add_argument("--resume", nargs=2, metavar=("TASK", "NONCE"),
                            help="Wait for and record this exact adoption review, without dispatching a new one")
    review_cmd.add_argument("--kind", choices=RELEASE_PR_KINDS, default=None,
                            help="Release PR kind (default: inferred from fleet repo)")
    review_cmd.add_argument("--x-agent", default=None,
                            help="Optional <agent>/<task-or-seat> author trailer. When "
                                 "omitted, derive the author model from the PR commits")
    review_cmd.add_argument("--decision-owner", default=DEFAULT_REVIEW_DECISION_OWNER,
                            help=f"Coordinator decision owner recorded in pr_ownership (default: {DEFAULT_REVIEW_DECISION_OWNER})")
    review_cmd.add_argument("--reason", default=None, help="Single-line custody reason (default: release-cut <kind> PR awaiting review)")
    review_cmd.add_argument("--review-profile", choices=_RELEASE_REVIEW_PROFILES, default="infra",
                            help="Review profile passed to resolver and dispatch (default: infra)")
    review_cmd.add_argument("--work", type=Path, default=None,
                            help="Scratch directory for closeout state and review brief (default: temporary directory)")
    from lu_machinery import release_advance

    release_advance.register_subparser(sub)
    args = parser.parse_args(argv)
    if args.command == "advance":
        return release_advance.run_cli(args)
    if args.command == "consumer-selection":
        return _consumer_selection(args)
    if args.command == "check-changelog":
        return _check_changelog(args)
    if args.command == "dispatch-review":
        return _dispatch_review(args)
    # Runtime admission refuses group- or other-writable Node and agent artifacts, and every path the cut
    # writes (venvs, pip and npm installs, the prepared Node prefix) is made by this process or a child that
    # inherits its umask. Add 022 to the caller's mask for the whole run; a stricter mask is kept.
    previous_umask = os.umask(0o022)
    os.umask(previous_umask | 0o022)
    try:
        if args.command == "consumer-collection":
            return _consumer_collection(args)
        if args.command == "adopt-snapshot":
            return _adopt_snapshot(args)
        return _locked_run(args)
    finally:
        os.umask(previous_umask)


def _selection_git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(
        ["git", "-C", repo, *args], env=sanitized_git_env(strip_config_injection=True), timeout=60,
    )


def _wheel_targets(machinery: Path, base: str, head: str, wheel: Path) -> tuple[set[str], dict[str, bytes]]:
    """Find changed wheel paths and retain deleted Python sources for import resolution."""
    with zipfile.ZipFile(wheel) as archive:
        names = {name for name in archive.namelist() if not name.endswith("/")}
        tops = {name.split("/", 1)[0] for name in names
                if "/" in name and not name.split("/", 1)[0].endswith((".dist-info", ".data"))}

        def diff(*extra: str) -> set[str]:
            listed = _selection_git(machinery, "diff", "--no-renames", "--name-only", "-z", *extra, base, head, "--")
            return set(os.fsdecode(listed).split("\0")) - {""}

        deleted = {path for path in diff("--diff-filter=D") if path.split("/", 1)[0] in tops}
        targets = (diff() & names) | deleted
        if not targets:
            return targets, {}
        shipped = {name: archive.read(name) for name in sorted(names) if name.endswith(".py")}
    for path in sorted(deleted):
        if path.endswith(".py"):
            shipped[path] = _selection_git(machinery, "show", f"{base}:{path}")
    return targets, shipped


def _select_product_tests(
    product: Path, targets: set[str], shipped: dict[str, bytes],
) -> tuple[list[str], int, int]:
    from lu_machinery.ci import components, pr_affected_tests

    if not targets:
        return [], 0, 0
    tracked = os.fsdecode(_selection_git(product, "ls-files", "-s", "-z", "--", "tests")).split("\0")
    regular = {entry.split("\t", 1)[1] for entry in tracked if entry
               and entry.split(" ", 1)[0] in {"100644", "100755"}
               and pr_affected_tests.TEST.fullmatch(entry.split("\t", 1)[1])}
    own = components.python_sources(product)
    # Product files take precedence, as the product root precedes site-packages.
    scan = components.scan_imports(
        {**shipped, **own}, set(components.tracked_paths(product)) | set(shipped), importers=regular,
    )
    unparsed = sorted(edge["path"] for edge in scan["unresolved_edges"] if edge["reason"] == "parse-error")
    if unparsed:
        raise CutError(f"cannot select affected tests from invalid Python sources: {unparsed!r}")
    direct, _shared, _indirect = pr_affected_tests.dependent_tiers(
        scan["file_edges"], scan["directory_edges"], targets, regular)
    readers = pr_affected_tests.text_references({path: own[path] for path in regular}, targets)
    imports = set(direct)
    return sorted(pr_affected_tests.safe_path(path) for path in imports | readers), len(imports), len(readers - imports)


def _needs_product_history(product: Path, selected: list[str]) -> bool:
    from lu_machinery.ci import split_tests

    history_list = product_tree_path(*split_tests.DEFAULT_HISTORY.parts, root=product).resolve()
    if not history_list.is_relative_to(product.resolve()):
        raise CutError("product CI history list must stay within the product checkout")
    try:
        history_tests = split_tests.read_list(history_list)
    except FileNotFoundError:
        # Products without a history manifest declare no history-dependent tests.
        return False
    return not set(selected).isdisjoint(history_tests)


def _product_test_marker() -> str:
    from lu_machinery.ci.pr_affected_tests import ADMISSION_MARKER

    return f"({ADMISSION_MARKER}) and not repo_wide"


def _only_repo_wide(source: bytes) -> bool:
    """Whether every test of a file carries ``repo_wide``, so :func:`_product_test_marker` leaves none to run.

    A file with any other test function, wherever it is defined, is kept.
    """
    def marked(nodes: Iterable[ast.expr]) -> bool:
        return any(isinstance(node, ast.Attribute) and node.attr == "repo_wide" for node in nodes)

    tree = ast.parse(source)
    marks = [node.value for node in tree.body if isinstance(node, ast.Assign)
             and any(isinstance(target, ast.Name) and target.id == "pytestmark" for target in node.targets)]
    if any(marked(value.elts if isinstance(value, (ast.List, ast.Tuple)) else [value]) for value in marks):
        return True
    tests = [marked(node.decorator_list) for node in ast.walk(tree)
             if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test")]
    return bool(tests) and all(tests)


def _runnable_product_tests(
    product: Path, targets: set[str], shipped: dict[str, bytes],
) -> tuple[list[str], int, int]:
    """:func:`_select_product_tests` without files whose every test the run deselects: pytest exits 5 on those alone."""
    selected, imports, reads = _select_product_tests(product, targets, shipped)
    return [path for path in selected if not _only_repo_wide((product / path).read_bytes())], imports, reads


def _consumer_selection(args: argparse.Namespace) -> int:
    try:
        if not all(re.fullmatch(r"[a-f0-9]{40}", sha) for sha in (args.base, args.head)):
            raise CutError("expected full machinery commit SHAs")
        targets, shipped = _wheel_targets(args.machinery, args.base, args.head, args.wheel)
        selected, imports, reads = _runnable_product_tests(args.product, targets, shipped)
        history = bool(selected) and _needs_product_history(args.product, selected)
    except (CutError, OSError, subprocess.SubprocessError, ValueError, zipfile.BadZipFile) as exc:
        print(f"consumer selection failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"tests": selected, "needs_history": history, "marker": _product_test_marker(),
                      "targets": len(targets), "imports": imports, "reads": reads}))
    return 0


def _check_changelog(args: argparse.Namespace) -> int:
    """Run ``unreleased_must_be_empty`` on one regular changelog file for CI Gate."""
    path: Path = args.path
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                print(f"check-changelog failed ({path}): not a regular file", file=sys.stderr)
                return 1
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                fd = -1
                text = handle.read()
        finally:
            if fd >= 0:
                os.close(fd)
        unreleased_must_be_empty(text)
    except (CutError, OSError, UnicodeError, ValueError) as exc:
        print(f"check-changelog failed ({path}): {exc}", file=sys.stderr)
        return 1
    print(f"CHANGELOG.md check passed: {path} Unreleased section is empty")
    return 0


def _dispatch_review(args: argparse.Namespace) -> int:
    """Record owner custody and dispatch one resolver-picked review of record for a release PR."""
    from lu_machinery.common.repo_root import primary_root, project_interpreter

    if type(args.pr) is not int or args.pr <= 0:
        print(f"dispatch-review failed: --pr must be a positive integer, got {args.pr!r}", file=sys.stderr)
        return 2
    if args.x_agent is not None and not _X_AGENT.fullmatch(args.x_agent):
        print(
            f"dispatch-review failed: --x-agent {args.x_agent!r} must be <agent>/<task-or-seat>, "
            f"for example {_x_agent_example()}",
            file=sys.stderr,
        )
        return 2
    try:
        bound = _bound_interpreters()
        host_python, runtime_python = bound if bound is not None else (project_interpreter(), None)
        primary = primary_root()
    except (CutError, OSError, RuntimeError, ValueError) as exc:
        print(f"dispatch-review failed: {exc}", file=sys.stderr)
        return 1

    def _run_in(work: Path) -> int:
        work.mkdir(parents=True, exist_ok=True)
        cut = Cut(
            work=work,
            dry_run=False,
            machinery_remote="",
            product_remote="",
            machinery_repo="",
            product_repo="",
            host_python=host_python,
            runtime_python=runtime_python,
            primary=primary,
            alert=False,
            x_agent=args.x_agent or "",
        )
        try:
            outcome = cut.start_release_pr_review(
                repo_spec=args.repo,
                pr_number=args.pr,
                kind=args.kind,
                decision_owner=args.decision_owner,
                review_profile=args.review_profile,
                reason=args.reason,
                resume=tuple(args.resume) if args.resume is not None else None,
                expected_head=args.expected_head,
            )
            if args.resume is not None:
                outcome = cut.complete_adoption_review(outcome)
        except ReviewDeferredError as exc:
            print(f"dispatch-review deferred: {exc}", file=sys.stderr)
            return os.EX_TEMPFAIL
        except (CutError, OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
            print(f"dispatch-review failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(asdict(outcome), sort_keys=True))
        if outcome.review_status == "waiting_ci":
            return EXIT_WAITING_CI
        return int(args.resume is not None and outcome.verdict != "APPROVED")

    if args.work is not None:
        return _run_in(args.work.absolute())
    with tempfile.TemporaryDirectory(prefix="lu-release-review-") as tmp:
        return _run_in(Path(tmp))


def _consumer_collection(args: argparse.Namespace) -> int:
    """The cut's consumer_collection, unchanged, for CI: the product environment stands in for the host's."""
    if args.work is not None:
        return _collect_in(args, args.work.absolute())
    with tempfile.TemporaryDirectory(prefix="lu-consumer-collection-") as temporary:
        return _collect_in(args, Path(temporary))


def _collect_in(args: argparse.Namespace, work: Path) -> int:
    work.mkdir(parents=True, exist_ok=True)
    if any(work.iterdir()):
        print(f"--work {work} must be empty", file=sys.stderr)
        return 2
    for name in ("home", "tmp"):
        (work / name).mkdir()
    product = args.product.absolute()
    # Not resolved: a venv interpreter is a symlink, and resolving it leaves the venv.
    cut = Cut(work=work, dry_run=True, machinery_remote="", product_remote="", machinery_repo="", product_repo="",
              host_python=args.product_python.absolute(), primary=product, alert=False, x_agent="",
              built=args.version)
    try:
        cut.consumer_collection(args.python.absolute(), product)
    except (CutError, OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
        cut.say(f"FAILED at {cut.step}: {exc}")
        return 1
    return 0


def _adopt_snapshot(args: argparse.Namespace) -> int:
    """The cut's refresh_adopt_snapshot, unchanged, for CI: the candidate snapshot before consumer tests."""
    if args.work is not None:
        return _adopt_snapshot_in(args, args.work.absolute())
    with tempfile.TemporaryDirectory(prefix="lu-adopt-snapshot-") as temporary:
        return _adopt_snapshot_in(args, Path(temporary))


def _adopt_snapshot_in(args: argparse.Namespace, work: Path) -> int:
    work.mkdir(parents=True, exist_ok=True)
    if any(work.iterdir()):
        print(f"--work {work} must be empty", file=sys.stderr)
        return 2
    for name in ("home", "tmp"):
        (work / name).mkdir()
    # The cut installs its overlay from work/wheelhouse; link the caller's wheelhouse into that layout.
    (work / "wheelhouse").symlink_to(args.wheelhouse.absolute(), target_is_directory=True)
    product = args.product.absolute()
    # Not resolved: a venv interpreter is a symlink, and resolving it leaves the venv.
    cut = Cut(work=work, dry_run=True, machinery_remote="", product_remote="", machinery_repo="", product_repo="",
              host_python=args.product_python.absolute(), primary=product, alert=False, x_agent="",
              built=args.version)
    cut.publisher_python = args.python.absolute()
    cut._consumer_lock = args.consumer_lock.absolute()
    try:
        output = cut.refresh_adopt_snapshot(product)
    except (CutError, OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
        cut.say(f"FAILED at {cut.step}: {exc}")
        return 1
    if output is None:
        cut.say("the product configures no adoption snapshot; nothing refreshed")
    return 0


def _release_remote(flag: str, remote: str | None, row: Mapping[str, object]) -> str | None:
    """The Git remote a release override names, admitted only as a local path or the row's active GitHub origin.

    A live destination is an allowlist, and Git receives exactly what was checked: an existing local path
    (fixtures, mirrors), or a ``file://`` URI naming one with no remote host, becomes the absolute ``file://`` URI
    of that path, so neither the subprocess's working directory nor Git's URL and remote-name parsing can pick
    another destination. Otherwise it must be one of the row's active-slug origins (``canonical_origins``; ASCII,
    owner/name in any case), returned in its canonical spelling. Any other remote, including an inactive slug or
    another host, refuses.
    """
    from urllib.parse import unquote, urlsplit

    from lu_machinery.common.git_credentials import canonical_origins

    if not remote:
        return remote
    if remote.casefold().startswith("file:"):
        parts = urlsplit(remote)
        local = Path(unquote(parts.path)) if parts.scheme == "file" and parts.netloc in {"", "localhost"} else None
        if local is None or not local.is_absolute() or parts.query or parts.fragment or not local.exists():
            raise CutError(f"{flag} is a file URI that names no existing local path")
        return local.resolve().as_uri()
    if Path(remote).exists():
        return Path(remote).resolve().as_uri()
    key = row.get("key")
    if remote.isascii():
        for origin in canonical_origins(dict(row), key=key if isinstance(key, str) else None):
            if remote.casefold() == origin.casefold():
                return origin
    raise CutError(f"{flag} is neither a local path nor an origin of its repository's active GitHub slug")


def _bound_interpreters() -> tuple[Path, Path] | None:
    """``(products[default_product].python, runtime.python)`` from a validated host binding.

    ``None`` only when no binding exists and none is named; any other binding failure refuses the cut, so a
    bound host never falls back to ``project_interpreter()`` and its interpreter variables.
    """
    try:
        context = host_context.load_host_context(role="all")
    except host_context.HostContextError as error:
        if error.code == "missing_context" and host_context.CONTEXT_ENV not in os.environ:
            return None
        raise CutError(f"host context invalid ({error.code}): {error}") from error
    if not isinstance(context, host_context.HostContext):
        raise CutError("host context requires a full host binding")
    return context.products[context.default_product].python, context.runtime.python


def _archive_failure(work: Path, destination: Path) -> None:
    """Keep only files the cut writes as evidence. Never descend into a checkout or follow a link."""
    task_scratch._verify_private_dir(work, what="release work")
    destination.mkdir(mode=0o700)
    # A rejected or timed-out push may already have reached the remote. Its
    # exact PR body is the recovery receipt for opening the missing PR.
    files = [work / name for name in (
        "cut.log", "markers.log", "product-affected.xml", "product-key-tests.xml", "post-release-body.md",
    )]
    for folder in work.iterdir():
        if not stat.S_ISDIR(folder.lstat().st_mode):
            continue
        if folder.name == "ci-evidence":
            files.append(folder / "ci-gate-evidence.json")
        elif re.fullmatch(r"github-proof-receipt-[0-9]+", folder.name):
            files.append(folder / f"{release_proofs.RECEIPT_ARTIFACT}.json")
        elif folder.name == "release-reviews":
            files.extend(folder.glob("*.closeout.json"))
    for source in files:
        try:
            info = source.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            continue
        target = destination / source.relative_to(work)
        target.parent.mkdir(mode=0o700, exist_ok=True)
        # Both directories are on the same filesystem. Even on a full disk the log
        # need not be copied, and a failed export leaves the source intact.
        os.link(source, target, follow_symlinks=False)
    print(f"release evidence: {destination}")


def _archive_managed_failure(work: Path) -> None:
    root = work.parents[2]
    archive = root / _CUT_TASK_ID
    for folder in (archive, archive / "evidence"):
        folder.mkdir(mode=0o700, exist_ok=True)
        task_scratch._verify_private_dir(folder, what="release evidence directory")
    destination = archive / "evidence" / work.parent.name
    if destination.exists():
        # A previous export may have succeeded before removal failed. Never replace it.
        destination = destination.with_name(f"{destination.name}-{secrets.token_hex(6)}")
    _archive_failure(work, destination)


def _recover_old_cuts(root: Path) -> None:
    # Even under pressure the newest write must be strictly more than an hour old.
    age = math.nextafter(3600.0, math.inf)
    report = task_scratch.recover_orphans(
        root=root, apply=True, preserved_task_id=_CUT_TASK_ID, min_age_s=age, pressure_min_age_s=age,
        before_remove=_archive_managed_failure,
    )
    for entry in report["entries"]:
        if entry["action"] == "error":
            raise task_scratch.TaskScratchError(f"recovery of {entry['name']} failed: {entry['reason']}")


def _discard_caller_work(work: Path, *, keep_home: bool) -> None:
    """Only for a validated --work. Leave the caller's directory and any pre-existing home."""
    fd = os.open(work, task_scratch._DIR_OPEN_FLAGS)
    try:
        for name in os.listdir(fd):
            if name == "evidence" or (name == "home" and keep_home):
                continue
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                task_scratch._remove_invocation_dir(
                    fd, name, namespace=work, expected_dev=info.st_dev, expected_ino=info.st_ino,
                )
            else:
                os.unlink(name, dir_fd=fd)
    finally:
        os.close(fd)


def _run(args: argparse.Namespace) -> int:
    from lu_machinery.common.git_credentials import SelectorError, active_slug
    from lu_machinery.common.repo_root import (
        MachineryConfigError,
        configured_state_root,
        primary_root,
        project_interpreter,
        state_root,
    )
    from lu_machinery.dispatcher.git import resolve_repo

    dry_run = getattr(args, "dry_run", False)
    skip_canary = getattr(args, "skip_canary", False)
    if (
        not dry_run
        and not (args.command == "pre-cut" and skip_canary)
        and os.environ.get("LEARN_UKRAINIAN_DISPATCH_TASK_ID")
    ):
        print("cut, post-release, and live pre-cut canary run on the host, outside a dispatched worker; use --dry-run here",
              file=sys.stderr)
        return 2

    machinery_checkout, machinery = resolve_repo("machinery")
    _, product = resolve_repo()
    try:
        # Each row is cut, cloned and published at its active slug; a dual-slug row needs the host selector.
        machinery_repo, selector = active_slug(machinery, key=machinery.get("key"))
        product_repo, _ = active_slug(product, key=product.get("key"))
        machinery_override = _release_remote("--machinery-remote", args.machinery_remote, machinery)
        product_override = _release_remote("--product-remote", args.product_remote, product)
    except CutError as exc:
        print(f"release cut refused: {exc}", file=sys.stderr)
        return 1
    except (SelectorError, ValueError, OSError) as exc:
        print(f"release cut refused: fleet repository selector: {exc}", file=sys.stderr)
        return 1
    try:
        bound = _bound_interpreters()
    except CutError as exc:
        print(f"release cut refused: {exc}", file=sys.stderr)
        return 1
    host_python, runtime_python = bound if bound is not None else (project_interpreter(), None)
    try:
        machinery_milestone = configured_release_milestone(machinery, repo_label=f"machinery ({machinery_repo})")
        product_milestone = configured_release_milestone(product, repo_label=f"product ({product_repo})")
        machinery_release_issue = configured_release_issue(machinery, repo_label=f"machinery ({machinery_repo})")
        product_release_issue = configured_release_issue(product, repo_label=f"product ({product_repo})")
    except CutError as exc:
        print(f"release cut refused: {exc}", file=sys.stderr)
        return 1
    with ExitStack() as cleanup:
        try:
            root = state_root() if args.work is None else configured_state_root()
            if root is not None:
                root = root.resolve()
            if root is not None and args.command in ("cut", "pre-cut"):
                _recover_old_cuts(root)
            scratch = None if args.work is not None else task_scratch.allocate(_CUT_TASK_ID, root=root)
        except (MachineryConfigError, OSError, task_scratch.TaskScratchError) as exc:
            print(f"release cut refused: cannot allocate work directory: {exc}", file=sys.stderr)
            return 1
        if scratch is not None:
            cleanup.callback(scratch.preserve)
        work = scratch.payload_dir if scratch is not None else args.work.absolute()
        work.mkdir(parents=True, exist_ok=True)
        if work.is_symlink() or any(path.name != "home" or path.is_symlink() for path in work.iterdir()):
            print(f"--work {work} must be empty", file=sys.stderr)
            return 2
        keep_home = (work / "home").exists()
        for name in ("home", "tmp"):
            (work / name).mkdir(exist_ok=True)
        cut = Cut(work=work, dry_run=dry_run,
                  machinery_remote=machinery_override or f"https://github.com/{machinery_repo}.git",
                  product_remote=product_override or f"https://github.com/{product_repo}.git",
                  machinery_repo=machinery_repo, product_repo=product_repo, host_python=host_python,
                  runtime_python=runtime_python, primary=primary_root(), alert=not args.no_alert,
                  x_agent=getattr(args, "x_agent", "") or "",
                  adopt_pr=getattr(args, "adopt_pr", None),
                  product_commit=getattr(args, "product_commit", None),
                  machinery_milestone=machinery_milestone, product_milestone=product_milestone,
                  machinery_release_issue=machinery_release_issue, product_release_issue=product_release_issue,
                  scheduled=bool(getattr(args, "scheduled", False)),
                  now=getattr(args, "now", None),
                  windows=getattr(args, "windows_utc", SCHEDULED_RELEASE_WINDOWS_UTC),
                  product_tests_mode=getattr(args, "product_tests", "auto"),
                  github_proof_shards=getattr(args, "github_shards", release_proofs.DEFAULT_SHARDS),
                  proof_run_id=getattr(args, "proof_run_id", None),
                  reuse_pre_cut=not bool(getattr(args, "no_reuse_pre_cut", False)),
                  skip_canary_preflight=bool(args.command == "pre-cut" and skip_canary),
                  cut_lock_path=getattr(args, "cut_lock_path", None))
        cut.say(f"work directory {work}")
        selector_line = ("fleet_repo_selector: " + json.dumps(selector.receipt(machinery.get("key")), sort_keys=True)
                         if selector is not None else "")
        return _finish_cut(cut, args.command, scratch, args=args, checkout=machinery_checkout,
                           selector_line=selector_line, keep_home=keep_home)


def _finish_cut(
    cut: Cut,
    command: str,
    scratch: task_scratch.TaskScratch | None,
    *,
    args: argparse.Namespace | None = None,
    checkout: Path | None = None,
    selector_line: str = "",
    keep_home: bool = False,
) -> int:
    work = cut.work
    if scratch is not None:
        cut.failure_evidence = scratch.namespace.parent / _CUT_TASK_ID / "evidence" / scratch.invocation_id
    elif checkout is not None:
        cut.failure_evidence = work / "evidence"
    # One alert key per attempt: a redelivery of this attempt's alert deduplicates, while a later attempt
    # failing at the same head and step still reports (cut097: idempotency_key_reused_with_different_payload).
    attempt = secrets.token_hex(6)
    try:
        if checkout is not None:
            if command in ("cut", "pre-cut"):
                cut.check_capacity(checkout)
            name, email = (cut.git(checkout, "config", "--get", key, check=False) for key in ("user.name", "user.email"))
            if name and email:
                cut.git_identity = ("-c", f"user.name={name}", "-c", f"user.email={email}")
        if selector_line:
            cut.say(selector_line)
            cut._append_cut_log(selector_line)
        if command == "post-release":
            result = open_post_release(cut)
        elif command == "pre-cut":
            result = execute_pre_cut(
                cut,
                skip_github=bool(getattr(args, "skip_github", False)),
                skip_canary=bool(getattr(args, "skip_canary", False)),
                if_runtime_changes=bool(getattr(args, "if_runtime_changes", False)),
            )
        else:
            result = execute(cut)
    except CutNotAdmittedError as exc:
        cut.say(f"DEFERRED at {cut.step}: {exc}")
        try:
            cut.alert_cto(f"release-cut DEFERRED ({'dry run' if cut.dry_run else 'cut'}) at {cut.step}: {exc}\n"
                          f"main {cut.head or 'unknown'}; nothing was built and no version was used.",
                          f"release-cut-{cut.head or 'nohead'}-{'dry' if cut.dry_run else 'cut'}-{cut.step}-deferred-{attempt}")
        except (CutError, OSError, subprocess.SubprocessError) as alert_exc:
            print(f"alert to {ALERT_RECIPIENT} failed: {alert_exc}", file=sys.stderr)
        try:
            if scratch is not None:
                scratch.remove()
            elif checkout is not None:
                _discard_caller_work(work, keep_home=keep_home)
        except (OSError, task_scratch.TaskScratchError) as cleanup_exc:
            cut.say(f"FAILED at work cleanup of a refused cut: {cleanup_exc}; work directory: {work}")
            return 1  # another try would leave another directory
        return EXIT_NOT_ADMITTED
    except (CutError, OSError, subprocess.SubprocessError, ValueError, KeyError, KeyboardInterrupt) as exc:
        failed_step = cut.step
        cause = f"{failed_step}: {exc}"
        deferred = isinstance(exc, CutDeferredError)
        status = "DEFERRED" if deferred else "FAILED"
        cut.say(f"{status} at {cause}")
        holders = ""
        if isinstance(exc, CutDeferredError):
            cut.say("release-cut deferred: " + json.dumps(exc.deferred.to_dict(), sort_keys=True))
            holders = f"blocking holder(s): {exc.deferred.holder_summary()}\n"
        if cut.tag_pushed and not cut.dry_run:
            try:
                cleanup = cut.clean_up(failed_step)
            except (CutError, OSError, subprocess.SubprocessError, ValueError, KeyError) as error:
                cleanup = f"remote state unreadable ({error}); nothing withdrawn"
            cut.say(f"cleanup: {cleanup}")
            cause += f"; {cleanup}"
        evidence = cut.failure_evidence or work
        try:
            cut.alert_cto(f"release-cut {status} ({'dry run' if cut.dry_run else 'cut'}) at {cause}\n"
                          f"{holders}main {cut.head or 'unknown'}; evidence directory {evidence} (cut.log).",
                          f"release-cut-{cut.head or 'nohead'}-{'dry' if cut.dry_run else 'cut'}-{failed_step}-"
                          f"{'deferred-' if deferred else ''}{attempt}")
        except (CutError, OSError, subprocess.SubprocessError) as alert_exc:
            print(f"alert to {ALERT_RECIPIENT} failed: {alert_exc}", file=sys.stderr)
        try:
            cut._append_cut_log(f"{status} at {cause}")
        except OSError as log_exc:
            print(f"cannot append the final cut log line: {log_exc}", file=sys.stderr)
        try:
            if scratch is not None:
                scratch.verify_identity()
                _archive_managed_failure(work)
                scratch.remove()
            elif checkout is not None:
                _archive_failure(work, evidence)
                _discard_caller_work(work, keep_home=keep_home)
        except (OSError, task_scratch.TaskScratchError) as cleanup_exc:
            cut.say(f"FAILED at work cleanup: {cleanup_exc}; work directory: {work}")
            deferred = False
        if isinstance(exc, KeyboardInterrupt):
            raise
        return test_slots.EXIT_REFUSED if deferred else 1
    if result == 0 and scratch is not None:
        try:
            state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "lu-release-cut"
            state.mkdir(parents=True, exist_ok=True)
            stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%S%fZ")
            log = state / f"{cut.version or cut.head or 'unknown'}-{stamp}.log"
            with (work / "cut.log").open("rb") as source, log.open("xb") as destination:
                shutil.copyfileobj(source, destination)
            scratch.remove()
            print(f"release log: {log}")
        except (OSError, task_scratch.TaskScratchError) as exc:
            print(f"release completed but work cleanup failed: {exc}; work directory: {work}", file=sys.stderr)
            return 1
    return result


def open_post_release(cut: Cut, *, product_commit: str | None = None) -> int:
    """Open the post-release PR for the newest promoted tag on main after adoption merges.

    Requires the newest tag to be a promoted full release and verifies the merged product
    adoption PR and its ``uv.lock`` against release provenance before writing the PR, so
    manual recovery cannot open a premature version bump or drop the consumer pin update.
    Yanked pre-release rollbacks stay on ``Cut.clean_up()`` -> ``Cut.post_release(yanked=True)``.
    """
    resolved_commit = product_commit if product_commit is not None else cut.product_commit
    if resolved_commit is not None and not _SHA40.fullmatch(resolved_commit):
        raise CutError(f"post-release --product-commit requires a full 40-char commit SHA, got {resolved_commit!r}")
    cut.report_release_milestones(include_adopt=False)
    pub_argv, pub_env = cut.publisher_invocation()
    prefix = f"PYTHONPATH={shlex.quote(pub_env['PYTHONPATH'])} " if "PYTHONPATH" in pub_env else ""
    cut.say(f"post-release publisher: {prefix}{shlex.join(str(part) for part in pub_argv)}")
    clone = cut.work / "machinery"
    cut.run(["git", "clone", "--quiet", "--no-checkout", cut.machinery_remote, clone], timeout=900)
    head = cut.git(clone, "rev-parse", "refs/remotes/origin/main^{commit}")
    tag = cut.git(clone, "describe", "--tags", "--abbrev=0", "--match", _TAG_GLOB, head)
    cut.head = cut.git(clone, "rev-parse", f"{tag}^{{commit}}")
    cut.version = tag.removeprefix("v")
    verified_commit, verified_adopt_pr = cut.verify_merged_adoption_for_post_release(
        expected_commit=resolved_commit,
        expected_adopt_pr=cut.adopt_pr,
    )
    cut.adopt_pr = verified_adopt_pr
    previous = cut.git(clone, "describe", "--tags", "--abbrev=0", "--match", _TAG_GLOB, f"{tag}^")
    cut.previous = previous.removeprefix("v")
    baseline = cut.last_full_release(clone, previous)
    cut.baseline = baseline.removeprefix("v")
    titles = cut.git(clone, "log", "--first-parent", "--format=%s", f"{baseline}..{tag}").splitlines()
    cut.post_release(
        release_notes(titles, cut.machinery_repo),
        product_commit=verified_commit,
        commit_kind="merged_adoption",
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
