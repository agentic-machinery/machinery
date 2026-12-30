"""GitHub transport: REST-first, conditional disk cache, and bounded budgets.

All GitHub I/O belongs here. Publishing admission still belongs to
``scripts.publish``; this module does not grant permission to publish.
Conditional GETs follow GitHub's documented ETag protocol. Only GET and HEAD may retry once on connection loss.
Only fully modelled argv/JSON fields translate; other commands retain their
native gh semantics through the same bounded, colour-safe process transport.
Stale JSON reads require allow_stale=True; binary responses are never cached.
Refetchable response rows expire at seven days since their last successful response
or 304 validation. Transactions prune across all scopes to at most 64 MiB of
logical body bytes plus persisted header UTF-8 bytes, oldest validation first,
then scope/key ascending. Oversized responses are returned without retention.
These bounds never prune budgets or compact SQLite's allocated file. Records
whose stored types/headers cannot identify a response are retained untouched.
A cache file SQLite reports as damaged is set aside and rebuilt empty. Every
non-landing call is counted per caller, pool and outcome (sent, cache hit, refused) in
the cache's ``usage`` table (``lu_machinery.common.github_usage``).

Every request path (REST, injected transports and native gh) is normalized once
(``_normalize``) and admitted by one decision, ``_refusal``. Only GitHub's own
Retry-After hold refuses a call that lands a PR; every local refusal is
``github_rate_limited`` (exit 75) with a typed reason and the ``reset_at`` before which
admission will not admit that call again. A body is read only when that
decision depends on it, whatever its size: it is captured once and exactly those bytes
are sent. One that cannot be captured is refused before any send as
``github_invalid_request`` with a typed reason, never classified by guess.
"""

from __future__ import annotations

import contextvars
import email.utils
import hashlib
import http.client
import io
import itertools
import json
import logging
import math
import os
import re
import select
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import unicodedata
from collections import deque
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus, urlencode, urljoin, urlsplit

from lu_machinery import state_paths
from lu_machinery.common import github_usage, json_depth
from lu_machinery.common.commit_id import is_commit_id
from lu_machinery.common.repo_root import configured_host_state_root, machinery_path, state_root

# Deepest JSON this module reads (json_depth): request and response bodies.
_JSON_MAX_DEPTH = 512

CACHE_TTL_SECONDS = 7 * 24 * 60 * 60
CACHE_MAX_BYTES = 64 * 1024 * 1024
CACHE_MAX_BODY_BYTES = 2 * 1024 * 1024
# Only identifiable response rows participate in maintenance and reuse. CASE
# prevents malformed headers from making JSON functions abort the transaction.
_CACHE_RESPONSE = """typeof(scope)='text' AND typeof(key)='text'
    AND typeof(body) IN ('blob','text') AND typeof(headers)='text'
    AND typeof(at) IN ('real','integer') AND at>=0 AND at<1e999
    AND CASE WHEN json_valid(headers) THEN json_type(headers)='object'
        AND coalesce(json_extract(headers,'$._github_binary'),0)=0 ELSE 0 END"""
_CACHE_BYTES = "length(CAST(body AS BLOB))+length(CAST(headers AS BLOB))"
CACHE_SCHEMA = (
    "CREATE TABLE cache (scope TEXT, key TEXT, body BLOB, headers TEXT, at REAL, PRIMARY KEY(scope,key))",
    "CREATE TABLE budget (scope TEXT, resource TEXT, remaining INTEGER, reset INTEGER, PRIMARY KEY(scope,resource))",
    f"CREATE INDEX cache_retention ON cache(at,scope,key,{_CACHE_BYTES}) WHERE {_CACHE_RESPONSE}",
)

CALLS_PER_MINUTE = 60
PACE_STALL_SECONDS = 65  # not-a-parameter: max wait without queue progress before refusing (#3170)
"""How long the pacing queue may sit without advancing before refusing with reason ``pacing``."""
PACE_SHORT_LIMIT_SECONDS = 100  # not-a-parameter: AC-03 short caller time_limit threshold (#3170)
"""Callers with a remaining ``time_limit`` below this keep live-capacity admission without queueing."""
RESERVE = 10
"""GraphQL and search pools: a non-landing call is refused at or below this many remaining."""
LANDING_RESERVE = 500
"""Core pool: below this many remaining, what is left is kept for calls that land a PR."""
DEFAULT_BACKGROUND_CORE_FLOOR = 1500
"""Recommended shared core headroom floor for background pollers, preserving quota for interactive and release callers."""
DEFAULT_CALLER_WINDOW_SECONDS = 3600.0
"""Default rolling window length for a :class:`CallerBudget`."""
BUDGET_RESET_HORIZON_SECONDS = 2 * 60 * 60
"""GitHub resets a primary window within an hour. A stored primary reset further ahead than this is not a budget.

Retry-After expiries are not primary windows. :func:`_observation_reset_ignored` keeps them.
"""
MAX_BUDGET_REMAINING = 15_000
"""Inclusive ceiling for a plausible remaining count. GitHub's highest published primary limit is 15_000."""
_IMPLAUSIBLE_RESET_LOGGED = False
REFUSAL_REASONS = frozenset({"retry_after", "secondary_hold", "core_below_landing_reserve", "pool_exhausted", "pacing"})
"""The closed set of reasons; every local refusal names exactly one."""
SPILL_BYTES = 8 * 1024 * 1024
"""Most bytes a spool (:func:`_spool`) keeps in memory before it moves to a private temporary file.

It never limits a request: a body of any size is captured and sent whole.
"""
PREPARATION_ERRORS = frozenset({"body_unreadable", "body_not_replayable", "invalid_body_type"})
"""The closed set of reasons a request whose admission needs its body is refused before any send."""
ANSI = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]")
# One response's status line and headers as ``gh api --include`` frames them, within the
# limits ``http.client`` reads headers with: lines of at most 65536 bytes, at most 100 headers.
_FRAME_LINE, _FRAME_HEADERS = 65536, 100
_FRAME_BYTES = (_FRAME_HEADERS + 2) * (_FRAME_LINE + 2)


class GitHubInvalidHost(ValueError):
    """A host cannot safely identify a GitHub credential or budget scope."""


def canonical_host(value: str) -> str:
    """Canonical ASCII authority from a host or URL, without userinfo/default port.

    Reject parser/browser ambiguities before parsing can discard characters.
    Non-default ports remain part of the authority, including for GHES.
    """
    if not isinstance(value, str) or not value or "\\" in value or any(ord(c) <= 32 or ord(c) == 127 for c in value):
        raise GitHubInvalidHost("invalid GitHub host")
    try:
        parsed = urlsplit(value if "://" in value or value.startswith("//") else "//" + value)
        if not parsed.netloc.isascii():
            raise ValueError
        host = (parsed.hostname or "").lower().removesuffix(".")
        if not host or host.endswith(".") or "%" in host or any(label.startswith("xn--") for label in host.split(".")):
            raise ValueError
        port = parsed.port
    except ValueError:
        raise GitHubInvalidHost("invalid GitHub host") from None
    if ":" in host:
        host = "[" + host + "]"
    default_port = 80 if parsed.scheme == "http" else 443
    return host if port is None or port == default_port else f"{host}:{port}"


def colour_safe_environment(env=None):
    result = dict(os.environ if env is None else env)
    for key in ("FORCE_COLOR", "CLICOLOR_FORCE", "GH_FORCE_TTY"):
        result.pop(key, None)
    result.update(NO_COLOR="1", GH_PAGER="cat", GH_PROMPT_DISABLED="1")
    return result


@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: bytes


@dataclass
class Result:
    value: Any = None
    status: int = 200
    stale: bool = False
    age_seconds: float = 0
    error: str | None = None
    reset_at: int | None = None
    headers: dict[str, str] = field(default_factory=dict)
    reason: str | None = None
    # The response carried no body. ``value`` cannot say so: a missing document and JSON null both read as None.
    empty_body: bool = False
    # Validated identity (pr_number, pr_url) of a PR already created before a post-create failure.
    created_pr: dict[str, Any] | None = None

    def require_fresh(self):
        if self.error == "github_rate_limited" or self.stale:
            raise GitHubRateLimited(self.reset_at, self.reason, created_pr=self.created_pr)
        if self.error:
            raise RuntimeError(self.error)
        return self.value


# The most recent refusal in this context, as (reset_at, reason).
_LAST_REFUSAL = contextvars.ContextVar("github_last_refusal", default=None)
# The working directory of the ``run`` call in progress, as (client, cwd). It is the call's own: the
# client object stays as it was, and a nested or concurrent call (its own context) binds its own.
_CALL_CWD = contextvars.ContextVar("github_call_cwd", default=None)


def _cwd(client):
    """The directory ``client`` resolves the repository, input files and native gh from in this call."""
    bound = _CALL_CWD.get()
    return bound[1] if bound is not None and bound[0] is client else client.cwd


class GitHubRateLimited(RuntimeError):
    code = "github_rate_limited"

    def __init__(self, reset_at, reason=None, *, created_pr: dict[str, Any] | None = None):
        if reason is None:
            # Adapters re-raise a refusal from its reset alone; keep that refusal's reason.
            last = _LAST_REFUSAL.get()
            reason = last[1] if last is not None and last[0] == reset_at else None
        self.reset_at, self.reason = reset_at, reason
        self.created_pr = dict(created_pr) if isinstance(created_pr, dict) and created_pr else None
        extra = ""
        if self.created_pr:
            if "pr_number" in self.created_pr:
                extra += f" pr_number={self.created_pr['pr_number']}"
            if "pr_url" in self.created_pr:
                extra += f" pr_url={self.created_pr['pr_url']}"
        super().__init__(f"github_rate_limited reset_at={reset_at}" + (f" reason={reason}" if reason else "") + extra)


def _limited(reason, reset_at, **observation):
    """Build every rate-limit result this client originates; remember its reason for re-raising adapters."""
    if reason not in REFUSAL_REASONS:
        raise AssertionError(f"untyped GitHub refusal reason: {reason!r}")
    _LAST_REFUSAL.set((reset_at, reason))
    run = _OPTIONAL_RUN.get()
    if run is not None and run.refusal is None:
        run.refusal = (reason, reset_at)
    if observation.get("stale"):
        return Result(reset_at=reset_at, reason=reason, **observation)
    return Result(status=429, error="github_rate_limited", reset_at=reset_at, reason=reason)


class GitHubUnpreparedRequest(RuntimeError):
    """Admission needed a request body this client cannot read exactly; nothing was sent."""

    code = "github_invalid_request"

    def __init__(self, reason):
        if reason not in PREPARATION_ERRORS:
            raise AssertionError(f"untyped GitHub preparation error: {reason!r}")
        self.reason = reason
        super().__init__(f"github_invalid_request reason={reason}")


def _unprepared(reason):
    """The result of a request refused before any send because admission could not read its body."""
    if reason not in PREPARATION_ERRORS:
        raise AssertionError(f"untyped GitHub preparation error: {reason!r}")
    return Result(status=400, error=GitHubUnpreparedRequest.code, reason=reason)


def refusal_of(observed, *, injected=False):
    """The typed refusal a client result, completed process or process error carries, else ``None``.

    Adapters re-raise this instead of a generic failure. A command runner the caller
    injected in place of the client may only serialize the refusal (exit 75, the detail on
    stdout or stderr); that is read only when ``injected``, so an unrelated process's exit
    75 is never taken for the client's refusal.
    """
    result = observed if isinstance(observed, Result) else getattr(observed, "github_result", None)
    if isinstance(result, Result):
        return (
            GitHubRateLimited(result.reset_at, result.reason, created_pr=result.created_pr)
            if result.error == "github_rate_limited"
            else None
        )
    if not injected or getattr(observed, "returncode", None) != 75:
        return None
    for stream in (getattr(observed, "stdout", None), getattr(observed, "stderr", None)):
        try:
            detail = json_depth.loads(stream, max_depth=_JSON_MAX_DEPTH)
        except (TypeError, ValueError):
            continue
        if isinstance(detail, dict) and detail.get("error") == "github_rate_limited":
            reason = detail.get("reason")
            reset = detail.get("reset_at")
            created_pr = created_pr_detail({"number": detail.get("pr_number"), "html_url": detail.get("pr_url")})
            return GitHubRateLimited(
                reset if type(reset) is int else None,
                reason if reason in REFUSAL_REASONS else None,
                created_pr=created_pr or None,
            )
    return None


# --- admission: one decision for every request path ---------------------------------------
#
# Holds share the budget table with GitHub's pool observations. Only GitHub's own Retry-After
# holds, every pool of a credential ("retry_after"). A primary-limit 403 or 429 is a pool
# observation (remaining 0 until GitHub's reset), never a hold: ordinary calls honour it and
# landing calls do not. "secondary" is this client's own inference (gh stderr, a limit response
# without Retry-After); it never refuses a landing call.
_AUTHENTIC_HOLD = "retry_after"
_SYNTHETIC_HOLD = "secondary"
_FLOORED_POOLS = frozenset({"graphql", "search", "code_search"})
SECONDARY_HOLD_SECONDS = 60
"""How long an inferred secondary hold lasts: GitHub's documented minimum wait for a secondary
limit that names neither a Retry-After nor an exhausted primary pool."""
REENTRY_JITTER_SECONDS = 120
"""Most seconds an optional run (:func:`timer`) waits past a hold's or pool's reset before it sends again."""


@dataclass
class _OptionalRun:
    """One optional job's run (:func:`timer`): its re-entry offset and the refusal that deferred it."""

    jitter: int
    refusal: tuple | None = None


# The optional run in progress, else ``None``: ordinary calls of every other caller are not deferred.
_OPTIONAL_RUN = contextvars.ContextVar("github_optional_run", default=None)


class CallerBudget:
    """Thread-safe per-caller rolling-window REST ``core`` budget and shared-pool headroom floor.

    ``304 Not Modified`` conditional revalidations do not consume GitHub's core quota and therefore
    release their reservation without charging the window. Ordinary ``core`` requests are refused
    locally before hitting the network once either ``max_core_calls`` charged calls are spent in
    the rolling window or the shared ``core`` pool's remaining quota drops below
    ``core_headroom_floor``. Landing and exempt calls are never refused by a caller budget.
    """

    def __init__(
        self,
        *,
        max_core_calls: int | None = None,
        window_seconds: float = DEFAULT_CALLER_WINDOW_SECONDS,
        core_headroom_floor: int = LANDING_RESERVE,
        strict_headroom_floor: bool = True,
        name: str = "caller",
    ) -> None:
        if max_core_calls is not None and (type(max_core_calls) is not int or max_core_calls < 0):
            raise ValueError("invalid caller max_core_calls")
        if (
            type(window_seconds) not in (int, float)
            or not math.isfinite(window_seconds)
            or window_seconds <= 0
        ):
            raise ValueError("invalid caller budget window_seconds")
        if type(core_headroom_floor) is not int or core_headroom_floor < 0:
            raise ValueError("invalid caller core_headroom_floor")
        self.max_core_calls = max_core_calls
        self.window_seconds = float(window_seconds)
        self.core_headroom_floor = core_headroom_floor
        self.strict_headroom_floor = bool(strict_headroom_floor)
        self.name = name
        self._lock = threading.Lock()
        self._charged: deque[float] = deque()
        self._in_flight = 0
        self._refusals = 0
        # Most conservative observed shared core (remaining, reset) for active window, updated under lock.
        self._observed_core: tuple[int, int] | None = None

    def effective_core_floor(self) -> int:
        return max(LANDING_RESERVE, self.core_headroom_floor)

    def refusal_count(self) -> int:
        with self._lock:
            return self._refusals

    def note_refusal(self) -> None:
        with self._lock:
            self._refusals += 1

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._charged and self._charged[0] <= cutoff:
            self._charged.popleft()
        if self._observed_core is not None and self._observed_core[1] <= now:
            self._observed_core = None

    def _merged_core_locked(self, observed_core: tuple[int, int] | None, now: float) -> tuple[int, int] | None:
        """Merge SQLite's core observation with this process's most conservative active observation."""
        active_obs = observed_core if observed_core is not None and observed_core[1] > now else None
        local = self._observed_core if self._observed_core is not None and self._observed_core[1] > now else None
        if active_obs is None:
            return local
        if local is None:
            return active_obs
        if active_obs[1] > local[1]:
            return active_obs
        if active_obs[1] < local[1]:
            return local
        return (min(active_obs[0], local[0]), active_obs[1])

    def _headroom_refusal_locked(self, observed_core: tuple[int, int] | None, now: float) -> tuple[str, int] | None:
        merged = self._merged_core_locked(observed_core, now)
        if merged is None:
            return None
        remaining, reset = merged
        floor = self.effective_core_floor()
        if self.strict_headroom_floor:
            # Preserve at least `floor` remaining AFTER accounting for in-flight requests and this call.
            if remaining - self._in_flight <= floor:
                return ("core_below_landing_reserve", reset)
        elif remaining - self._in_flight < floor:
            return ("core_below_landing_reserve", reset)
        return None

    def _reset_at_locked(self, now: float) -> int:
        if self._charged:
            return max(int(now) + 1, math.ceil(self._charged[0] + self.window_seconds))
        if self.max_core_calls == 0:
            return math.ceil(now + self.window_seconds)
        return int(now) + 1

    def charged_count(self, now: float | None = None) -> int:
        now = time.time() if now is None else now
        with self._lock:
            self._prune_locked(now)
            return len(self._charged)

    def peek_refusal(self, now: float, *, observed_core: tuple[int, int] | None = None) -> tuple[str, int] | None:
        with self._lock:
            self._prune_locked(now)
            headroom = self._headroom_refusal_locked(observed_core, now)
            cap: tuple[str, int] | None = None
            if self.max_core_calls is not None and len(self._charged) + self._in_flight >= self.max_core_calls:
                cap = ("pool_exhausted", self._reset_at_locked(now))
            if headroom is not None and cap is not None:
                return (headroom[0], max(headroom[1], cap[1]))
            return headroom if headroom is not None else cap

    def reserve(self, now: float, *, observed_core: tuple[int, int] | None = None) -> tuple[bool, tuple[str, int] | None]:
        with self._lock:
            self._prune_locked(now)
            headroom = self._headroom_refusal_locked(observed_core, now)
            cap: tuple[str, int] | None = None
            if self.max_core_calls is not None and len(self._charged) + self._in_flight >= self.max_core_calls:
                cap = ("pool_exhausted", self._reset_at_locked(now))
            if headroom is not None or cap is not None:
                self._refusals += 1
                if headroom is not None and cap is not None:
                    return False, (headroom[0], max(headroom[1], cap[1]))
                return False, headroom if headroom is not None else cap
            self._in_flight += 1
            return True, None

    def release(
        self,
        now: float,
        *,
        charged: bool,
        observed_core: tuple[int, int] | None = None,
        prior_core: tuple[int, int] | None = None,
    ) -> None:
        with self._lock:
            self._prune_locked(now)
            if observed_core is not None and observed_core[1] > now:
                self._observed_core = self._merged_core_locked(observed_core, now)
            elif charged:
                base = self._merged_core_locked(prior_core, now)
                if base is not None:
                    self._observed_core = (max(0, base[0] - 1), base[1])
            self._in_flight = max(0, self._in_flight - 1)
            if charged and self.max_core_calls is not None:
                self._charged.append(now)

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else now
        with self._lock:
            self._prune_locked(now)
            return {
                "name": self.name,
                "charged": len(self._charged),
                "in_flight": self._in_flight,
                "max_core_calls": self.max_core_calls,
                "window_seconds": self.window_seconds,
                "core_headroom_floor": self.effective_core_floor(),
            }


_CALLER_BUDGET: contextvars.ContextVar[CallerBudget | None] = contextvars.ContextVar(
    "github_caller_budget", default=None
)
_PROCESS_CALLER_BUDGET_LOCK = threading.Lock()
_PROCESS_CALLER_BUDGET_SCOPES: list[tuple[int, CallerBudget | None]] = []
_PROCESS_CALLER_BUDGET_SEQ = itertools.count(1)


def active_caller_budget(explicit: CallerBudget | None = None) -> CallerBudget | None:
    """Return the effective :class:`CallerBudget` for this call (explicit > context > process)."""
    if explicit is not None:
        return explicit
    scoped = _CALLER_BUDGET.get()
    if scoped is not None:
        return scoped
    with _PROCESS_CALLER_BUDGET_LOCK:
        if _PROCESS_CALLER_BUDGET_SCOPES:
            return _PROCESS_CALLER_BUDGET_SCOPES[-1][1]
        return None


@contextmanager
def caller_budget_scope(budget: CallerBudget | None, *, process_wide: bool = False):
    """Bind ``budget`` for the current context, and optionally process-wide across spawned threads."""
    token = _CALLER_BUDGET.set(budget)
    scope_id: int | None = None
    if process_wide:
        with _PROCESS_CALLER_BUDGET_LOCK:
            scope_id = next(_PROCESS_CALLER_BUDGET_SEQ)
            _PROCESS_CALLER_BUDGET_SCOPES.append((scope_id, budget))
    try:
        yield budget
    finally:
        if scope_id is not None:
            with _PROCESS_CALLER_BUDGET_LOCK:
                for index in range(len(_PROCESS_CALLER_BUDGET_SCOPES) - 1, -1, -1):
                    if _PROCESS_CALLER_BUDGET_SCOPES[index][0] == scope_id:
                        _PROCESS_CALLER_BUDGET_SCOPES.pop(index)
                        break
        _CALLER_BUDGET.reset(token)


def _refusal(budgets, pools, *, call_class, now, jitter=0, core_floor=LANDING_RESERVE):
    """The single local admission decision of every request path; ``None`` admits.

    ``budgets`` maps one credential scope's stored resources to ``(remaining, reset)``,
    ``pools`` are the rate-limit buckets the call can spend and ``call_class`` is
    ``"landing"``, ``"exempt"`` or ``None``. The first match names the reason:

    1. GitHub's own Retry-After hold refuses every class: ``retry_after``;
    2. a landing or exempt call is admitted;
    3. a live synthetic or secondary hold: ``secondary_hold``;
    4. core with its window open and ``0 <= remaining < max(LANDING_RESERVE, core_floor)``: ``core_below_landing_reserve``;
    5. graphql or search with its window open and ``remaining <= RESERVE``: ``pool_exhausted``.

    An unknown or expired budget never refuses. A refusal is ``(reason, reset_at)``, and
    ``reset_at`` is the latest reset among every row that refuses this call, so a short
    Retry-After never hides a later primary reset of a pool the call spends: the call is not
    admitted before ``reset_at``. ``jitter`` seconds extend every reset an ordinary call meets,
    Retry-After included (an optional run's re-entry offset); a landing or exempt call's never.
    """

    def latest(names, refuses, extra):
        resets = [
            budgets[name][1] + extra
            for name in names
            if name in budgets and budgets[name][1] + extra > now and refuses(budgets[name][0])
        ]
        return max(resets, default=None)

    ordinary = call_class is None
    effective_core_floor = max(LANDING_RESERVE, core_floor)
    checks = [("retry_after", [_AUTHENTIC_HOLD], lambda _: True)]
    if ordinary:
        checks += [
            ("secondary_hold", [_SYNTHETIC_HOLD], lambda remaining: remaining <= RESERVE),
            (
                "core_below_landing_reserve",
                ["core"] if "core" in pools else [],
                lambda remaining: 0 <= remaining < effective_core_floor,
            ),
            ("pool_exhausted", sorted(_FLOORED_POOLS & set(pools)), lambda remaining: remaining <= RESERVE),
        ]
    refusals = [
        (reason, reset)
        for reason, names, refuses in checks
        if (reset := latest(names, refuses, jitter if ordinary else 0)) is not None
    ]
    if not refusals:
        return None
    return refusals[0][0], max(reset for _, reset in refusals)


def _budget_reset_implausible(reset, now):
    """True when ``reset`` cannot be a live GitHub primary window relative to ``now``.

    A window lasts at most an hour. Non-finite, non-integer, non-positive, and
    far-future values are not budgets: a year-2096 reset would otherwise refuse
    until that date because an expired row is the only one admission skips.
    """
    if type(reset) is not int or reset <= 0:
        return True
    return reset > now + BUDGET_RESET_HORIZON_SECONDS


def _budget_remaining_implausible(remaining, limit):
    """True when ``remaining`` is outside the closed interval ``[0, limit]``."""
    return type(remaining) is not int or remaining < 0 or remaining > limit


def _observation_reset_ignored(resource, reset, now):
    """True when a stored or incoming reset must not act as this resource's budget.

    The primary-window horizon applies to pool observations only. GitHub's
    Retry-After expiry is the duration it named, which can outlast that window,
    so a long authentic hold is kept. A non-positive or non-integer expiry is
    still not a hold.
    """
    if resource == _AUTHENTIC_HOLD:
        return type(reset) is not int or reset <= 0
    return _budget_reset_implausible(reset, now)


def _log_implausible_reset_once(reset):
    """Debug-log the first implausible reset in this process and stay quiet after that."""
    global _IMPLAUSIBLE_RESET_LOGGED
    if _IMPLAUSIBLE_RESET_LOGGED:
        return
    _IMPLAUSIBLE_RESET_LOGGED = True
    logging.getLogger(__name__).debug("ignoring implausible GitHub budget reset: %s", reset)


def implausible_budget_rows(connection, *, now, remaining_limit=MAX_BUDGET_REMAINING):
    """Budget rows that cannot be a live GitHub observation.

    ``connection`` is only read. A row is listed when its reset is ignored
    (:func:`_observation_reset_ignored`) or its remaining falls outside
    ``[0, remaining_limit]``. A Retry-After expiry beyond the primary-window
    horizon is a live hold, not a poisoned reset.
    """
    found = []
    query = "SELECT scope, resource, remaining, reset FROM budget ORDER BY resource"
    for scope, resource, remaining, reset in connection.execute(query):
        reasons = []
        if _observation_reset_ignored(resource, reset, now):
            reasons.append("reset")
        if _budget_remaining_implausible(remaining, remaining_limit):
            reasons.append("remaining")
        if reasons:
            found.append(
                {
                    "table": "budget",
                    "scope": scope,
                    "resource": resource,
                    "remaining": remaining,
                    "reset": reset,
                    "reasons": tuple(reasons),
                }
            )
    return found


def _admission(db, scope, pools, call_class, now, *, caller_budget: CallerBudget | None = None):
    """Apply :func:`_refusal` to the scope's stored budgets and holds.

    An optional run (:func:`timer`) defers once: after its first refusal, every ordinary call it
    makes is refused for the rest of the run, so a hold that expires mid-run never releases it
    together with every other caller. Such a call keeps the run's reason, and its reset is never
    earlier than its own budgets refuse it until. Its next run re-enters only its jitter after the reset.
    """
    run = _OPTIONAL_RUN.get()
    names = [*pools, _SYNTHETIC_HOLD, _AUTHENTIC_HOLD]
    rows = db.execute(
        "SELECT resource,remaining,reset FROM budget WHERE scope=? AND resource IN ("
        + ",".join("?" * len(names))
        + ")",
        (scope, *names),
    ).fetchall()
    if "graphql" in pools:
        rows.extend(db.execute(
            "SELECT 'graphql',remaining,reset FROM budget WHERE scope=? AND resource GLOB 'graphql:*'", (scope,)
        ))
    budgets: dict[str, tuple[int, int]] = {}
    for resource, remaining, reset in rows:
        if _observation_reset_ignored(resource, reset, now):
            _log_implausible_reset_once(reset)
            continue
        # Only a refusing window matters. A later healthy reset must never extend one.
        if resource == "graphql" and (remaining > RESERVE or (resource in budgets and reset <= budgets[resource][1])):
            continue
        budgets[resource] = (remaining, reset)
    core_floor = caller_budget.effective_core_floor() if caller_budget is not None else LANDING_RESERVE
    refusal = _refusal(
        budgets,
        pools,
        call_class=call_class,
        now=now,
        jitter=run.jitter if run is not None else 0,
        core_floor=core_floor,
    )
    if call_class is None and "core" in pools and caller_budget is not None:
        caller_refusal = caller_budget.peek_refusal(now, observed_core=budgets.get("core"))
        if caller_refusal is not None:
            refusal = caller_refusal if refusal is None else (refusal[0], max(refusal[1], caller_refusal[1]))
    if run is not None and run.refusal is not None and call_class is None:
        reason, reset = run.refusal
        return reason, max(reset, refusal[1]) if refusal is not None else reset
    return refusal


def _admit(db, scope, request, now, *, caller_budget: CallerBudget | None = None):
    """Admit one normalized request (:func:`_normalize`): ``None`` or a ``(reason, reset)`` refusal.

    The decision is :func:`_refusal`'s. A body is read only when that decision depends on it:
    an ordinary call would be refused (steps 3-5) where a landing one would not, and neither
    the request's own shape nor a vetted landing flow has decided its class. A body that cannot
    then be read exactly raises :class:`GitHubUnpreparedRequest`; it is never guessed ordinary.
    """
    if request.inspect is None:
        return _admission(db, scope, request.pools, request.call_class, now, caller_budget=caller_budget)
    refusal = _admission(db, scope, request.pools, None, now, caller_budget=caller_budget)
    if refusal is None:
        return None
    landing = _admission(db, scope, request.pools, "landing", now, caller_budget=caller_budget)
    if landing is None:
        return None if request.inspect() else refusal
    if landing == refusal:
        return refusal
    # Refused either way; only the reset depends on the class. An unreadable body is refused as ordinary.
    try:
        return landing if request.inspect() else refusal
    except GitHubUnpreparedRequest:
        return refusal


def _retry_after_expiry(value, now):
    """Expiry of GitHub's ``Retry-After`` (delay-seconds or HTTP-date, RFC 9110 §10.2.3), else ``None``."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        return int((when if when.tzinfo else when.replace(tzinfo=UTC)).timestamp())
    return int(now + seconds) if math.isfinite(seconds) and seconds >= 0 else None


def _budget_headers(headers):
    """GitHub's ``(remaining, reset)`` from lower-cased response headers, else ``None``."""
    try:
        return int(headers["x-ratelimit-remaining"]), int(headers["x-ratelimit-reset"])
    except (KeyError, TypeError, ValueError):
        return None


def _graphql_403_body_rate_limited(result) -> bool:
    """True only when a strictly decoded 403 GraphQL response carries a rate-limit error message."""
    if result.error == "github_graphql_error" and result.reason == "graphql_errors":
        return any(
            isinstance(entry.get("message"), str) and "rate limit" in entry["message"].lower()
            for entry in _graphql_errors(result.value)
            if isinstance(entry, dict)
        )
    if result.error == "github_http_error" and isinstance(result.value, dict):
        message = result.value.get("message")
        return isinstance(message, str) and "rate limit" in message.lower()
    return False


def _limit_hold(response, now, *, graphql=False, result=None):
    """The hold GitHub's limit response asks for: ``(holds, reset, reason)``, else ``None``.

    Every request path that sees GitHub's status and headers decides through this. Only its
    ``Retry-After`` is a hold, on every pool of the credential. A primary-limit 403 or 429
    (remaining ``0`` with GitHub's reset) holds nothing: the caller stores that remaining and
    reset as the pool's budget, which ordinary calls honour and landing calls do not. Any other
    limit response is this client's inference: a synthetic hold that never refuses landing.
    Body-only 403 GraphQL holds require strictly validated response evidence rather than a raw
    substring match on undecodable or malformed payloads.
    """
    h = {key.lower(): value for key, value in response.headers.items()}
    header_limit = response.status == 429 or (
        response.status == 403 and (h.get("x-ratelimit-remaining") == "0" or "retry-after" in h)
    )
    if not header_limit:
        if response.status != 403:
            return None
        if graphql:
            budget = _budget_headers(h)
            classified = (
                result
                if result is not None
                else _classify_graphql_response(
                    response,
                    h,
                    raw_response=False,
                    reset_at=budget[1] if budget else None,
                    now=now,
                )
            )
            if not _graphql_403_body_rate_limited(classified):
                return None
        elif b"rate limit" not in response.body.lower():
            return None
    retry = _retry_after_expiry(h.get("retry-after"), now)
    if retry is not None:
        return [_AUTHENTIC_HOLD], retry, "retry_after"
    budget = _budget_headers(h)
    if budget is not None and budget[0] == 0:
        return [], budget[1], "pool_exhausted"
    # A secondary limit with budget left: the primary reset is that pool's window, not this hold's.
    return [_SYNTHETIC_HOLD], int(now + SECONDARY_HOLD_SECONDS), "secondary_hold"


def _limit_refusal(limit, observed, pools, call_class, now):
    """The refusal a limit response (:func:`_limit_hold`) gives its own caller: ``(reason, reset_at)``.

    ``observed`` maps the pool GitHub's headers named to its ``(remaining, reset)``. The reason is
    GitHub's; ``reset_at`` is when admission would next admit this call, decided by
    :func:`_refusal` over this observation and the hold it asks for: a Retry-After shorter
    than an exhausted pool's primary reset never reports the earlier time to an ordinary call.
    """
    holds, reset, reason = limit
    budgets = {
        **{name: row for name, row in observed.items() if not _observation_reset_ignored(name, row[1], now)},
        **{hold: (0, reset) for hold in holds},
    }
    refusal = _refusal(budgets, pools, call_class=call_class, now=now)
    return reason, max(reset, refusal[1]) if refusal is not None else reset


def _stored_refusal(limited, db, scope, pools, call_class, now):
    """``limited`` (:func:`_limit_refusal`) once its observation is stored: never earlier than admission now refuses.

    Other callers of the scope may have stored a later reset while this call was in flight, and an
    optional run adds its offset; the reason stays GitHub's.
    """
    stored = _admission(db, scope, pools, call_class, now)
    return limited if stored is None or stored[1] <= limited[1] else (limited[0], stored[1])


# --- landing classification -----------------------------------------------------------------

_REPOSITORY_PATH = r"repos/[^/]+/[^/]+/"
# Writes that land a PR, and the budget and credential calls that are exempt. A read is
# never landing by its URL: it is landing only inside a vetted landing operation.
_CLASSIFIED_REST = tuple(
    (method, re.compile(pattern), call_class)
    for method, pattern, call_class in (
        ("PUT", _REPOSITORY_PATH + r"pulls/\d+/merge", "landing"),
        ("PUT", _REPOSITORY_PATH + r"pulls/\d+/update-branch", "landing"),
        ("POST", _REPOSITORY_PATH + r"pulls/\d+/reviews", "landing"),
        ("POST", _REPOSITORY_PATH + r"pulls/\d+/reviews/\d+/events", "landing"),
        ("POST", _REPOSITORY_PATH + r"actions/runs/\d+/rerun-failed-jobs", "landing"),
        ("POST", _REPOSITORY_PATH + r"actions/jobs/\d+/rerun", "landing"),
        ("POST", _REPOSITORY_PATH + r"check-runs/\d+/rerequest", "landing"),
        ("POST", _REPOSITORY_PATH + r"statuses/[^/]+", "landing"),
        ("GET", r"rate_limit", "exempt"),
        ("POST", r"app/installations/\d+/access_tokens", "exempt"),
        ("DELETE", r"installation/token", "exempt"),
    )
)
# Merge, update-branch, review, merge-queue and auto-merge mutations.
_LANDING_MUTATIONS = frozenset(
    {
        "mergePullRequest",
        "updatePullRequestBranch",
        "addPullRequestReview",
        "submitPullRequestReview",
        "enqueuePullRequest",
        "dequeuePullRequest",
        "enablePullRequestAutoMerge",
        "disablePullRequestAutoMerge",
    }
)
_ROOT_TYPES = {"query": "Query", "mutation": "Mutation", "subscription": "Subscription"}
_CONDITIONS = frozenset({"skip", "include"})
# Every GraphQL validation rule (September 2025, §5) that needs no schema, as graphql-core
# implements it. Operation selection and root field collection rely on them; a document they
# reject executes nothing on GitHub, so it is never landing.
_DOCUMENT_RULES = (
    "ExecutableDefinitionsRule",
    "LoneAnonymousOperationRule",
    "UniqueOperationNamesRule",
    "UniqueFragmentNamesRule",
    "KnownFragmentNamesRule",
    "NoUnusedFragmentsRule",
    "NoFragmentCyclesRule",
    "UniqueArgumentNamesRule",
    "UniqueInputFieldNamesRule",
    "UniqueVariableNamesRule",
    "NoUndefinedVariablesRule",
    "NoUnusedVariablesRule",
    "UniqueDirectivesPerLocationRule",
)
_GRAPHQL = {}


class _Undecided(ValueError):
    """Which root fields of the selected GraphQL operation execute cannot be decided."""


def _graphql():
    """graphql-core's language and validation API, imported once on first use (it is not cheap to import)."""
    if not _GRAPHQL:
        import graphql
        from graphql import language, validation
        from graphql.utilities import get_operation_ast

        # Only schema-free rules run, so a schema with nothing in it suffices.
        schema = graphql.GraphQLSchema(
            query=graphql.GraphQLObjectType("Query", {"_": graphql.GraphQLField(graphql.GraphQLBoolean)})
        )
        _GRAPHQL.update(
            language=language,
            error=graphql.GraphQLError,
            select=get_operation_ast,
            validate=lambda document: validation.validate(
                schema, document, [getattr(validation, rule) for rule in _DOCUMENT_RULES]
            ),
        )
    return _GRAPHQL


def _graphql_operation(query, operation_name=None, variables=None):
    """``(operation type, root fields)`` of the operation a GraphQL request executes, else ``None``.

    graphql-core parses the document. The operation is selected as the specification's
    GetOperation does (``operationName``, else the sole operation) once every schema-free
    validation rule holds (``_DOCUMENT_RULES``); its root fields are then collected as
    CollectFields does: fragment spreads and inline fragments on the root type expand, and
    ``@skip``/``@include`` resolve from literals, ``variables`` and the operation's defaults.
    Aliases, arguments, strings and comments never name a field. The fields are ``None`` when
    which ones execute cannot be decided (a fragment on another type, or a condition that is not
    a declared ``Boolean`` value). A document that does not parse or validate, or selects no
    operation, is ``None``. One that never spells ``mutation`` or ``subscription`` can execute
    nothing but a query, so it is a query without being parsed.
    """
    if not isinstance(query, str) or not (operation_name is None or isinstance(operation_name, str)):
        return None
    if "mutation" not in query and "subscription" not in query:
        return "query", None
    graphql = _graphql()
    ast = graphql["language"]
    try:
        document = ast.parse(query, no_location=True)
        if graphql["validate"](document):
            return None
    except (graphql["error"], RecursionError):
        return None
    operation = graphql["select"](document, operation_name)
    if operation is None:
        return None
    kind = operation.operation.value
    root, fields = _ROOT_TYPES[kind], []
    fragments = {
        definition.name.value: definition
        for definition in document.definitions
        if isinstance(definition, ast.FragmentDefinitionNode)
    }
    declared = {definition.variable.name.value: definition for definition in operation.variable_definitions or ()}
    supplied = variables if isinstance(variables, dict) else {}

    def condition(value):
        """The Boolean an ``if:`` argument coerces to: a literal, or a declared Boolean variable's value."""
        if isinstance(value, ast.BooleanValueNode):
            return value.value
        definition = declared.get(value.name.value) if isinstance(value, ast.VariableNode) else None
        if definition is None:
            raise _Undecided
        # A variable in a Boolean! position: declared Boolean!, or Boolean with a default.
        non_null = isinstance(definition.type, ast.NonNullTypeNode)
        named = definition.type.type if non_null else definition.type
        default = definition.default_value
        if (
            not isinstance(named, ast.NamedTypeNode)
            or named.name.value != "Boolean"
            or not (non_null or default is not None)
        ):
            raise _Undecided
        name = value.name.value
        if name in supplied:
            flag = supplied[name]
        elif isinstance(default, ast.BooleanValueNode):
            flag = default.value
        else:
            raise _Undecided
        if not isinstance(flag, bool):
            raise _Undecided
        return flag

    def executes(directives):
        """Whether a selection with these directives executes (CollectFields' @skip and @include)."""
        result = True
        for directive in directives or ():
            name = directive.name.value
            if name in _CONDITIONS:
                arguments = {argument.name.value: argument.value for argument in directive.arguments or ()}
                if set(arguments) != {"if"}:
                    raise _Undecided
                flag = condition(arguments["if"])
                result = result and flag is (name == "include")
        return result

    def collect(selection_set, visited):
        for selection in selection_set.selections:
            if not executes(selection.directives):
                continue
            if isinstance(selection, ast.FieldNode):
                fields.append(selection.name.value)
            elif isinstance(selection, ast.InlineFragmentNode):
                if selection.type_condition is not None and selection.type_condition.name.value != root:
                    raise _Undecided
                collect(selection.selection_set, visited)
            elif selection.name.value not in visited:
                visited.add(selection.name.value)
                fragment = fragments[selection.name.value]
                # @skip and @include never apply to a fragment definition: GitHub rejects the document.
                if fragment.type_condition.name.value != root or any(
                    directive.name.value in _CONDITIONS for directive in fragment.directives or ()
                ):
                    raise _Undecided
                collect(fragment.selection_set, visited)

    try:
        # Nor to an operation.
        if any(directive.name.value in _CONDITIONS for directive in operation.directives or ()):
            raise _Undecided
        collect(operation.selection_set, set())
    except (_Undecided, RecursionError):
        return kind, None
    return kind, fields


def _graphql_request(document):
    """``(kind, landing)`` of the GraphQL request a decoded JSON body makes.

    GraphQL over HTTP: an object whose ``query`` is the one executable document, an optional
    ``operationName`` (absent or null selects a sole operation) and ``variables`` (an object).
    kind is the selected operation's type; ``"batch"`` for a JSON array of requests;
    ``"persisted"`` for an object with no document whose extensions name a persisted query;
    ``"opaque"`` for anything else no operation can be selected from. A document inside
    variables, extensions or a string never executes. Only a selected mutation whose every
    executing root field is a landing mutation is landing; the root ``__typename`` meta-field
    writes nothing, so beside landing mutations it changes nothing.
    """
    if isinstance(document, list):
        return "batch", False
    if not isinstance(document, dict):
        return "opaque", False
    query, variables = document.get("query"), document.get("variables")
    if query is None:
        extensions = document.get("extensions")
        return ("persisted" if isinstance(extensions, dict) and "persistedQuery" in extensions else "opaque"), False
    if not (variables is None or isinstance(variables, dict)):
        return "opaque", False
    operation = _graphql_operation(query, document.get("operationName"), variables)
    if operation is None:
        return "opaque", False
    kind, fields = operation
    writes = {field for field in fields or () if field != "__typename"}
    return kind, kind == "mutation" and bool(writes) and writes <= _LANDING_MUTATIONS


def _reject_constant(name):
    raise ValueError(f"not JSON: {name}")


def _json_body(data):
    """The JSON value a request body's exact bytes encode (strict UTF-8, no NaN or Infinity), else ``None``."""
    try:
        return json_depth.loads(data.decode("utf-8"), max_depth=_JSON_MAX_DEPTH, parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None


def _rest_class(method, path):
    """``"landing"`` for a REST write that lands a PR, ``"exempt"`` for a budget or credential call, else ``None``."""
    return next(
        (
            call_class
            for verb, pattern, call_class in _CLASSIFIED_REST
            if method == verb and isinstance(path, str) and pattern.fullmatch(path)
        ),
        None,
    )


# --- the request normalizer: one interpretation of a request for every transport ------------

_CLASSIFICATIONS = frozenset(
    {
        "rest",
        "rest_landing",
        "rest_exempt",
        "graphql_get",
        "graphql_query",
        "graphql_mutation",
        "graphql_landing",
        "graphql_subscription",
        "graphql_batch",
        "graphql_persisted",
        "graphql_opaque",
        "uninspected",
        "unprepared",
        "command",
        "invalid",
    }
)
# A body gh fills from repository context (a placeholder in a typed field): its bytes are
# gh's to compute, so it can never establish landing.
_UNRESOLVED_BODY = object()


@dataclass(frozen=True)
class _Provenance:
    """How a request was classified. Only these four fields: never a header, token, body,
    document, variable, path or argv, so the record can neither leak nor correlate them."""

    classification: str
    length: int | None = None
    digest: str | None = None
    refusal: str | None = None

    def __post_init__(self):
        if self.classification not in _CLASSIFICATIONS or not (
            self.refusal is None or self.refusal in PREPARATION_ERRORS
        ):
            raise AssertionError("untyped GitHub request provenance")


@dataclass(eq=False)
class _Request:
    """One request as admission sees it, whatever transport sends it (see :func:`_normalize`).

    ``call_class`` is ``"landing"``, ``"exempt"`` or ``None``; ``read`` marks a cacheable read;
    ``inspect`` is set only while the class still depends on an unread body: it reads the body
    and answers whether it lands a PR, or raises :class:`GitHubUnpreparedRequest`.
    """

    method: str
    path: str | None
    pools: tuple
    call_class: str | None
    read: bool = False
    inspect: Any = None
    provenance: _Provenance = _Provenance("uninspected")

    def classify(self, body):
        """Classify a GraphQL POST body: whether it lands a PR.

        ``body`` is the exact bytes sent, ``None`` for none, or a zero-argument capture of them. A
        capture that fails raises :class:`GitHubUnpreparedRequest`: the request is then neither
        landing nor ordinary, and its provenance records the typed reason.
        """
        try:
            data = body() if callable(body) else body
        except GitHubUnpreparedRequest as refused:
            self.provenance = _Provenance("unprepared", refusal=refused.reason)
            raise
        known = isinstance(data, bytes)
        kind, landing = _graphql_request(_json_body(data) if known else None)
        self.provenance = _Provenance(
            "graphql_landing" if landing else "graphql_" + kind,
            len(data) if known else None,
            hashlib.sha256(data).hexdigest() if known else None,
        )
        return landing

    def settled_class(self):
        """The class the bookkeeping after admission uses: the reset a refusal reports and whether it is counted.

        Admission reads a deferred body only when its own decision depends on it (:func:`_admit`), so a
        GraphQL landing mutation can still be unclassified here. Its body is then read once, through the
        same capture; a body admission already read keeps that reading, and one that cannot be read stays
        ordinary.
        """
        if self.call_class is None and self.inspect is not None:
            if self.provenance.classification == "uninspected":
                with suppress(GitHubUnpreparedRequest):
                    self.inspect()
            if self.provenance.classification == "graphql_landing":
                self.call_class = "landing"
        return self.call_class


def _normalize(method, path, pools, body=None):
    """The one interpretation of a request that admission, caching and every transport share.

    ``path`` is the canonical resource path (:func:`_canonical_endpoint`). ``body`` is the
    exact bytes sent, ``None`` for none, or a zero-argument capture of them that admission calls
    only if its decision depends on the body (:func:`_admit`). The class comes from the
    request's own shape (a REST landing or exempt call, or a GraphQL POST whose selected
    operation is a landing mutation), else from a vetted landing flow; a read is never landing
    by its URL. A GraphQL request is a cacheable read only when it selects a query.
    """
    method = method.upper()
    flow = "landing" if _landing_flow() else None
    if path != "graphql":
        shape = _rest_class(method, path)
        provenance = _Provenance("rest_" + shape if shape else "rest")
        return _Request(method, path, tuple(pools), shape or flow, method == "GET", provenance=provenance)
    if method != "POST":
        # GraphQL over GET never executes a mutation (GraphQL over HTTP); it is never cached.
        return _Request(method, path, tuple(pools), flow, provenance=_Provenance("graphql_get"))
    request = _Request(method, path, tuple(pools), flow)
    if callable(body):
        if flow is None:
            request.inspect = lambda: request.classify(body)
        return request
    request.call_class = "landing" if request.classify(body) else flow
    request.read = request.provenance.classification == "graphql_query"
    return request


def _payload_bytes(payload):
    """The exact bytes :meth:`GitHubClient.request` sends for ``payload``: bytes-like data as given, else its JSON."""
    if payload is None:
        return None
    if isinstance(payload, (bytes, bytearray, memoryview)):
        return bytes(payload)
    return json.dumps(payload, ensure_ascii=False).encode()


def _spool():
    """A private spool: up to ``SPILL_BYTES`` in memory, then a temporary file no other process can open.

    ``tempfile`` creates that file with mode 0600 and never names it (or unlinks it at once), in
    the fleet scratch root (:func:`scripts.common.scratch.ensure_scratch_root`), never the cache:
    closing the spool, on any path, removes every byte.
    """
    import tempfile

    from lu_machinery.common.scratch import ensure_scratch_root

    return tempfile.SpooledTemporaryFile(max_size=SPILL_BYTES, mode="w+b", dir=ensure_scratch_root())


def _http_client_blocks(data):
    """The byte blocks Python's ``http.client`` sends for urllib ``data`` that is not bytes-like.

    As Python 3.12 to 3.14 send them: a file object from its current position, block by block
    until a block is empty (a text file encoded ISO-8859-1); any other iterable chunk by chunk,
    empty chunks skipped. Each block must then be bytes-like. ``str`` and other values urllib
    rejects are ``invalid_body_type``; a read or iteration that fails is ``body_unreadable``.
    """
    if hasattr(data, "read"):
        text = isinstance(data, io.TextIOBase)

        def reads():
            while block := data.read(8192):
                yield block.encode("iso-8859-1") if text else block

        source = reads()
    elif isinstance(data, str):
        raise GitHubUnpreparedRequest("invalid_body_type")
    else:
        try:
            source = iter(data)
        except TypeError:
            raise GitHubUnpreparedRequest("invalid_body_type") from None
    while True:
        try:
            block = next(source)
            if not block:
                continue
        except StopIteration:
            return
        except UnicodeEncodeError:
            raise GitHubUnpreparedRequest("invalid_body_type") from None
        except Exception:
            raise GitHubUnpreparedRequest("body_unreadable") from None
        try:
            yield memoryview(block).tobytes()
        except TypeError:
            raise GitHubUnpreparedRequest("invalid_body_type") from None


class _DeferredBody:
    """A ``urllib.request.Request`` body: its opener sends it, unless admission needed its bytes.

    Admission reads it only through :meth:`capture`, exactly once, into a spool (:func:`_spool`);
    the opener is then given those bytes (:meth:`request_for`), never the consumed original.
    Whatever its size or representation, what is sent is what was classified. A stream the opener
    was given uncaptured is never read again.
    """

    def __init__(self, data):
        self.data, self.spool, self.handed_over = data, None, False

    def capture(self):
        """The exact bytes urllib sends for this body (bytes-like data whole, else :func:`_http_client_blocks`)."""
        if self.spool is None:
            if not hasattr(self.data, "read") and not isinstance(self.data, str):
                with suppress(TypeError):
                    # Sent as it is: there is nothing to replay.
                    return memoryview(self.data).tobytes()
            if self.handed_over:
                raise GitHubUnpreparedRequest("body_not_replayable")
            spool = _spool()
            try:
                for block in _http_client_blocks(self.data):
                    spool.write(block)
            except BaseException:
                spool.close()
                raise
            self.spool = spool
        self.spool.seek(0)
        return self.spool.read()

    def request_for(self, request):
        """The request the opener sends: ``request`` itself, or a copy whose body is the captured bytes.

        The copy keeps every attribute and header of ``request``, a caller's ``Content-Length``
        included, and leaves ``request`` unchanged.
        """
        if self.spool is None:
            self.handed_over = True
            return request
        import copy

        outgoing = copy.copy(request)
        outgoing.headers, outgoing.unredirected_hdrs = dict(request.headers), dict(request.unredirected_hdrs)
        lengths = [
            (headers, headers["Content-length"])
            for headers in (outgoing.headers, outgoing.unredirected_hdrs)
            if "Content-length" in headers
        ]
        self.spool.seek(0)
        outgoing.data = self.spool  # the setter drops a Content-Length: restore the caller's
        for headers, value in lengths:
            headers["Content-length"] = value
        return outgoing

    def close(self):
        if self.spool is not None:
            self.spool.close()


# The current landing operation, opened only by this module's vetted sites.
_LANDING_FLOW = contextvars.ContextVar("github_landing_flow", default=None)
_THIS_MODULE = os.path.realpath(__file__)
# Vetted landing entry points outside this module, by machinery-package file and function.
# Every request made while one runs on the current thread belongs to its landing flow, and
# the declaration ends when the function returns. No tag, flag, header or environment value
# a caller passes can add to this list; only an edit here can.
_LANDING_ENTRY_POINTS = {
    ("orchestration/merge_queue_keeper.py", "run"): "merge-queue-keeper",
    ("review/record_cf_verdict.py", "record"): "verdict-publication",
}
# The publisher's ``publish`` (wrapped by rate_limited_command) and its verbs that land a PR:
# such a verb's readiness and recovery reads belong to it.
_PUBLISHER_ENTRY_POINT = ("publish/github.py", "publish")
_PUBLISHER_LANDING_VERBS = frozenset(
    {"pr-merge", "pr-update-branch", "pr-review", "run-rerun", "commit-status", "pr-dequeue", "pr-disarm"}
)
_ENTRY_POINT_CODE = {
    (os.path.realpath(machinery_path(path)), name): flow for (path, name), flow in _LANDING_ENTRY_POINTS.items()
}
_ENTRY_POINT_NAMES = frozenset(name for _, name in _LANDING_ENTRY_POINTS)
_VETTED_CODE = {}


def _code_identity(code):
    """``(real absolute file, function name)`` of a code object; relative files have none."""
    filename = code.co_filename
    return (os.path.realpath(filename), code.co_qualname) if os.path.isabs(filename) else None


def _landing_flow():
    """The vetted landing operation the current call belongs to, else ``None``.

    This module opened one, or a vetted entry point's frame is executing on this thread.
    Work handed to another thread is not landing.
    """
    flow = _LANDING_FLOW.get()
    frame = sys._getframe(1)
    while flow is None and frame is not None:
        code = frame.f_code
        if code.co_qualname in _ENTRY_POINT_NAMES:
            if code not in _VETTED_CODE:
                _VETTED_CODE[code] = _ENTRY_POINT_CODE.get(_code_identity(code))
            flow = _VETTED_CODE[code]
        frame = frame.f_back
    return flow


def _landing_operation(flow):
    """Run a block as landing flow ``flow``; ``None`` opens nothing and an outer flow stays.

    Only this module's vetted sites open one; a caller anywhere else is refused.
    """
    if (_code_identity(sys._getframe(1).f_code) or ("",))[0] != _THIS_MODULE:
        raise PermissionError("landing operations open only inside the GitHub client")

    @contextmanager
    def opened():
        token = _LANDING_FLOW.set(flow) if flow is not None and _LANDING_FLOW.get() is None else None
        try:
            yield
        finally:
            if token is not None:
                _LANDING_FLOW.reset(token)

    return opened()


def _cache_directory():
    """Use the shared state anchor, or no disk cache when unresolved."""
    override = os.environ.get("LU_GITHUB_CACHE_DIR")
    if override and configured_host_state_root() is None:
        path = Path(override)
        if path.exists() and not os.access(path, os.W_OK):
            return None
        return path
    try:
        root = state_root()
        candidate = state_paths.github_client_dir(root)
        if candidate.exists():
            if not os.access(candidate, os.W_OK):
                return None
        elif not os.access(root, os.W_OK):
            return None
        return candidate
    except (OSError, ValueError, RuntimeError):
        pass
    return None


_STATUS_LINE = re.compile(rb"HTTP/[0-9]+(?:\.[0-9]+)? ([0-9]{3})(?: .*)?")
_HEADER_NAME = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


def _frame(raw, start=0):
    """``(response, end)`` of the one response ``gh api --include`` frames at ``start``, else ``None``.

    gh 2.98.0 writes the status line (``<proto> <status>``) and a newline, each header as
    ``Name: value`` and CRLF, then an empty line; the body follows. A line that is not a header,
    a line over ``_FRAME_LINE`` bytes or more than ``_FRAME_HEADERS`` headers is not gh's frame.
    Colour codes are ignored. The response's body is everything after the frame.
    """
    position, status, headers, count = start, None, {}, 0
    while True:
        newline = raw.find(b"\n", position, position + _FRAME_LINE + 1)
        if newline < 0 or count > _FRAME_HEADERS:
            return None
        line = ANSI.sub(b"", raw[position:newline]).removesuffix(b"\r")
        position = newline + 1
        if status is None:
            match = _STATUS_LINE.fullmatch(line)
            if match is None:
                return None
            status = int(match[1])
        elif not line:
            return Response(status, headers, raw[position:]), position
        else:
            name, colon, value = line.partition(b":")
            if not colon or not _HEADER_NAME.fullmatch(name):
                return None
            headers[name.decode().lower()] = value.strip().decode("latin-1")
            count += 1


def parse_http(raw):
    """The response ``gh api --include`` printed for one request: the frame at its start (:func:`_frame`)."""
    framed = _frame(raw)
    if framed is None:
        raise RuntimeError("GitHub transport omitted response headers")
    return framed[0]


def _cached_value(cached, *, graphql=False):
    if json_depth.loads(cached[1], max_depth=_JSON_MAX_DEPTH).get("_github_binary"):
        return cached[0]
    if graphql:
        return parse_graphql_envelope(cached[0])
    return json_depth.loads(cached[0], max_depth=_JSON_MAX_DEPTH)


def _store_budget(db, scope, resource, remaining, reset, now=None):
    """Record one observation.

    An implausible primary-window reset is not written. GitHub's Retry-After
    expiry is not that window, so a hold longer than it is kept. A stored row
    the reader ignores loses to a later plausible observation: the upsert used
    to require ``excluded.reset >= budget.reset``, and a year-2096 reset then
    blocked every healthy write. The extra ``WHERE`` terms are that ignore
    rule (:func:`_observation_reset_ignored`) applied to the stored row.
    """
    if now is None:
        now = time.time()
    if _observation_reset_ignored(resource, reset, now):
        _log_implausible_reset_once(reset)
        return
    if resource == "graphql":
        # Keep the original key for a single window and give overlapping resets
        # their own keys. Pruning also takes the writer lock before choosing a key.
        cutoff = now - REENTRY_JITTER_SECONDS
        db.execute("DELETE FROM budget WHERE scope=? AND resource GLOB 'graphql:*' AND reset<=?", (scope, cutoff))
        window = f"graphql:{reset}"
        if db.execute(
            """SELECT 1 FROM budget WHERE scope=? AND (resource=? OR
               (resource='graphql' AND reset!=? AND reset>? AND reset<=?))""",
            (scope, window, reset, cutoff, now + BUDGET_RESET_HORIZON_SECONDS),
        ).fetchone():
            resource = window
    db.execute(
        """INSERT INTO budget VALUES(?,?,?,?)
        ON CONFLICT(scope,resource) DO UPDATE SET
        remaining=CASE WHEN excluded.reset=budget.reset THEN min(budget.remaining,excluded.remaining) ELSE excluded.remaining END,
        reset=excluded.reset
        WHERE excluded.reset>=budget.reset
           OR typeof(budget.reset)!='integer'
           OR budget.reset<=0
           OR (budget.resource!=? AND budget.reset>?)""",
        (scope, resource, remaining, reset, _AUTHENTIC_HOLD, now + BUDGET_RESET_HORIZON_SECONDS),
    )


def _store_cache(db, scope, key, body, headers, at):
    db.execute(
        """INSERT INTO cache VALUES(?,?,?,?,?)
        ON CONFLICT(scope,key) DO UPDATE SET body=excluded.body,headers=excluded.headers,at=excluded.at
        WHERE excluded.at>=cache.at""",
        (scope, key, body, json.dumps(headers), at),
    )


def _maintain_cache(db, now, ttl, max_bytes):
    """Prune response rows only; acquire a write lock only when pruning is needed.

    The partial expression index supplies age and byte counts without loading
    response bodies or parsing headers on each access. Recheck after deletion
    inside the write transaction before deciding whether to evict by size.
    Drop individually oversized rows before aggregate eviction so an unretainable
    response cannot evict smaller responses. A descending cumulative sum keeps
    the newest suffix, with scope/key breaking equal validation times stably.
    """
    oldest, largest, total = db.execute(
        f"SELECT min(at),max({_CACHE_BYTES}),sum({_CACHE_BYTES}) FROM cache WHERE {_CACHE_RESPONSE}"
    ).fetchone()
    if oldest is None:
        return
    oversized_body = largest > CACHE_MAX_BODY_BYTES and db.execute(
        f"SELECT 1 FROM cache WHERE ({_CACHE_RESPONSE}) AND {_CACHE_BYTES}>? "
        "AND length(CAST(body AS BLOB))>? LIMIT 1", (CACHE_MAX_BODY_BYTES, CACHE_MAX_BODY_BYTES),
    ).fetchone() is not None
    if oldest <= now - ttl or largest > max_bytes or oversized_body:
        db.execute(
            f"DELETE FROM cache WHERE ({_CACHE_RESPONSE}) AND (at<=? OR {_CACHE_BYTES}>? OR length(CAST(body AS BLOB))>?)",
            (now - ttl, max_bytes, CACHE_MAX_BODY_BYTES),
        )
        total = db.execute(
            f"SELECT coalesce(sum({_CACHE_BYTES}),0) FROM cache WHERE {_CACHE_RESPONSE}"
        ).fetchone()[0]
    if total <= max_bytes:
        return
    db.execute(
        f"""WITH ranked AS (
            SELECT scope,key,SUM({_CACHE_BYTES}) OVER (
                ORDER BY at DESC,scope DESC,key DESC ROWS UNBOUNDED PRECEDING
            ) AS retained_bytes FROM cache WHERE {_CACHE_RESPONSE}
        ) DELETE FROM cache WHERE (scope,key) IN (
            SELECT scope,key FROM ranked WHERE retained_bytes>?
        )""",
        (max_bytes,),
    )


class _Kept:
    """Standard output kept in a spool: with a ``limit``, at most ``limit + 1`` bytes of body.

    When the output is ``framed`` (``gh api --include``), its frame is kept whole up to its empty
    line (at most ``_FRAME_BYTES``) and the limit counts the body after it. The rest is dropped.
    """

    def __init__(self, output, limit, framed):
        self.output, self.room = output, None if limit is None else limit + 1
        self.frame = bytearray() if framed and limit is not None else None

    def write(self, data):
        if self.frame is not None:
            start = max(0, len(self.frame) - 2)
            self.frame += data
            ends = [
                found + size
                for found, size in ((self.frame.find(b"\n\n", start), 2), (self.frame.find(b"\n\r\n", start), 3))
                if found >= 0
            ]
            if not ends and len(self.frame) <= _FRAME_BYTES:
                self.output.write(data)
                return
            # The frame ends in this block; with no end within the frame limit, it is not gh's frame.
            head = len(data) - (len(self.frame) - min(ends, default=len(self.frame)))
            self.output.write(data[:head])
            data, self.frame = data[head:], None
        if self.room is None:
            self.output.write(data)
        elif self.room:
            self.output.write(data[: self.room])
            self.room -= min(len(data), self.room)


def _exchange(child, input, kept, deadline, timeout):
    """``communicate()``, with standard output written through ``kept`` (:class:`_Kept`): its standard error.

    Output past what ``kept`` keeps is still read, so the process never blocks on a full pipe.
    """
    import select
    import selectors

    errors, pending = [], memoryview(input or b"")
    with selectors.DefaultSelector() as selector:
        if child.stdin is not None:
            if pending:
                selector.register(child.stdin, selectors.EVENT_WRITE)
            else:
                child.stdin.close()
        selector.register(child.stdout, selectors.EVENT_READ)
        selector.register(child.stderr, selectors.EVENT_READ)
        while selector.get_map():
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise subprocess.TimeoutExpired(child.args, timeout)
            for key, _events in selector.select(remaining):
                if key.fileobj is child.stdin:
                    try:
                        pending = pending[os.write(key.fd, pending[: select.PIPE_BUF]) :]
                    except BrokenPipeError:
                        pending = pending[:0]
                    if not pending:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                    continue
                data = os.read(key.fd, 32768)
                if not data:
                    selector.unregister(key.fileobj)
                    key.fileobj.close()
                elif key.fileobj is child.stderr:
                    errors.append(data)
                else:
                    kept.write(data)
    return b"".join(errors)


_REQUESTS_END: contextvars.ContextVar[float | None] = contextvars.ContextVar("github_requests_end", default=None)


@contextmanager
def time_limit(seconds: float) -> Iterator[None]:
    """No GitHub request made inside outlives ``seconds`` from now; a later one times out unsent (#3379)."""
    token = _REQUESTS_END.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _REQUESTS_END.reset(token)


def _transport_process(command, *, input, env, cwd, timeout, limit=None, framed=False, **_kwargs):
    """Bound one CLI process and its descendants without polling or retrying.

    Small bounded unframed outputs stay in memory. Other outputs use :func:`_spool`. At
    most ``limit + 1`` bytes of body are kept for bounded responses (:class:`_Kept`), and under the limit they are
    exactly what the process wrote. Signals are forwarded to the process group, which is killed
    only on a timeout or an exception, never after a completed wait.
    """
    import signal
    import threading

    if (ends := _REQUESTS_END.get()) is not None:
        left = ends - time.monotonic()
        timeout = left if timeout is None else min(timeout, left)
        if timeout <= 0:
            raise subprocess.TimeoutExpired("gh", 0)
    deadline = None if timeout is None else time.monotonic() + timeout
    with (
        (io.BytesIO() if not framed and limit is not None and limit <= select.PIPE_BUF else _spool()) as output,
        # Only the pinned gh executable with separate argv entries, never a shell.
        subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            command,
            stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd,
            start_new_session=True,
        ) as child,
    ):
        previous = {}

        def forward(signum, _frame):
            with suppress(ProcessLookupError):
                os.killpg(child.pid, signum)

        if threading.current_thread() is threading.main_thread():
            previous = {
                signum: signal.signal(signum, forward) for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
            }
        try:
            try:
                error = _exchange(child, input, _Kept(output, limit, framed), deadline, timeout)
                try:
                    child.wait(None if deadline is None else max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    raise subprocess.TimeoutExpired(command, timeout) from None
            except BaseException:
                # The process is not yet reaped, so its group cannot have been reused.
                with suppress(ProcessLookupError):
                    os.killpg(child.pid, signal.SIGKILL)
                child.wait()
                raise
            output.seek(0)
            return subprocess.CompletedProcess(command, child.returncode, output.read(), error)
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)


# One idle connection per process. A checkout removes it until the complete
# response has been read. Overlapping readers never share an HTTP/1.1 stream.
class _HTTPSState:
    def __init__(self):
        self.lock = threading.Lock()
        self.idle = None
        self.auth_lock = threading.Lock()
        self.tokens = {}

    def take(self, key):
        with self.lock:
            if not self.idle or self.idle[0] != key:
                return None
            _, connection = self.idle
            self.idle = None
        # An idle HTTP/1.1 stream has no reply pending. Readability
        # means EOF, a TLS alert or unexpected data. Discard it before
        # sending any bytes, especially for writes we cannot replay.
        if connection.sock is not None:
            with suppress(OSError, ValueError):
                poller = select.poll()
                poller.register(connection.sock, select.POLLIN)
                if not poller.poll(0):
                    return connection
        connection.close()
        return None

    def keep(self, key, connection):
        with self.lock:
            previous, self.idle = self.idle, (key, connection)
        if previous:
            previous[1].close()


_HTTPS = _HTTPSState()
_PACE_LOCK = threading.Lock()


class _CachePaceError(Exception):
    """Isolate nested cache.sqlite3 failures from pace.sqlite3 corruption recovery."""


def _after_fork():
    global _HTTPS, _PACE_LOCK
    # Neither a lock held by a vanished thread nor the parent's TLS stream
    # can be used in the child. Never shutdown() the parent's socket here.
    if _HTTPS.idle:
        _HTTPS.idle[1].close()
    _HTTPS = _HTTPSState()
    _PACE_LOCK = threading.Lock()


os.register_at_fork(after_in_child=_after_fork)

_TOKEN_NAMES = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


def _without_tokens(env):
    return {key: value for key, value in env.items() if key not in _TOKEN_NAMES}


def _config_dir(env, cwd):
    home = Path(env.get("HOME") or Path.home())
    config = env.get("GH_CONFIG_DIR") or Path(env.get("XDG_CONFIG_HOME") or home / ".config") / "gh"
    return (Path(cwd or ".") / config).absolute()


def _env_token(env, host):
    names = _TOKEN_NAMES[:2] if host in ("github.com", "github.localhost") or host.endswith(".ghe.com") else _TOKEN_NAMES[2:]
    token = env.get(names[0]) or env.get(names[1])
    return re.sub(r"^(?:Bearer|token)\s+", "", token, flags=re.IGNORECASE) if token else None


def _remaining(deadline):
    if deadline is None:
        return None
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _cli_token(client, executable, deadline):
    """Ask the pinned CLI for its active account, once per configuration and host."""
    env = _without_tokens(client.env)
    key = (client.scope, executable, client._config, env.get("HOME"), env.get("DBUS_SESSION_BUS_ADDRESS"))
    if not _HTTPS.auth_lock.acquire(timeout=_remaining(deadline) or -1):
        raise TimeoutError
    try:
        # A concurrent 401 can evict an entry. Use the snapshot from
        # this lookup, never a later index into the shared dictionary.
        credential = _HTTPS.tokens.get(key)
        if credential is None:
            result = _transport_process(
                [executable, "auth", "token", "--hostname", client.host],
                env=env, cwd=_cwd(client), input=None, timeout=_remaining(deadline), limit=select.PIPE_BUF,
            )
            token = result.stdout.strip()
            if result.returncode or len(result.stdout) > select.PIPE_BUF or not re.fullmatch(rb"[!-~]+", token):
                raise ValueError
            if client._credential_scope() != client.scope:
                raise ValueError  # An account switch raced the lookup. No request was sent.
            if len(_HTTPS.tokens) >= 16:
                _HTTPS.tokens.pop(next(iter(_HTTPS.tokens)), None)
            credential = token.decode("ascii")
            _HTTPS.tokens[key] = credential
        return key, credential
    finally:
        _HTTPS.auth_lock.release()


def _api_url(host, endpoint):
    if _canonical_endpoint(endpoint, host)[0] == "api":
        return endpoint
    path = endpoint.lstrip("/")
    if host == "github.com" or host.endswith(".ghe.com"):
        return f"https://api.{host}/{path}"  # not-a-parameter: GitHub cloud API hostname convention
    prefix = "api" if re.split("[?#]", path, maxsplit=1)[0] == "graphql" else "api/v3"
    return f"https://{host}/{prefix}/{path}"


def _https_proxy(env, target):
    """Go's ProxyFromEnvironment uses upper case first and bypasses loopback."""
    import ipaddress

    proxy = env.get("HTTPS_PROXY") or env.get("https_proxy")
    host = target.hostname
    if not proxy or host == "localhost":  # not-a-parameter: Go proxy loopback exclusion
        return None
    address = None
    with suppress(ValueError):
        address = ipaddress.ip_address(host)
    # ipaddress exposes is_loopback as a boolean property.
    if address and address.is_loopback:  # nosemgrep: python.lang.maintainability.is-function-without-parentheses
        return None
    for raw_entry in (env.get("NO_PROXY") or env.get("no_proxy") or "").lower().split(","):
        entry = raw_entry.strip()
        if entry == "*":
            return None
        if not entry:
            continue
        if address and "/" in entry:
            with suppress(ValueError):
                if address in ipaddress.ip_network(entry, strict=False):
                    return None
            continue
        if entry == host:
            return None
        name, sep, port = entry.rpartition(":")
        if sep and port.isdecimal() and (":" not in name or name.endswith("]")):
            if int(port) != (target.port or 443):
                continue
            entry = name
        domain = entry.strip("[]").removeprefix("*")
        if host == domain or (not address and host.endswith("." + domain.lstrip("."))):
            return None
    return proxy if "://" in proxy else "http://" + proxy


def _connect(target, proxy, cafile, capath, deadline):
    import base64
    import ssl
    from urllib.parse import unquote

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if not cafile and not capath:
        context.load_default_certs()
    if cafile:
        context.load_verify_locations(cafile=cafile)
    # Go accepts ordinary PEM files here. OpenSSL's capath alone only
    # recognises directories indexed with openssl rehash.
    for directory in (capath or "").split(os.pathsep):
        if directory:
            with suppress(OSError):
                for entry in Path(directory).iterdir():
                    if entry.is_file():
                        with suppress(OSError):
                            context.load_verify_locations(cafile=entry)
    route = urlsplit(proxy) if proxy else None
    if route and (route.scheme != "http" or not route.hostname):
        raise ValueError
    # PROTOCOL_TLS_CLIENT requires certificate validation and hostname
    # verification. For CONNECT, HTTPSConnection verifies the tunnel target.
    connection = http.client.HTTPSConnection(  # nosemgrep: python.lang.security.audit.httpsconnection-detected
        route.hostname if route else target.hostname,
        (route.port or 80) if route else target.port,
        context=context,
        timeout=_remaining(deadline),
    )
    if not route:
        return connection
    headers = {}
    if route.username is not None:
        credentials = unquote(route.username) + ":" + unquote(route.password or "")
        headers["Proxy-Authorization"] = "Basic " + base64.b64encode(credentials.encode()).decode()
    connection.set_tunnel(target.hostname, target.port or 443, headers)
    return connection


def _unavailable():
    return Response(599, {}, b'{"message":"github_transport_unavailable"}')


class _HTTPSRequest:
    """One absolute deadline includes lookup, DNS, handshake, redirects and the whole response.

    A socket timeout alone allows an unbounded trickle of bytes and cannot
    interrupt DNS. Only the waiting caller may return a socket for reuse.
    """

    def __init__(self, client, executable, timeout):
        self.client = client
        self.executable = executable
        end = _REQUESTS_END.get()
        if end is not None:
            left = end - time.monotonic()
            timeout = left if timeout is None else min(left, timeout)
        self.timeout = timeout
        self.deadline = None if timeout is None else time.monotonic() + timeout
        self.cancelled = False
        self.sock = None
        self.idle = None

    def send(self, method, url, headers, body):
        import signal
        import socket

        headers = {name.lower(): value for name, value in headers.items()}
        headers.setdefault("user-agent", "lu-machinery")
        if body is not None:
            headers.setdefault("content-type", "application/json")
        previous = {}
        executor = future = None
        cleaning_up = False

        class Cancelled(Exception):
            pass

        def cancel(_signum, _frame):
            if not cleaning_up:
                raise Cancelled

        try:
            _remaining(self.deadline)
            key, token = None, self.client._token
            if "authorization" not in headers:
                if not token:
                    key, token = _cli_token(self.client, self.executable, self.deadline)
                if not re.fullmatch(r"[!-~]+", token):
                    return _unavailable()
                headers["authorization"] = "token " + token
            secret = headers["authorization"].split()[-1] if headers["authorization"].strip() else ""
            if threading.current_thread() is threading.main_thread():
                for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                    previous[signum] = signal.signal(signum, cancel)
            try:
                from concurrent.futures import ThreadPoolExecutor

                executor = ThreadPoolExecutor(max_workers=1)
                future = executor.submit(self._exchange, method, url, headers, body, secret)
            except RuntimeError:
                # At interpreter exit both the first import and submission can be refused.
                return _unavailable()
            response = future.result(timeout=_remaining(self.deadline))
            _remaining(self.deadline)
            if self.idle:
                _HTTPS.keep(*self.idle)
                self.idle = None
            if key and response.status == 401:
                _HTTPS.tokens.pop(key, None)
            # Even a server reflecting Authorization cannot put it in a
            # diagnostic, a persisted header or a cache row.
            if secret:
                response.headers = {k: v for k, v in response.headers.items() if secret not in v}
                if secret.encode() in response.body:
                    response.body = b'{"message":"github_response_redacted"}'
            return response
        except TimeoutError:
            raise subprocess.TimeoutExpired("gh", self.timeout) from None
        except (OSError, ValueError, http.client.HTTPException, Cancelled):
            return _unavailable()
        finally:
            cleaning_up = True
            if future is None or not future.done():
                self.cancelled = True
                if self.sock is not None:
                    with suppress(OSError):
                        socket.socket.shutdown(self.sock, socket.SHUT_RDWR)  # Keep TLS active until the sender stops.
            if executor is not None:
                executor.shutdown(wait=False, cancel_futures=True)
            if self.idle:
                self.idle[1].close()
            for signum, handler in previous.items():
                signal.signal(signum, handler)

    def _exchange(self, method, url, headers, body, secret):
        import ssl

        env = self.client.env
        cafile, capath = env.get("SSL_CERT_FILE"), env.get("SSL_CERT_DIR")
        can_retry = method in ("GET", "HEAD")
        redirects = 0
        while True:
            if self.cancelled:
                raise TimeoutError
            target = urlsplit(url)
            if target.scheme != "https" or not target.hostname or target.username is not None:
                raise ValueError
            authority = canonical_host(target.netloc)
            path = quote(target.path or "/", safe="/%!$&'()*+,;=:@-._~")
            if target.query:
                path += "?" + quote(target.query, safe="/?%!$&'()*+,;=:@-._~")
            proxy = _https_proxy(env, target)
            key = self.client.scope, authority, proxy, cafile, capath
            connection = _HTTPS.take(key)
            try:
                if connection is None:
                    connection = _connect(target, proxy, cafile, capath, self.deadline)
                    connection.set_debuglevel(0)
                    connection.connect()
                self.sock = connection.sock
                self.sock.settimeout(_remaining(self.deadline))
                if self.cancelled:
                    raise TimeoutError
                connection.request(method, path, body=body, headers=headers)
                with connection.getresponse() as reply:
                    fields = {k.lower(): v for k, v in reply.getheaders()}
                    if (
                        method in ("GET", "HEAD") and reply.status in (301, 302, 303, 307, 308)
                        and fields.get("location") and redirects < 10
                    ):
                        if secret and secret in fields["location"]:
                            return _unavailable()
                        redirects += 1
                        url = urljoin(url, fields["location"])
                        if canonical_host(urlsplit(url).netloc) != authority:
                            headers = {"user-agent": "lu-machinery"}
                            body = None
                        continue
                    limit = self.client.max_response_bytes
                    data = reply.read(None if limit is None else limit + 1)
                    if limit is not None and len(data) > limit:
                        return Response(reply.status, fields, data)
                    if reply.length:
                        raise http.client.IncompleteRead(data)
                    if connection.sock and not self.cancelled and reply.isclosed():
                        self.idle = key, connection
                        connection = None
                    return Response(reply.status, fields, data)
            except (ConnectionError, ssl.SSLEOFError, http.client.IncompleteRead):
                if not can_retry or self.cancelled:
                    raise
                can_retry = False
            finally:
                if connection:
                    connection.close()


def _open_cache(path):
    """The shared cache: a call waits up to five seconds for a lock another process holds."""
    return sqlite3.connect(path, timeout=5)


def _transient_lock(error):
    """True when SQLite stopped waiting for a lock another process holds.

    The primary result code is ``SQLITE_BUSY`` (5). Extended busy codes keep
    that value in the low byte. A lock timeout is not a damaged file and must
    not drop the caller onto a private memory cache.
    """
    if not isinstance(error, sqlite3.OperationalError):
        return False
    code = getattr(error, "sqlite_errorcode", None)
    if type(code) is int and (code & 0xFF) == 5:
        return True
    text = str(error).lower()
    return "database is locked" in text or "database is busy" in text


def _with_current_account(request):
    """Freeze a long-lived client's CLI scope for this call, even across gh auth switch."""
    from copy import copy
    from functools import wraps

    @wraps(request)
    def call(client, *args, **kwargs):
        if client.transport is None and client.runner is None and not client._token:
            cwd = _cwd(client)
            config = _config_dir(client.env, cwd)
            if config != client._config or client.scope != client._credential_scope():
                # Do not change the account of another call in flight.
                client = copy(client)
                client.cwd = cwd
                client._config = config
                client.scope = client._credential_scope()
        return request(client, *args, **kwargs)

    return call


class GitHubClient:
    def __init__(
        self,
        *,
        cache_dir=None,
        env=None,
        cwd=None,
        transport=None,
        runner=None,
        clock=time.time,
        max_response_bytes=None,
        allow_stale=False,
        cache_ttl_seconds=CACHE_TTL_SECONDS,
        cache_max_bytes=CACHE_MAX_BYTES,
        caller_budget: CallerBudget | None = None,
    ):
        self.env = colour_safe_environment(env)
        self.cwd = cwd
        self.transport = transport
        self.runner = runner
        self.clock = clock
        self.allow_stale = allow_stale
        self.caller_budget = caller_budget
        if max_response_bytes is not None and (type(max_response_bytes) is not int or max_response_bytes < 0):
            raise ValueError("invalid GitHub response byte limit")
        if (
            type(cache_ttl_seconds) not in (int, float)
            or not math.isfinite(cache_ttl_seconds)
            or cache_ttl_seconds <= 0
        ):
            raise ValueError("invalid GitHub cache TTL")
        if type(cache_max_bytes) is not int or cache_max_bytes < 0:
            raise ValueError("invalid GitHub cache byte limit")
        self.cache_ttl_seconds = cache_ttl_seconds
        self.cache_max_bytes = cache_max_bytes
        self.max_response_bytes = max_response_bytes
        self._configure_host(canonical_host(self.env.get("GH_HOST", "github.com")))
        self.cache_dir = Path(cache_dir) if cache_dir is not None else _cache_directory()
        self._memory_db = None
        self._pace_memory_db = None

    def _configure_host(self, host):
        """Select credentials and scope from an authority already canonicalised at entry."""
        self.host = host
        self.env = {**self.env, "GH_HOST": host}
        # A digest isolates credentials without storing credentials or account IDs.
        self._token = _env_token(self.env, host)
        self._config = _config_dir(self.env, _cwd(self))
        self.scope = self._credential_scope()

    def _credential_scope(self):
        credential = self._token
        if not credential:
            try:
                credential = hashlib.sha256((self._config / "hosts.yml").read_bytes()).hexdigest()
            except OSError:
                credential = "unconfigured-cli"
        return hashlib.sha256((self.host + "\0" + credential).encode()).hexdigest()

    @contextmanager
    def _db(self, *, quick=False):
        for attempt in range(2):
            path = ":memory:"
            if self.cache_dir is not None:
                try:
                    self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                    candidate = self.cache_dir / "cache.sqlite3"
                    if candidate.exists() and not os.access(candidate, os.W_OK):
                        raise OSError("cache database is read-only")
                    path = candidate
                except OSError:
                    self.cache_dir = None
                    path = ":memory:"
            # The file this connection is about to open: only it may be set aside as damaged. Read
            # before connecting, so a replacement that appears afterwards is never taken for it.
            generation = github_usage.file_identity(path) if self.cache_dir is not None else None
            try:
                db = self._memory_db if self._memory_db is not None else _open_cache(path)
                if quick:
                    # Optional work (the usage count) waits a quarter second at most, from the first statement on.
                    db.execute("PRAGMA busy_timeout=250")
                if self.cache_dir is None:
                    self._memory_db = db
                else:
                    with suppress(OSError):
                        os.chmod(path, 0o600)
                for statement in CACHE_SCHEMA:
                    db.execute(
                        statement.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ").replace(
                            "CREATE INDEX ", "CREATE INDEX IF NOT EXISTS "
                        )
                    )
                if not quick:
                    _maintain_cache(db, self.clock(), self.cache_ttl_seconds, self.cache_max_bytes)
                break
            except (sqlite3.OperationalError, sqlite3.DatabaseError, OSError) as error:
                if self.cache_dir is not None:
                    if "db" in locals() and db is not self._memory_db:
                        with suppress(Exception):
                            db.close()
                    # Another process holds the writer lock. Keep the shared file; the
                    # caller retries it. Switching to memory would hide later 304s and budgets.
                    if _transient_lock(error):
                        raise
                    if github_usage.corrupt(error):
                        # A damaged cache is rebuilt, not abandoned: without it every read is
                        # charged in full and budget observations stop reaching other callers.
                        # This client continues in memory; the next one opens a fresh file.
                        github_usage.set_aside(path, generation)
                    self.cache_dir = None
                    if attempt == 0:
                        continue
                raise
        changed = False
        try:
            with db:
                changes = db.total_changes
                yield db
                changed = db.total_changes != changes
            # Size accounting is a read of every response row. Running it inside the
            # write transaction above holds the exclusive lock for the whole scan, and
            # eight writers near the cap then wait past the lock timeout. Commit the
            # response first, then prune in its own transaction so the deletes commit
            # before this connection closes.
            if changed and not quick:
                with db:
                    _maintain_cache(db, self.clock(), self.cache_ttl_seconds, self.cache_max_bytes)
        except sqlite3.DatabaseError as error:
            # As above: the caller falls back to memory, and the next client opens a fresh file.
            if self.cache_dir is not None and github_usage.corrupt(error):
                github_usage.set_aside(self.cache_dir / "cache.sqlite3", generation)
            raise
        finally:
            if self.cache_dir is not None:
                db.close()

    def _read(self, work):
        """Read the cache, using memory for an unavailable file without abandoning a locked file."""
        for attempt in range(2):
            try:
                with self._db() as db:
                    return work(db)
            except sqlite3.DatabaseError as error:
                if _transient_lock(error):
                    # Admission used to continue with an unknown cache and budget on
                    # a lock timeout. Keep that behavior for this call only; changing
                    # client state would hide the shared etags and budgets after unlock.
                    with closing(_open_cache(":memory:")) as db:
                        for statement in CACHE_SCHEMA:
                            db.execute(statement)
                        return work(db)
                if attempt or self.cache_dir is None or not github_usage.corrupt(error):
                    raise
                self.cache_dir = None

    @contextmanager
    def _pace_db(self):
        """Open the sibling pace queue database beside cache.sqlite3 so cache.sqlite3's schema stays exact."""
        if self.cache_dir is None:
            if getattr(self, "_pace_memory_db", None) is None:
                self._pace_memory_db = _open_cache(":memory:")
            with self._pace_memory_db as db:
                yield db
            return
        self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.cache_dir / "pace.sqlite3"
        generation = github_usage.file_identity(path)
        db = _open_cache(path)
        try:
            db.execute("PRAGMA busy_timeout=250")
            with suppress(OSError):
                os.chmod(path, 0o600)
            with db:
                yield db
        except sqlite3.DatabaseError as error:
            if github_usage.corrupt(error):
                github_usage.set_aside(path, generation)
            raise
        finally:
            db.close()

    def _pace(self, request, endpoint, pool, timeout):
        """Reserve a send in usage before I/O, FIFO per caller across processes. Never sleep with SQLite open."""
        requests_end, caller = _REQUESTS_END.get(), github_usage.caller()
        short_limit = requests_end is not None and requests_end - time.monotonic() < PACE_SHORT_LIMIT_SECONDS
        waited, slot, ticket, inspected = False, None, None, False
        best_ahead, last_granted, progress_at = None, None, time.monotonic()
        try:
            while request.call_class != "landing":
                kept = self.cache_dir, self._memory_db
                wait, refusal = 0.0, None
                try:
                    with _PACE_LOCK, self._pace_db() as pace_db:
                        pace_db.execute("BEGIN IMMEDIATE")
                        at = time.time()
                        pace_db.execute("CREATE TABLE IF NOT EXISTS pace_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, caller TEXT, expires REAL)")
                        pace_db.execute("CREATE TABLE IF NOT EXISTS pace_progress (caller TEXT PRIMARY KEY, granted INTEGER NOT NULL)")
                        pace_db.execute("DELETE FROM pace_queue WHERE expires<=?", (at,))
                        if ticket is None:
                            ahead = pace_db.execute("SELECT count(*) FROM pace_queue WHERE caller=?", (caller,)).fetchone()[0]
                        else:
                            ahead = pace_db.execute("SELECT count(*) FROM pace_queue WHERE caller=? AND id<?", (caller, ticket)).fetchone()[0]
                        effective_ahead = 0 if short_limit else ahead
                        try:
                            with self._db(quick=True) as db:
                                db.execute("BEGIN IMMEDIATE")
                                github_usage.record(db, endpoint=endpoint, status=None, pool=pool, now=at)
                                rowid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
                                rows = db.execute(
                                    "SELECT at FROM usage WHERE at>? AND at<=? AND caller=? AND coalesce(outcome,'sent')='sent' "
                                    "AND rowid!=? ORDER BY at ASC", (at - 60, at, caller, rowid),
                                ).fetchall()
                                prior = [r[0] for r in rows]
                                # Queued callers reserve slots FIFO; short-limit callers (<100s) keep live-capacity behavior.
                                if len(prior) + effective_ahead < CALLS_PER_MINUTE:
                                    slot = rowid, at
                                    if not short_limit:
                                        pace_db.execute(
                                            "INSERT INTO pace_progress(caller, granted) VALUES(?,1) ON CONFLICT(caller) DO UPDATE SET granted=granted+1",
                                            (caller,),
                                        )
                                        if ticket is not None:
                                            pace_db.execute("DELETE FROM pace_queue WHERE id=?", (ticket,))
                                            ticket = None
                                    break
                                db.rollback()
                        except (sqlite3.Error, OSError) as error:
                            raise _CachePaceError from error
                        granted = (pace_db.execute("SELECT granted FROM pace_progress WHERE caller=?", (caller,)).fetchone() or (0,))[0]
                        now_mono = time.monotonic()
                        if best_ahead is None or (ahead < best_ahead and granted > last_granted):
                            best_ahead, last_granted, progress_at = ahead, granted, now_mono
                        need = len(prior) + effective_ahead - CALLS_PER_MINUTE + 1
                        wait = max(0.0, prior[min(need, len(prior)) - 1] + 60 - at) if prior else 0.05  # not-a-parameter: yield for open slot claim
                        stall_end = progress_at + PACE_STALL_SECONDS
                        wait_end = stall_end if requests_end is None else min(stall_end, requests_end)
                        if now_mono + wait >= wait_end:
                            if ticket is not None:
                                pace_db.execute("DELETE FROM pace_queue WHERE id=?", (ticket,))
                                ticket = None
                            refusal = ("pacing", math.ceil(self.clock() + (wait or 1)))
                        elif not short_limit and (request.inspect is None or inspected):
                            expires = at + wait + 30
                            if ticket is None:
                                ticket = pace_db.execute("INSERT INTO pace_queue(caller, expires) VALUES(?,?)", (caller, expires)).lastrowid
                            elif not pace_db.execute("UPDATE pace_queue SET expires=? WHERE id=?", (expires, ticket)).rowcount:
                                pace_db.execute("INSERT OR IGNORE INTO pace_queue(id, caller, expires) VALUES(?,?,?)", (ticket, caller, expires))
                except (sqlite3.Error, OSError, _CachePaceError):
                    slot = None  # Usage is best effort, independently of admission and budget observations.
                    break
                finally:
                    self.cache_dir, self._memory_db = kept
                if request.inspect is not None and not inspected:
                    if request.inspect():
                        break
                    inspected = True
                    if refusal is None:
                        continue
                if refusal:
                    return timeout, None, refusal
                if wait:
                    time.sleep(wait)
                waited = True
                refusal = self._read(lambda db: _admit(db, self.scope, request, self.clock(), caller_budget=self._effective_budget()))
                if refusal:
                    return timeout, None, refusal
        finally:
            if ticket is not None:
                with suppress(sqlite3.Error, OSError), _PACE_LOCK, self._pace_db() as pace_db:
                    pace_db.execute("DELETE FROM pace_queue WHERE id=?", (ticket,))
        if waited and requests_end is not None:
            left = requests_end - time.monotonic()
            if left <= 0:
                if slot:
                    self._count(endpoint, 599, pool=pool, slot=slot)
                return timeout, None, ("pacing", math.ceil(self.clock() + 1))
            timeout = left if timeout is None else min(timeout, left)
        return timeout, slot, None

    def _count(self, endpoint, status, *, pool, outcome="sent", limit=None, slot=None):
        """Count one call in a short transaction of its own, after the call's writes committed.

        ``limit`` is the refusal or limit response's ``(reason, reset_at)``; the row keeps the
        seconds left until that reset, never the reset itself. Best effort: the connection and the
        write lock together wait at most a quarter second, and a row SQLite refuses, or a file that
        cannot be opened in that time, drops the row. Counting never changes where this client keeps
        its budget: whatever it did to the cache connection state (a lock, a file set aside as
        damaged), the client's own view stays as it was.
        """
        reason, reset = limit if limit is not None else (None, None)
        reset_in = max(0, int(reset - self.clock())) if type(reset) is int else None
        kept = self.cache_dir, self._memory_db
        try:
            with suppress(sqlite3.Error, OSError), self._db(quick=True) as db:
                if slot is not None:
                    if status == 599:
                        db.execute("DELETE FROM usage WHERE rowid=? AND at=?", slot)
                    else:
                        values = (status, outcome, reason, reset_in, *slot)
                        db.execute("UPDATE usage SET status=?,outcome=?,reason=?,reset_in=? WHERE rowid=? AND at=?", values)
                    return
                github_usage.record(
                    db, endpoint=endpoint, status=status, pool=pool, outcome=outcome, reason=reason, reset_in=reset_in
                )
        finally:
            self.cache_dir, self._memory_db = kept

    def _send(self, method, endpoint, headers, body, timeout):
        if self.transport:
            response = self.transport(method, endpoint, headers, body, timeout)
            return self._bounded_response(response)
        executable = self.env.get("AGENT_REAL_GH", "gh")
        if self.runner is None:
            from lu_machinery.opsec.prepublish import PublishBlocked, real_gh

            # A script injected in place of gh implements the command
            # interface. It need not implement credential lookup at all.
            try:
                executable = real_gh({**self.env, "AGENT_ORIGINAL_PATH": self.env.get("PATH", os.defpath)})
                with open(executable, "rb") as program:
                    adapter = program.read(2) == b"#!"
            except (PublishBlocked, OSError):
                executable, adapter = None, False
            # Remove the one-release fallback on 2027-01-29. Decide before
            # sending anything. A failed exchange never falls through to gh.
            authorization = any(name.lower() == "authorization" for name in headers)
            if not adapter and self.env.get("LU_GITHUB_USE_GH") != "1" and self.host != "github.localhost":
                if not (executable or self._token or authorization):
                    return _unavailable()
                url = _api_url(self.host, endpoint)
                try:
                    proxy = _https_proxy(self.env, urlsplit(url))
                    supported = not proxy or urlsplit(proxy).scheme == "http"
                except ValueError:
                    return _unavailable()
                if supported:
                    exchange = _HTTPSRequest(self, executable, timeout)
                    return self._bounded_response(exchange.send(method, url, headers, body))
            if not executable or authorization:
                return _unavailable()  # Never put a caller-supplied credential in argv.
        command = [executable, "api", "--include", "--method", method, endpoint]
        if self.host != "github.com":
            command.extend(["--hostname", self.host])
        for name, value in headers.items():
            command.extend(["-H", f"{name}: {value}"])
        if body is not None:
            command.extend(["--input", "-"])
        executor = self.runner or _transport_process
        # The response ceiling bounds the body; its frame comes first (:func:`_frame`).
        bounds = {"limit": self.max_response_bytes, "framed": True} if executor is _transport_process else {}
        proc = executor(
            command,
            **bounds,
            input=body,
            capture_output=True,
            env=self.env,
            cwd=_cwd(self),
            timeout=timeout,
            check=False,
        )
        raw = proc.stdout.encode() if isinstance(proc.stdout, str) else proc.stdout or b""
        # Injected existing runners can supply plain JSON; real transports must
        # provide the HTTP status and budget headers.
        if self.runner and not ANSI.sub(b"", raw).startswith(b"HTTP/"):
            return self._bounded_response(Response(200 if proc.returncode == 0 else 500, {}, raw))
        framed = _frame(raw)
        if framed is None:
            return _unavailable()
        return self._bounded_response(framed[0])

    def _effective_budget(self) -> CallerBudget | None:
        return active_caller_budget(self.caller_budget)

    def core_budget_status(self, *, caller_budget: CallerBudget | None = None) -> tuple[str, int] | None:
        """Read-only admission check for an ordinary ``core`` call against shared pool + caller budget."""
        policy = caller_budget if caller_budget is not None else self._effective_budget()
        now = self.clock()
        refusal: tuple[str, int] | None = self._read(
            lambda db: _admission(db, self.scope, ("core",), None, now, caller_budget=policy)
        )
        return refusal

    def _bounded_response(self, response):
        if self.max_response_bytes is not None and len(response.body) > self.max_response_bytes:
            return Response(413, response.headers, b'{"message":"github_response_too_large"}')
        return response

    @_with_current_account
    def request(
        self,
        method,
        endpoint,
        *,
        payload=None,
        timeout=30,
        fresh=False,
        allow_stale=None,
        headers=None,
        raw_response=False,
        monitor_pr_version: str | None = None,
    ):
        method = method.upper()
        allow_stale = self.allow_stale if allow_stale is None else allow_stale
        host_class, resource_path = _canonical_endpoint(endpoint, self.host)
        if host_class == "rejected":
            raise ValueError("GitHub endpoint host mismatch")
        # A body the opener sends itself (http_open) is read only if admission needs it.
        deferred_body = payload.capture if isinstance(payload, _DeferredBody) else None
        raw = None if deferred_body else _payload_bytes(payload)
        graphql = resource_path == "graphql"
        resource = _endpoint_bucket(resource_path)
        normalized = _normalize(method, resource_path, (resource,), deferred_body or raw)
        key = hashlib.sha256(
            (
                method
                + "\0"
                + endpoint
                + "\0"
                + json.dumps(headers or {}, sort_keys=True)
                + ("raw" if raw_response else "json")
            ).encode()
            + (raw or b"")
        ).hexdigest()
        cacheable = (
            normalized.read
            and not raw_response
            and not any(
                name.lower() == "accept" and value == "application/octet-stream"
                for name, value in (headers or {}).items()
            )
            and not re.search(r"/(?:releases/assets/\d+|artifacts/\d+/zip)$", resource_path)
        )
        now = self.clock()
        budget_policy = self._effective_budget()

        def admit(db):
            cached = (
                db.execute(
                    f"SELECT body,headers,at FROM cache WHERE scope=? AND key=? AND ({_CACHE_RESPONSE}) "
                    "AND at>? AND length(body)>0 AND (? IS NULL OR length(body)<=?)",
                    (
                        self.scope,
                        key,
                        now - self.cache_ttl_seconds,
                        self.max_response_bytes,
                        self.max_response_bytes,
                    ),
                ).fetchone()
                if cacheable
                else None
            )
            if not cacheable or (cached and json_depth.loads(cached[1], max_depth=_JSON_MAX_DEPTH).get("_github_binary")):
                cached = None
            elif cached and graphql:
                try:
                    parse_graphql_envelope(cached[0])
                except GitHubGraphQLEnvelopeError:
                    cached = None
            core_row = None
            if resource == "core" and budget_policy is not None:
                row = db.execute(
                    "SELECT remaining,reset FROM budget WHERE scope=? AND resource='core'",
                    (self.scope,),
                ).fetchone()
                if row is not None and not _observation_reset_ignored("core", row[1], now):
                    core_row = (row[0], row[1])
            return cached, _admit(db, self.scope, normalized, now, caller_budget=budget_policy), core_row

        try:
            cached, refusal, observed_core = self._read(admit)
        except GitHubUnpreparedRequest as refused:
            return _unprepared(refused.reason)

        # A fresh Monitor listing can validate just these GETs. Keep its version in the
        # existing scoped row, never on the wire. A local hit does not renew retention.
        if monitor_pr_version and not (
            cacheable and method == "GET" and not fresh
            and re.fullmatch(r"repos/[^/]+/[^/]+/(?:issues/\d+/comments|pulls/\d+/reviews)", resource_path)
        ):
            monitor_pr_version = None
        version_key = ":monitor-pr-version"  # not a legal HTTP header name
        cached_headers = json_depth.loads(cached[1], max_depth=_JSON_MAX_DEPTH) if cached else {}
        prior_version = cached_headers.pop(version_key, None)

        def stored_headers(headers):
            if monitor_pr_version and headers.get("etag"):
                return {**headers, version_key: monitor_pr_version}
            return headers

        def deferred(reason, reset):
            if allow_stale and cached and not fresh and self.clock() - cached[2] < self.cache_ttl_seconds:
                return _limited(
                    reason,
                    reset,
                    value=_cached_value(cached, graphql=graphql),
                    stale=True,
                    age_seconds=max(0, now - cached[2]),
                    headers=cached_headers,
                )
            return _limited(reason, reset)

        template = github_usage.endpoint_template(method, resource_path)

        def refused_response(refusal):
            if budget_policy is not None and resource == "core" and normalized.settled_class() is None:
                budget_policy.note_refusal()
            answer = deferred(*refusal)
            if normalized.settled_class() != "landing":
                self._count(
                    template, None, pool=resource, outcome="cache_hit" if answer.stale else "refused", limit=refusal
                )
            return answer

        if refusal is not None:
            return refused_response(refusal)
        if monitor_pr_version and prior_version == monitor_pr_version and cached_headers.get("etag"):
            try:
                saved = _cached_value(cached)
            except (TypeError, ValueError, RecursionError):
                # A corrupt document cannot satisfy a 304 either.
                cached = None
            else:
                if isinstance(saved, list) and all(isinstance(row, dict) for row in saved):
                    self._count(template, None, pool=resource, outcome="cache_hit")
                    return Result(saved, headers=cached_headers)
        try:
            timeout, slot, refusal = self._pace(normalized, template, resource, timeout)
        except GitHubUnpreparedRequest as refused:
            return _unprepared(refused.reason)
        now = self.clock()
        if refusal:
            return refused_response(refusal)
        reserved_core_budget = False
        if budget_policy is not None and resource == "core" and normalized.settled_class() is None:
            admitted, cap_refusal = budget_policy.reserve(now, observed_core=observed_core)
            if not admitted and cap_refusal is not None:
                answer = deferred(*cap_refusal)
                self._count(
                    template, None, pool=resource, outcome="cache_hit" if answer.stale else "refused", limit=cap_refusal, slot=slot
                )
                return answer
            reserved_core_budget = True
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", **(headers or {})}
        if cached and method == "GET" and cached_headers.get("etag"):
            headers["If-None-Match"] = cached_headers["etag"]
        sent_status: int | None = None
        response_core: tuple[int, int] | None = None
        try:
            response = self._send(method, endpoint, headers, raw, timeout)
            sent_status = response.status
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
            resp_pool = resp_headers.get("x-ratelimit-resource", resource)
            resp_budget = _budget_headers(resp_headers)
            if resp_pool == "core" and resp_budget is not None and not _observation_reset_ignored("core", resp_budget[1], now):
                response_core = resp_budget
        finally:
            if slot and (sent_status in (None, 599) or normalized.settled_class() == "landing"):
                self._count(template, 599, pool=resource, slot=slot)
            if reserved_core_budget and budget_policy is not None:
                # 304 Not Modified does not consume GitHub core quota; 599 has no confirmed response.
                budget_policy.release(
                    now,
                    charged=(sent_status not in (304, 599)),
                    observed_core=response_core,
                    prior_core=observed_core,
                )
        h = {k.lower(): v for k, v in response.headers.items()}
        budget = _budget_headers(h)
        reset = None
        result = _response_result(
            response,
            h,
            graphql=graphql,
            raw_response=raw_response or headers.get("Accept") == "application/octet-stream",
            reset_at=budget[1] if budget else None,
            now=now,
        )
        limit = _limit_hold(response, now, graphql=graphql, result=result)
        observed_pool = h.get("x-ratelimit-resource", resource)
        limited = (
            _limit_refusal(
                limit,
                {observed_pool: budget} if budget is not None else {},
                (resource,),
                normalized.settled_class(),
                now,
            )
            if limit is not None
            else ("pool_exhausted", result.reset_at)
            if result.error == "github_rate_limited"
            else None
        )
        # Count upstream rate-limit responses on the active caller budget so mid-refresh guards
        # (for example, snapshot collector cache preservation) observe upstream 429/403 limits too.
        if limited is not None and budget_policy is not None and resource == "core" and normalized.settled_class() is None:
            budget_policy.note_refusal()
        if cacheable and method == "GET" and response.status == 200 and not response.body:
            # Keep a missing JSON document distinct from a valid JSON null.
            result.value = response.body
        value = result.value
        # 599 has no confirmed response. Landing calls never count.
        counted = response.status != 599 and normalized.settled_class() != "landing"
        # ``limited`` reconciled with the budgets other callers committed, read before this call's
        # own writes: what the refusal reports when those writes cannot get the writer lock. A
        # reader still gets in while another connection holds that lock without committing.
        committed = limited

        def visible():
            """Caller-visible result, independent of whether the cache write lands.

            A lock timeout must not return the preliminary 304 or rate-limit error.
            Conditional freshness and Retry-After handling use data already in memory.
            """
            if committed is not None:
                return deferred(*committed)
            if response.status == 304:
                if not cached or self.clock() - cached[2] >= self.cache_ttl_seconds:
                    return Result(status=304, error="github_cache_miss", headers=h)
                merged = {**cached_headers, **h}
                return Result(_cached_value(cached, graphql=graphql), status=304, headers=merged)
            return result

        try:
            for persist_attempt in range(2):
                try:
                    with self._db() as db:
                        if committed is not None:
                            committed = _stored_refusal(
                                committed, db, self.scope, (resource,), normalized.settled_class(), now
                            )
                        # Share the response commit. Complete usage first so its failure cannot roll back budgets.
                        if counted and slot and not limited and response.status in (200, 304) and (budget or cacheable):
                            with suppress(sqlite3.Error):
                                db.execute("UPDATE usage SET status=? WHERE rowid=? AND at=?", (response.status, *slot))
                                counted = False
                        if budget is not None:
                            remaining, reset = budget
                            _store_budget(db, self.scope, observed_pool, remaining, reset, now=now)
                        if limit is not None:
                            holds, reset, _reason = limit
                            for hold in holds:
                                _store_budget(db, self.scope, hold, 0, reset, now=now)
                            limited = _stored_refusal(
                                limited, db, self.scope, (resource,), normalized.settled_class(), now
                            )
                            return deferred(*limited)
                        if response.status == 304:
                            if not cached or self.clock() - cached[2] >= self.cache_ttl_seconds:
                                return Result(status=304, error="github_cache_miss", headers=h)
                            # 304 is authoritative freshness; its remaining header is used,
                            # never decremented locally.
                            h = {**cached_headers, **h}
                            db.execute(
                                "UPDATE cache SET at=?,headers=? WHERE scope=? AND key=? AND at<=? "
                                "AND at=? AND body=? AND headers=?",
                                (now, json.dumps(stored_headers(h)), self.scope, key, now, cached[2], cached[0], cached[1]),
                            )
                            return Result(_cached_value(cached, graphql=graphql), status=304, headers=h)
                        if result.error == "github_rate_limited":
                            reset = result.reset_at
                            _store_budget(db, self.scope, resource, 0, reset, now=now)
                            limited = _stored_refusal(
                                limited, db, self.scope, (resource,), normalized.settled_class(), now
                            )
                            return deferred(*limited)
                        if result.error or isinstance(value, bytes):
                            return result
                        if resource_path == "rate_limit" and isinstance(value, dict):
                            for name, rate in value.get("resources", {}).items():
                                if (
                                    name != "graphql"  # REST sees only one of the GraphQL counters.
                                    and isinstance(rate, dict)
                                    and type(rate.get("remaining")) is int
                                    and type(rate.get("reset")) is int
                                ):
                                    _store_budget(db, self.scope, name, rate["remaining"], rate["reset"], now=now)
                        if cacheable and response.body:
                            if len(response.body) <= CACHE_MAX_BODY_BYTES:
                                _store_cache(db, self.scope, key, response.body, stored_headers(h), now)
                            else:
                                db.execute("DELETE FROM cache WHERE scope=? AND key=? AND at<=?", (self.scope, key, now))
                    break
                except (sqlite3.OperationalError, sqlite3.DatabaseError, OSError) as error:
                    if _transient_lock(error):
                        if persist_attempt == 0:
                            continue
                        limited = committed
                        return visible()
                    if self.cache_dir is not None:
                        self.cache_dir = None
                        if persist_attempt == 0:
                            continue
                    limited = committed
                    if limited is not None:
                        return deferred(*limited)
                    return result
            return result
        finally:
            if counted:
                self._count(template, response.status, pool=resource, limit=limited, slot=slot)


def _api_hosts(host):
    """Hosts whose absolute URLs are this client's own API endpoints."""
    host = canonical_host(host)
    if host == "github.com" or host.endswith(".ghe.com"):
        return {host, "api." + host, "uploads." + host}
    return {host}


def _canonical_endpoint(endpoint, host="github.com"):
    """Return host admission class and normalised path; only ``None`` is unknown.

    Both transports refuse foreign or ambiguous absolute URLs. API host
    identity uses the same boundary as credentials and budget scopes.
    """
    if endpoint is None:
        return "unknown", None
    # Reject controls before splitting queries/fragments or URL parsing can discard them.
    # Keep the existing leading-space refusal; query-value spaces remain valid.
    if any(ord(char) < 32 or ord(char) == 127 for char in endpoint) or endpoint.startswith(" "):
        return "rejected", endpoint
    # gh accepts leading slashes and bare x:y as relative endpoint paths.
    # Only an initial scheme selects a host; query and fragment text never do.
    # The explicit ^ keeps the scan to one start position: linear on any input.
    absolute = re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", endpoint) is not None
    endpoint_path = re.split(r"[?#]", endpoint, maxsplit=1)[0]
    if not absolute:
        return "relative", endpoint_path.lstrip("/")
    try:
        parsed = urlsplit(endpoint_path)
        hostname = canonical_host(endpoint_path)
        if parsed.scheme not in {"http", "https"} or hostname not in _api_hosts(host):
            return "rejected", endpoint
    except ValueError:
        return "rejected", endpoint
    path = parsed.path.lstrip("/")
    # gh sends absolute URLs unchanged; GHES uses /api/v3/ for REST
    # and /api/graphql for GraphQL. Never strip these on public hosts.
    if hostname not in _api_hosts("github.com") and not hostname.endswith(".ghe.com"):
        if path.startswith("api/v3/"):
            path = path.removeprefix("api/v3/")
        elif path == "api/graphql":
            path = "graphql"
    return "api", path


def _resource_path(endpoint, host="github.com"):
    """Compatibility view of the shared endpoint canonicalizer's resource path."""
    return _canonical_endpoint(endpoint, host)[1]


def _endpoint_bucket(resource_path):
    """Rate-limit bucket of a normalised path; interior and trailing segments never select one."""
    if resource_path == "graphql":
        return "graphql"
    if resource_path == "search/code":
        return "code_search"
    return "search" if resource_path.startswith("search/") else "core"


def _options(args, *, valued_flags=None, canonicalize_hosts=False):
    options, positional = {}, []
    valued = {
        "--repo",
        "-R",
        "--json",
        "--jq",
        "-q",
        "--template",
        "--state",
        "--head",
        "--base",
        "--limit",
        "-L",
        "--search",
        "--label",
        "--author",
        "--assignee",
        "--branch",
        "--event",
        "--workflow",
        "--status",
        "--created",
        "--commit",
        "--job",
        "--pattern",
        "-p",
        "--output",
        "-O",
        "--dir",
        "-D",
        "--method",
        "-X",
        "--input",
        "--header",
        "-H",
        "--field",
        "-F",
        "--raw-field",
        "-f",
        "--hostname",
        "-t",
        "--cache",
        "--preview",
        "--title",
        "--body",
        "--body-file",
        "--match-head-commit",
        "--subject",
        "--comment",
        "--reason",
        "--ref",
        "--name",
        "--color",
        "--description",
        "--milestone",
        "--add-label",
        "--remove-label",
        "--target",
        "--notes-file",
        "-s",
        "-B",
        "-l",
        "-S",
        "-A",
        "-a",
        "-w",
        "-b",
        "-e",
        "-c",
    }
    if valued_flags is not None:
        valued = valued_flags
    iterator = iter(enumerate(args))
    for index, arg in iterator:
        if arg == "--":
            positional.extend(value for _, value in iterator)
            break
        if arg.startswith("-"):
            flag, eq, value = arg.partition("=")
            if not eq and len(flag) > 2 and flag[:2] in valued:
                flag, value = flag[:2], flag[2:]
            elif not eq and flag in valued:
                value_index, value = next(iterator, (None, True))
            elif not eq:
                value = True
            if canonicalize_hosts and flag == "--hostname":
                value = canonical_host(value)
                if eq:
                    args[index] = flag + "=" + value
                else:
                    args[value_index] = value
            options.setdefault(flag, []).append(value)
        else:
            positional.append(arg)
    return options, positional


def _opt(options, *keys, default=None):
    return next((options[k][-1] for k in keys if k in options), default)


def _repo(options, client):
    repo = _opt(options, "--repo", "-R") or client.env.get("GH_REPO") or client.env.get("GITHUB_REPOSITORY")
    if repo:
        return repo.removeprefix("github.com/")
    from lu_machinery.opsec.gh_snapshot import repository

    value = repository(Path(_cwd(client) or Path.cwd()), _without_tokens(client.env))
    if value == "unknown":
        raise ValueError("GitHub repository unresolved")
    return value.split("/", 1)[1]


def next_link(headers: dict[str, str]) -> str | None:
    """Return the next page URL advertised in GitHub's Link header."""
    match = re.search(r'<([^>]+)>;\s*rel=(?:"next"|next)(?=\s*[,;]|\s*$)', headers.get("link", ""))
    return match.group(1) if match else None


def _pages(client, endpoint, *, timeout, fresh, paginate, limit=None, items=lambda value: value):
    pages = []
    count = 0
    for _ in range(100):
        result = client.request("GET", endpoint, timeout=timeout, fresh=fresh)
        if result.error:
            return result
        pages.append(result)
        if limit is not None:
            count += len(items(result.value))
            if count >= limit:
                return pages
        endpoint = next_link(result.headers) if paginate else None
        if not endpoint:
            return pages
    return Result(error="github_pagination_limit")


def _counted_pages(client, endpoint, key, *, incomplete, timeout, fresh):
    """Every page of a ``{total_count, key: [...]}`` collection as one result, else ``incomplete``.

    A head can carry more than one page of check runs; ``gh``'s own rollup reads them all.
    Every page must carry the collection and an integer ``total_count``: a body that omits
    either (``{}``, for instance) is not an empty collection, it is a partial response. A
    walk of several pages must also be exact: every page carries the same total, the
    collected records number exactly that total, and every record keeps a distinct integer
    id, so a record repeated by a shifting walk cannot stand in for a missed one. A single
    page is incomplete when its total exceeds the records it holds.
    """
    pages = _pages(client, endpoint, timeout=timeout, fresh=fresh, paginate=True)
    if isinstance(pages, Result):
        return pages
    if not all(
        isinstance(page.value, dict)
        and isinstance(page.value.get(key), list)
        and type(page.value.get("total_count")) is int
        for page in pages
    ):
        return Result(error=incomplete)
    total = pages[0].value["total_count"]
    rows = [row for page in pages for row in page.value[key]]
    if total > len(rows):
        return Result(error=incomplete)
    if len(pages) > 1:
        ids = [row.get("id") if isinstance(row, dict) else None for row in rows]
        if (
            total != len(rows)
            or any(page.value["total_count"] != total for page in pages)
            or any(type(value) is not int for value in ids)
            or len(set(ids)) != len(ids)
        ):
            return Result(error=incomplete)
    result = pages[0]
    result.value = {**result.value, key: rows}
    return _merge_observation(result, *pages[1:])


def _merge_observation(result, *observations):
    for other in observations:
        result.stale |= other.stale
        result.age_seconds = max(result.age_seconds, other.age_seconds)
        if other.reset_at is not None:
            result.reset_at = other.reset_at
        if other.reason is not None:
            result.reason = other.reason
    return result


# Forward-only, off-request CI attempt reads (#1615). The model-stats collector calls these from its scheduled
# subcommand, never from a Monitor request. Every read is a current (``fresh``) conditional request; an error, a
# stale answer, a malformed page or a collection that cannot be proven whole raises ``GitHubIncompleteRead`` with a
# typed reason, so a caller records an incomplete interval instead of a silently truncated one. Check runs are read
# with ``filter=all`` (GitHub's default ``latest`` hides same-head reruns), and no reader searches the 1,000-result
# ``actions/runs`` backfill: the run inventory is the CI workflow's own runs created since a watermark.
INVENTORY_RESULT_CAP = 1000


class GitHubIncompleteRead(RuntimeError):
    """A forward-only read that could not be proven current and whole; ``reason`` is a short typed code."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _current(client, endpoint, *, timeout):
    result = client.request("GET", endpoint, timeout=timeout, fresh=True)
    if result.error or result.stale:
        raise GitHubIncompleteRead(result.error or "github_stale_answer")
    return result


def counted_collection(client, endpoint, key, *, timeout=30) -> list:
    """Every record of a ``{total_count, key: [...]}`` collection, proven whole (``_counted_pages``)."""
    result = _counted_pages(client, endpoint, key, incomplete="github_collection_incomplete", timeout=timeout,
                            fresh=True)
    if result.error or result.stale:
        raise GitHubIncompleteRead(result.error or "github_stale_answer")
    rows: list = result.value[key]
    return rows


def _iso_time(raw):
    from datetime import datetime

    if not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def pulls_updated_since(client, repo, since, *, timeout=30) -> list[dict]:
    """Pull requests updated at or after ``since`` (an aware datetime), newest first, de-duplicated by number.

    The walk is complete when it reaches a pull request updated before ``since`` or the last page. A pull request
    updated during the walk can move to an already read page; its update is after this read started, so the next
    read (from this read's start) sees it.
    """
    endpoint = f"repos/{repo}/pulls?state=all&sort=updated&direction=desc&per_page=100"
    found: dict[int, dict] = {}
    for _ in range(100):
        result = _current(client, endpoint, timeout=timeout)
        page = result.value
        if not isinstance(page, list):
            raise GitHubIncompleteRead("github_pulls_malformed")
        for row in page:
            updated = _iso_time(row.get("updated_at")) if isinstance(row, dict) else None
            if updated is None or type(row.get("number")) is not int:
                raise GitHubIncompleteRead("github_pulls_malformed")
            if updated < since:
                return list(found.values())
            found.setdefault(row["number"], row)
        following = next_link(result.headers)
        if not following:
            return list(found.values())
        endpoint = following
    raise GitHubIncompleteRead("github_pagination_limit")


def workflow_runs_created_since(client, repo, workflow, since, *, timeout=30) -> list[dict]:
    """Every ``pull_request`` run of one workflow created at or after ``since``; refuses a capped inventory."""
    stamp = since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    endpoint = (f"repos/{repo}/actions/workflows/{quote(workflow, safe='')}/runs?event=pull_request"
                f"&created={quote('>=' + stamp, safe='')}&per_page=100")
    rows = counted_collection(client, endpoint, "workflow_runs", timeout=timeout)
    if len(rows) >= INVENTORY_RESULT_CAP:
        raise GitHubIncompleteRead("github_run_inventory_capped")
    return rows


def workflow_run(client, repo, run_id, *, timeout=30) -> dict:
    value = _current(client, f"repos/{repo}/actions/runs/{int(run_id)}", timeout=timeout).value
    if not isinstance(value, dict) or value.get("id") != run_id or type(value.get("run_attempt")) is not int:
        raise GitHubIncompleteRead("github_run_malformed")
    return value


def attempt_jobs(client, repo, run_id, attempt, *, timeout=30) -> list[dict]:
    """The jobs, with their steps, of one attempt of one workflow run."""
    return counted_collection(client, f"repos/{repo}/actions/runs/{int(run_id)}/attempts/{int(attempt)}/jobs"
                                      "?per_page=100", "jobs", timeout=timeout)


def check_runs_all(client, repo, sha, *, timeout=30) -> list[dict]:
    """Every check run on a commit, reruns included (``filter=all``)."""
    if not is_commit_id(sha):
        raise ValueError("check runs need a full commit SHA")
    return counted_collection(client, f"repos/{repo}/commits/{sha}/check-runs?filter=all&per_page=100",
                              "check_runs", timeout=timeout)


def check_run_annotations(client, repo, check_run_id, *, timeout=30) -> list[dict]:
    """Every annotation of a check run, proven against the check run's own ``annotations_count``."""
    run = _current(client, f"repos/{repo}/check-runs/{int(check_run_id)}", timeout=timeout).value
    output = run.get("output") if isinstance(run, dict) else None
    expected = output.get("annotations_count") if isinstance(output, dict) else None
    if type(expected) is not int or expected < 0:
        raise GitHubIncompleteRead("github_annotations_uncounted")
    endpoint = f"repos/{repo}/check-runs/{int(check_run_id)}/annotations?per_page=100"
    rows: list = []
    for _ in range(100):
        result = _current(client, endpoint, timeout=timeout)
        if not isinstance(result.value, list) or not all(isinstance(row, dict) for row in result.value):
            raise GitHubIncompleteRead("github_annotations_malformed")
        rows.extend(result.value)
        following = next_link(result.headers)
        if not following:
            break
        endpoint = following
    else:
        raise GitHubIncompleteRead("github_pagination_limit")
    if len(rows) != expected:
        raise GitHubIncompleteRead("github_annotations_incomplete")
    return rows


def compare_commits(client, repo, base, head, *, timeout=30) -> dict:
    """``base...head``: its commits (complete only when GitHub returned ``total_commits`` of them) and files."""
    for sha in (base, head):
        if not is_commit_id(sha):
            raise ValueError("a comparison needs full commit SHAs")
    value = _current(client, f"repos/{repo}/compare/{base}...{head}", timeout=timeout).value
    if (not isinstance(value, dict) or not isinstance(value.get("commits"), list)
            or not isinstance(value.get("files"), list) or type(value.get("total_commits")) is not int):
        raise GitHubIncompleteRead("github_compare_malformed")
    return value


def _project(row, kind):
    value = dict(row)
    for old, new in {
        "html_url": "url",
        "node_id": "id",
        "created_at": "createdAt",
        "updated_at": "updatedAt",
        "closed_at": "closedAt",
        "merged_at": "mergedAt",
        "head_sha": "headSha",
        "head_branch": "headBranch",
        "display_title": "displayTitle",
        "run_number": "number",
        "database_id": "databaseId",
        "tag_name": "tagName",
        "target_commitish": "targetCommitish",
    }.items():
        if old in row:
            value[new] = row[old]
    value["databaseId"] = row.get("id")
    if "changed_files" in row:
        value["changedFiles"] = row["changed_files"]
    if kind == "comment":
        value.update(author=row.get("user"), authorAssociation=row.get("author_association"))
    if kind in {"pr", "issue"}:
        value["state"] = "MERGED" if row.get("merged_at") else str(row.get("state", "")).upper()
        value["author"] = row.get("user")
        value["labels"] = [
            {
                "id": label.get("node_id", ""),
                "name": label.get("name", ""),
                "description": label.get("description") or "",
                "color": label.get("color", ""),
            }
            for label in row.get("labels", [])
        ]
    if kind == "pr":
        head, base = row.get("head") or {}, row.get("base") or {}
        head_repo = (head.get("repo") or {}).get("full_name")
        base_repo = (base.get("repo") or {}).get("full_name")
        value.update(
            isDraft=row.get("draft"),
            headRefOid=head.get("sha"),
            headRefName=head.get("ref"),
            baseRefOid=base.get("sha"),
            baseRefName=base.get("ref"),
            merged=bool(row.get("merged_at")),
            isCrossRepository=not (isinstance(head_repo, str) and head_repo and head_repo == base_repo),
            autoMergeRequest=row.get("auto_merge"),
            mergeable="MERGEABLE"
            if row.get("mergeable") is True
            else "CONFLICTING"
            if row.get("mergeable") is False
            else "UNKNOWN",
        )
        value["mergeCommit"] = (
            {"oid": row["merge_commit_sha"]} if row.get("merged_at") and row.get("merge_commit_sha") else None
        )
        value["mergeStateStatus"] = {
            "clean": "CLEAN",
            "blocked": "BLOCKED",
            "behind": "BEHIND",
            "dirty": "DIRTY",
            "unstable": "UNSTABLE",
            "draft": "DRAFT",
        }.get(row.get("mergeable_state"), "UNKNOWN")
    if kind == "run":
        value["workflowName"] = row.get("name")
        value["workflowDatabaseId"] = row.get("workflow_id")
        value["startedAt"] = row.get("run_started_at")
        value["attempt"] = row.get("run_attempt")
    if kind == "release":
        value["assets"] = [
            {**asset, "url": asset.get("browser_download_url"), "size": asset.get("size")}
            for asset in row.get("assets", [])
        ]
    return value


def _read_command(client, kind, action, options, positional, *, timeout, fresh):
    repo = (
        positional[0].removeprefix("https://github.com/").removeprefix("github.com/").rstrip("/")
        if kind == "repo" and positional
        else _repo(options, client)
    )
    root = f"repos/{repo}"
    fields = str(_opt(options, "--json", default="")).split(",")
    number = positional[0] if positional else None
    if number is not None and kind in {"pr", "issue"} and action in {"view", "checks", "diff"}:
        if not isinstance(number, str):
            return Result(status=400, error="github_invalid_command", reason="invalid_github_reference")
        expected_seg = "pull" if kind == "pr" else "issues"
        is_url_like = (
            "://" in number
            or "/pull/" in number
            or "/issues/" in number
            or number.startswith("/")
        )
        if is_url_like:
            url_match = (
                re.fullmatch(
                    rf"(?ai:https://github\.com)/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/{expected_seg}/([1-9][0-9]*)/?",
                    number,
                )
                if number.isascii()
                else None
            )
            if url_match is None:
                return Result(status=400, error="github_invalid_command", reason="invalid_github_reference")
            url_slug = url_match.group(1)
            owner, _, name = url_slug.partition("/")
            if url_slug.endswith(".git") or owner in {".", ".."} or name in {".", ".."}:
                return Result(status=400, error="github_invalid_command", reason="invalid_github_reference")
            if not isinstance(repo, str) or not repo.isascii() or url_slug.casefold() != repo.casefold():
                return Result(status=400, error="github_invalid_command", reason="repository_mismatch")
            number = url_match.group(2)
        elif (kind == "issue" and action == "view") or number.startswith("#") or number.isdigit():
            candidate = number.removeprefix("#")
            if not number.isascii() or not re.fullmatch(r"[1-9][0-9]*", candidate):
                return Result(status=400, error="github_invalid_command", reason="invalid_github_reference")
            number = candidate
    query = {"per_page": 100}
    for flag, parameter in {
        "--state": "state",
        "--base": "base",
        "--event": "event",
        "--branch": "branch",
        "--commit": "head_sha",
        "--status": "status",
        "--created": "created",
    }.items():
        if flag in options:
            query[parameter] = _opt(options, flag)
    if query.get("state") == "merged":
        query["state"] = "closed"
    if "--head" in options:
        head = _opt(options, "--head")
        query["head"] = head if ":" in head else repo.split("/")[0] + ":" + head
    limit = int(_opt(options, "--limit", "-L", default=30))
    if limit <= 0:
        raise ValueError("invalid GitHub list limit")
    if action == "list":
        query["per_page"] = min(limit, 100)
    if kind == "pr" and action in {"view", "checks", "diff"}:
        if not number or not (isinstance(number, str) and number.isascii() and re.fullmatch(r"[1-9][0-9]*", number)):
            head = (
                number
                or subprocess.run(
                    ["git", "branch", "--show-current"],
                    env=_without_tokens(os.environ),
                    cwd=_cwd(client),
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=True,
                ).stdout.strip()
            )
            found = client.request(
                "GET",
                root + "/pulls?" + urlencode({"state": "all", "head": repo.split("/")[0] + ":" + head}),
                timeout=timeout,
                fresh=fresh,
            )
            if found.error or not found.value:
                return found if found.error else Result(status=404, error="github_pr_not_found")
            number = str(found.value[0]["number"])
        result = client.request("GET", f"{root}/pulls/{number}", timeout=timeout, fresh=fresh)
        if result.error:
            return result
        value = _project(result.value, "pr")
        if action == "diff":
            pages = _pages(
                client, f"{root}/pulls/{number}/files?per_page=100", timeout=timeout, fresh=fresh, paginate=True
            )
            if isinstance(pages, Result):
                return pages
            files = [f for page in pages for f in page.value]
            if "--name-only" in options:
                value = "\n".join(f["filename"] for f in files)
            else:
                diff = client.request(
                    "GET",
                    f"{root}/pulls/{number}",
                    headers={"Accept": "application/vnd.github.diff"},
                    timeout=timeout,
                    fresh=fresh,
                )
                if diff.error:
                    return diff
                pages.append(diff)
                value = diff.value
            _merge_observation(result, *pages)
        if action == "checks" or "statusCheckRollup" in fields:
            checks = _counted_pages(
                client,
                f"{root}/commits/{value['headRefOid']}/check-runs?per_page=100",
                "check_runs",
                incomplete="github_checks_incomplete",
                timeout=timeout,
                fresh=fresh,
            )
            if checks.error:
                return checks
            rows = checks.value["check_runs"]
            # REST check runs carry no workflow; gh's rollup does. Bind each
            # Actions row to its exact-head run so two same-name runs of one
            # workflow collapse to the latest. Unproven rows stay partial.
            # Imported here: sparse CI jobs check out this module without it.
            from lu_machinery.github_check_rollup import bind_workflow_runs, project_check_runs

            runs = []

            def get_run(run_id):
                run = client.request("GET", f"{root}/actions/runs/{run_id}", timeout=timeout, fresh=fresh)
                runs.append(run)
                return None if run.error else run.value

            bound = bind_workflow_runs(rows, value["headRefOid"], repo, get_run)
            _merge_observation(checks, *(run for run in runs if not run.error))
            rows = project_check_runs(bound if bound is not None else rows)
            status = _counted_pages(
                client,
                f"{root}/commits/{value['headRefOid']}/status?per_page=100",
                "statuses",
                incomplete="github_statuses_incomplete",
                timeout=timeout,
                fresh=fresh,
            )
            if status.error:
                return status
            rollup = [
                {
                    "__typename": "CheckRun",
                    "name": r.get("name"),
                    "status": str(r.get("status", "")).upper(),
                    "conclusion": str(r.get("conclusion") or "").upper(),
                    "detailsUrl": r.get("html_url"),
                    "startedAt": r.get("started_at"),
                    "completedAt": r.get("completed_at"),
                    **{
                        field: r[field]
                        for field in ("appSlug", "appId", "workflowId", "workflowName")
                        if r.get(field) is not None
                    },
                }
                for r in rows
            ]
            rollup.extend(
                {
                    "__typename": "StatusContext",
                    "context": r.get("context"),
                    "state": str(r.get("state", "")).upper(),
                    "targetUrl": r.get("target_url"),
                }
                for r in status.value.get("statuses", [])
            )
            value["statusCheckRollup"] = rollup
            _merge_observation(result, checks, status)
            if action == "checks":
                value = [
                    {
                        "name": r.get("name") or r.get("context"),
                        "state": r.get("conclusion") or r.get("state") or r.get("status"),
                        "bucket": "pass"
                        if (r.get("conclusion") or r.get("state")) in {"SUCCESS", "NEUTRAL", "SKIPPED"}
                        else "pending"
                        if (r.get("status") != "COMPLETED" and r.get("state") in {None, "PENDING"})
                        else "fail",
                    }
                    for r in rollup
                ]
    elif kind in {"pr", "issue"} and action in {"view", "list"}:
        endpoint = root + ("/pulls" if kind == "pr" else "/issues")
        endpoint += "/" + str(number) if action == "view" else "?" + urlencode(query)
        searching = action == "list" and "--search" in options
        if searching:
            terms = [f"repo:{repo}", "is:pr" if kind == "pr" else "is:issue", _opt(options, "--search")]
            state = _opt(options, "--state", default="open")
            if state != "all":
                terms.append("is:merged" if state == "merged" else f"state:{state}")
            terms.extend("label:" + json.dumps(label) for label in options.get("--label", []))
            endpoint = "search/issues?" + urlencode({"q": " ".join(terms), "per_page": 100})

        def matching(value):
            rows = value["items"] if searching else value
            if kind == "issue":
                rows = [r for r in rows if "pull_request" not in r]
            if _opt(options, "--state") == "merged" and not searching:
                rows = [r for r in rows if r.get("merged_at")]
            return rows

        pages = _pages(
            client,
            endpoint,
            timeout=timeout,
            fresh=fresh,
            paginate=action == "list",
            limit=limit if action == "list" else None,
            items=matching,
        )
        if isinstance(pages, Result):
            return pages
        result = pages[0]
        if action == "list":
            if searching:
                if any(p.value.get("incomplete_results") for p in pages):
                    return Result(error="github_search_incomplete")
                rows = [r for page in pages for r in page.value["items"]][:limit]
                if kind == "pr":
                    details = []
                    for row in rows:
                        detail = client.request("GET", f"{root}/pulls/{row['number']}", timeout=timeout, fresh=fresh)
                        if detail.error:
                            return detail
                        pages.append(detail)
                        details.append(detail.value)
                    rows = details
            else:
                rows = [r for p in pages for r in p.value if kind == "pr" or "pull_request" not in r]
            if _opt(options, "--state") == "merged":
                rows = [r for r in rows if r.get("merged_at")]
            _merge_observation(result, *pages)
            if "--label" in options:
                wanted = set(options["--label"])
                rows = [r for r in rows if wanted <= {x["name"] for x in r.get("labels", [])}]
            value = [_project(r, kind) for r in rows[:limit]]
            if kind == "pr" and set(fields) & {
                "mergeable",
                "mergeStateStatus",
                "statusCheckRollup",
                "reviewDecision",
                "files",
                "reviews",
                "additions",
                "deletions",
                "changedFiles",
                "closingIssuesReferences",
            }:
                enriched = []
                for row in rows[:limit]:
                    detail = _read_command(
                        client, "pr", "view", options, [str(row["number"])], timeout=timeout, fresh=fresh
                    )
                    if detail.error:
                        return detail
                    _merge_observation(result, detail)
                    enriched.append(detail.value)
                value = enriched
        else:
            value = _project(result.value, kind)
    elif kind == "repo" and action == "view":
        result = client.request("GET", root, timeout=timeout, fresh=fresh)
        if result.error:
            return result
        value = _project(result.value, "repo")
        permissions = value.get("permissions") or {}
        value.update(
            nameWithOwner=value.get("full_name"),
            isPrivate=value.get("private"),
            visibility=str(value.get("visibility") or ("private" if value.get("private") else "public")).upper(),
            viewerPermission=next(
                (
                    name
                    for flag, name in (
                        ("admin", "ADMIN"),
                        ("maintain", "MAINTAIN"),
                        ("push", "WRITE"),
                        ("triage", "TRIAGE"),
                        ("pull", "READ"),
                    )
                    if permissions.get(flag)
                ),
                None,
            ),
            defaultBranchRef={"name": value.get("default_branch")},
        )
    elif kind == "run" and action in {"list", "view"}:
        if "--job" in options:
            endpoint = f"{root}/actions/jobs/{_opt(options, '--job')}" + ("/logs" if "--log" in options else "")
        else:
            runs_root = (
                f"{root}/actions/workflows/{quote(_opt(options, '--workflow'), safe='')}/runs"
                if "--workflow" in options
                else f"{root}/actions/runs"
            )
            endpoint = runs_root + ("/" + str(number) if action == "view" else "?" + urlencode(query))
        if action == "list":
            pages = _pages(
                client,
                endpoint,
                timeout=timeout,
                fresh=fresh,
                paginate=True,
                limit=limit,
                items=lambda value: value["workflow_runs"],
            )
            if isinstance(pages, Result):
                return pages
            result = pages[0]
            rows = [r for page in pages for r in page.value["workflow_runs"]]
            _merge_observation(result, *pages)
        else:
            result = client.request("GET", endpoint, timeout=timeout, fresh=fresh)
            if result.error:
                return result
        value = (
            [_project(r, "run") for r in rows[:limit]]
            if action == "list"
            else _project(result.value, "run")
            if isinstance(result.value, dict)
            else result.value
        )
        if action == "view" and "jobs" in fields and "--job" not in options:
            jobs = _pages(
                client, f"{root}/actions/runs/{number}/jobs?per_page=100", timeout=timeout, fresh=fresh, paginate=True
            )
            if isinstance(jobs, Result):
                return jobs
            value["jobs"] = [
                {
                    **r,
                    "databaseId": r.get("id"),
                    "startedAt": r.get("started_at"),
                    "completedAt": r.get("completed_at"),
                    "status": r.get("status"),
                    "conclusion": r.get("conclusion"),
                }
                for p in jobs
                for r in p.value["jobs"]
            ]
            _merge_observation(result, *jobs)
    elif kind == "release" and action == "view":
        result = client.request(
            "GET",
            root + "/releases/" + ("tags/" + quote(number, safe="") if number else "latest"),
            timeout=timeout,
            fresh=fresh,
        )
        if result.error:
            return result
        value = _project(result.value, "release")
    else:
        return Result(error="github_unsupported_command")
    if kind in {"pr", "issue"} and action == "view" and isinstance(value, dict) and "comments" in fields:
        pages = _pages(
            client, f"{root}/issues/{number}/comments?per_page=100", timeout=timeout, fresh=fresh, paginate=True
        )
        if isinstance(pages, Result):
            return pages
        value["comments"] = [_project(r, "comment") for p in pages for r in p.value]
        _merge_observation(result, *pages)
    if kind == "pr" and action == "view" and isinstance(value, dict):
        for field_name, path in (("files", "files"), ("reviews", "reviews")):
            if field_name in fields:
                pages = _pages(
                    client, f"{root}/pulls/{number}/{path}?per_page=100", timeout=timeout, fresh=fresh, paginate=True
                )
                if isinstance(pages, Result):
                    return pages
                rows = [r for page in pages for r in page.value]
                value[field_name] = (
                    [
                        {
                            "path": r.get("filename"),
                            "additions": r.get("additions"),
                            "deletions": r.get("deletions"),
                            "changeType": {
                                "added": "ADDED",
                                "removed": "DELETED",
                                "modified": "MODIFIED",
                                "renamed": "RENAMED",
                                "copied": "COPIED",
                                "changed": "CHANGED",
                                "unchanged": "UNCHANGED",
                            }.get(r.get("status"), "UNKNOWN"),
                        }
                        for r in rows
                    ]
                    if path == "files"
                    else [_project(r, "comment") for r in rows]
                )
                _merge_observation(result, *pages)
    if (
        kind == "pr"
        and action == "view"
        and isinstance(value, dict)
        and set(fields) & {"reviewDecision", "closingIssuesReferences", "autoMergeRequest"}
    ):
        selections = []
        if "reviewDecision" in fields:
            selections.append("reviewDecision")
        # REST auto_merge has no enabledAt timestamp used by closeout readers.
        if "autoMergeRequest" in fields:
            selections.append("autoMergeRequest{enabledAt}")
        if "closingIssuesReferences" in fields:
            selections.append("closingIssuesReferences(first:100){totalCount pageInfo{hasNextPage} nodes{number url}}")
        owner, name = repo.split("/", 1)
        query = (
            "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){pullRequest(number:$number){"
            + " ".join(selections)
            + "}}}"
        )
        aggregate = client.request(
            "POST",
            "graphql",
            payload={"query": query, "variables": {"owner": owner, "name": name, "number": int(number)}},
            timeout=timeout,
            fresh=fresh,
        )
        if aggregate.error:
            return aggregate
        pull = (aggregate.value.get("data") or {}).get("repository", {}).get("pullRequest")
        if not isinstance(pull, dict):
            return Result(error="github_pr_aggregate_unknown")
        if "closingIssuesReferences" in fields:
            references = pull.get("closingIssuesReferences")
            if (
                not isinstance(references, dict)
                or references.get("pageInfo", {}).get("hasNextPage")
                or references.get("totalCount") != len(references.get("nodes", []))
            ):
                return Result(error="github_closing_references_incomplete")
            pull["closingIssuesReferences"] = references["nodes"]
        value.update(pull)
        _merge_observation(result, aggregate)
    if fields != [""]:
        if isinstance(value, list):
            value = [{f: row.get(f) for f in fields} for row in value]
        elif isinstance(value, dict):
            value = {f: value.get(f) for f in fields}
    result.value = value
    return result


MILESTONE_ERROR_REASONS = frozenset(
    {
        "invalid_milestone",
        "malformed_milestones",
        "milestone_not_found",
        "milestone_ambiguous",
        "milestone_closed",
        "pr_number_missing",
        "milestone_patch_failed",
        "milestone_unconfirmed",
    }
)
"""The closed set of typed reasons a PR/issue milestone operation is refused or fails."""

_MILESTONE_RESULT_MAP: dict[str, tuple[int, str]] = {
    "invalid_milestone": (400, "github_milestone_error"),
    "malformed_milestones": (502, "github_milestone_error"),
    "milestone_not_found": (404, "github_milestone_not_found"),
    "milestone_ambiguous": (409, "github_milestone_ambiguous"),
    "milestone_closed": (422, "github_milestone_closed"),
    "pr_number_missing": (502, "github_milestone_failed"),
    "milestone_patch_failed": (502, "github_milestone_failed"),
    "milestone_unconfirmed": (502, "github_milestone_failed"),
}
_MILESTONE_RESULT_ERRORS = frozenset(error for _, error in _MILESTONE_RESULT_MAP.values())


class GitHubMilestoneError(ValueError):
    """A GitHub milestone could not be validated, matched, or confirmed."""

    code = "github_milestone_error"

    def __init__(self, reason: str, message: str = "") -> None:
        if reason not in MILESTONE_ERROR_REASONS:
            raise AssertionError(f"untyped GitHub milestone error: {reason!r}")
        self.reason = reason
        super().__init__(message or f"{self.code} reason={reason}")


def _valid_pr_url(value: object) -> str | None:
    """Return *value* if it is a clean single-line HTTP(S) URL with a valid host and no control/format/whitespace characters."""
    if (
        not isinstance(value, str)
        or not value.startswith(("https://", "http://"))
        or any(
            char.isspace() or ord(char) < 32 or ord(char) == 127 or unicodedata.category(char).startswith("C")
            for char in value
        )
    ):
        return None
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        _ = parsed.port
    except ValueError:
        return None
    return value if host else None


def created_pr_detail(value: object) -> dict[str, Any]:
    """Extract validated created-PR identity (``pr_number``, ``pr_url``) from a PR response mapping."""
    if not isinstance(value, dict):
        return {}
    info: dict[str, Any] = {}
    number = value.get("number")
    if type(number) is int and number > 0:
        info["pr_number"] = number
    url = _valid_pr_url(value.get("html_url"))
    if url is not None:
        info["pr_url"] = url
    return info


def valid_milestone_text(value: object) -> bool:
    """True for a non-blank, single-line milestone title or number without control/format characters."""
    return (
        isinstance(value, str)
        and bool(value.strip())
        and not any(unicodedata.category(char).startswith("C") or char in "\u2028\u2029" for char in value)
    )


def match_milestone_pages(pages: object, raw_milestone: object, *, require_open: bool = True) -> tuple[int, str]:
    """Match *raw_milestone* (title or positive integer) to one milestone in paginated *pages*.

    Only the selector and rows matching it (plus pagination consistency for any matched milestone
    number) are validated; unrelated rows with odd titles or fields are ignored.
    """
    if not isinstance(raw_milestone, str) or not valid_milestone_text(raw_milestone):
        raise GitHubMilestoneError("invalid_milestone", "milestone must be a non-blank single-line value")
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        raise GitHubMilestoneError("malformed_milestones", "repository milestones payload is malformed")
    target_num = (
        int(raw_milestone)
        if re.fullmatch(r"[1-9][0-9]*", raw_milestone) is not None and len(raw_milestone) <= 4300
        else None
    )
    all_rows: list[dict[str, Any]] = []
    matched_rows: list[dict[str, Any]] = []
    for page in pages:
        for row in page:
            if not isinstance(row, dict):
                raise GitHubMilestoneError("malformed_milestones", "repository milestones payload is malformed")
            all_rows.append(row)
            num = row.get("number")
            title = row.get("title")
            title_match = isinstance(title, str) and title == raw_milestone
            number_match = target_num is not None and type(num) is int and num == target_num
            if title_match or number_match:
                matched_rows.append(row)
    if not matched_rows:
        raise GitHubMilestoneError("milestone_not_found", f"milestone {raw_milestone!r} does not exist")
    matched: dict[int, tuple[int, str, str]] = {}
    for row in matched_rows:
        num = row.get("number")
        title = row.get("title")
        state = row.get("state")
        if (
            type(num) is not int
            or num <= 0
            or not isinstance(title, str)
            or not valid_milestone_text(title)
            or not isinstance(state, str)
            or state not in {"open", "closed"}
        ):
            raise GitHubMilestoneError("malformed_milestones", "repository milestones payload is malformed")
        entry = (num, title, state)
        existing = matched.get(num)
        if existing is not None and existing != entry:
            raise GitHubMilestoneError("malformed_milestones", "repository milestones payload is inconsistent")
        matched[num] = entry
    for row in all_rows:
        num = row.get("number")
        if type(num) is int and num in matched and (num, row.get("title"), row.get("state")) != matched[num]:
            raise GitHubMilestoneError("malformed_milestones", "repository milestones payload is inconsistent")
    if len(matched) > 1:
        raise GitHubMilestoneError("milestone_ambiguous", f"milestone {raw_milestone!r} matches multiple milestones")
    ((chosen_num, chosen_title, chosen_state),) = matched.values()
    if require_open and chosen_state != "open":
        raise GitHubMilestoneError(
            "milestone_closed",
            f"milestone {chosen_title!r} (#{chosen_num}) is {chosen_state}, not open",
        )
    return chosen_num, chosen_title


def confirm_pr_milestone(document: object, milestone_number: int, *, pr_number: int | None = None) -> bool:
    """True when a GitHub issue/PR response confirms ``milestone.number == milestone_number``."""
    if type(milestone_number) is not int or milestone_number <= 0:
        return False
    if not isinstance(document, dict):
        return False
    if pr_number is not None and "number" in document and (
        type(document["number"]) is not int or document["number"] != pr_number
    ):
        return False
    applied = document.get("milestone")
    return (
        isinstance(applied, dict)
        and type(applied.get("number")) is int
        and applied["number"] == milestone_number
    )


def _milestone_error_result(
    reason: str,
    *,
    value: Any = None,
    status: int | None = None,
    reset_at: int | None = None,
    headers: dict[str, str] | None = None,
    created_pr: dict[str, Any] | None = None,
) -> Result:
    default_status, error = _MILESTONE_RESULT_MAP[reason]
    return Result(
        value=value,
        status=default_status if status is None else status,
        error=error,
        reset_at=reset_at,
        headers=dict(headers) if headers else {},
        reason=reason,
        created_pr=dict(created_pr) if created_pr else None,
    )


def _resolve_milestone_option(client, root, target, *, timeout, require_open: bool):
    """Validate and resolve a ``--milestone`` option against live repository milestones."""
    if not isinstance(target, str) or not valid_milestone_text(target):
        return _milestone_error_result("invalid_milestone")
    milestones = _pages(
        client, f"{root}/milestones?state=all&per_page=100", timeout=timeout, fresh=True, paginate=True
    )
    if isinstance(milestones, Result):
        return milestones
    try:
        number, title = match_milestone_pages([page.value for page in milestones], target, require_open=require_open)
    except GitHubMilestoneError as exc:
        return _milestone_error_result(exc.reason)
    return number, title, milestones


def _apply_pr_milestone(client, root, created, milestone_number, *, timeout, observations=()):
    """Apply a pre-validated milestone to a newly created PR via Issues PATCH and confirm it."""
    created_pr = created_pr_detail(created.value) or None
    pr_number = created_pr.get("pr_number") if created_pr else None
    if type(pr_number) is not int or pr_number <= 0:
        return _milestone_error_result(
            "pr_number_missing",
            value=created.value,
            headers=created.headers,
            created_pr=created_pr,
        )
    patched = client.request(
        "PATCH",
        f"{root}/issues/{pr_number}",
        payload={"milestone": milestone_number},
        timeout=timeout,
        fresh=True,
    )
    if patched.error:
        if patched.error == "github_rate_limited":
            return Result(
                value=created.value,
                status=patched.status,
                error=patched.error,
                reset_at=patched.reset_at,
                headers=patched.headers,
                reason=patched.reason,
                created_pr=created_pr,
            )
        return _milestone_error_result(
            "milestone_patch_failed",
            value=created.value,
            status=patched.status,
            reset_at=patched.reset_at,
            headers=patched.headers,
            created_pr=created_pr,
        )
    if not confirm_pr_milestone(patched.value, milestone_number, pr_number=pr_number):
        return _milestone_error_result(
            "milestone_unconfirmed",
            value=created.value,
            headers=patched.headers,
            created_pr=created_pr,
        )
    created.value = {**created.value, "milestone": patched.value["milestone"]}
    return _merge_observation(created, *observations, patched)


def _write_command(client, kind, action, options, positional, *, timeout, input=None):
    if (
        client.env.get("AGENT_NO_MERGE") == "1"
        and kind == "pr"
        and (action == "merge" or (action == "review" and "--approve" in options))
    ):
        return Result(error="github_worker_write_forbidden")
    if "--body" in options and "--body-file" in options:
        return Result(error="github_invalid_command")
    if kind == "pr" and action == "create" and "--label" in options:
        return Result(status=400, error="github_unsupported_command", reason="pr_create_label_unsupported")
    repo = _repo(options, client) if kind != "gist" else ""
    root = f"repos/{repo}"
    number = positional[0] if positional else None
    payload = {}
    for key in ("title", "body", "head", "base", "color", "description", "ref", "name"):
        if "--" + key in options:
            payload[key] = _opt(options, "--" + key)
    if "--body-file" in options:
        source = _opt(options, "--body-file")
        try:
            payload["body"] = _source_bytes(source, _Stdin(input), _cwd(client)).decode("utf-8")
        except GitHubUnpreparedRequest as exc:
            return _unprepared(exc.reason)
        except UnicodeDecodeError:
            return _unprepared("body_unreadable")
    pr_milestone = None
    if kind in {"pr", "issue"}:
        endpoint = root + ("/pulls" if kind == "pr" else "/issues")
        if action == "create":
            if kind == "pr":
                payload["draft"] = "--draft" in options
            elif "--label" in options:
                payload["labels"] = options["--label"]
            method = "POST"
        else:
            endpoint += "/" + str(number)
            method = "PATCH"
            if action == "comment":
                endpoint, method = f"{root}/issues/{number}/comments", "POST"
            elif action in {"close", "reopen"}:
                payload["state"] = "closed" if action == "close" else "open"
                if "--reason" in options:
                    payload["state_reason"] = "completed" if _opt(options, "--reason") == "completed" else "not_planned"
            elif action == "review":
                endpoint += "/reviews"
                method = "POST"
                payload["event"] = (
                    "APPROVE"
                    if "--approve" in options
                    else "REQUEST_CHANGES"
                    if "--request-changes" in options
                    else "COMMENT"
                )
            elif action == "update-branch":
                endpoint += "/update-branch"
                method = "PUT"
            elif action in {"ready", "merge"}:
                owner, name = repo.split("/", 1)
                query = "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){pullRequest(number:$number){id isMergeQueueEnabled}}}"
                queue = client.request(
                    "POST",
                    "graphql",
                    payload={"query": query, "variables": {"owner": owner, "name": name, "number": int(number)}},
                    timeout=timeout,
                    fresh=True,
                )
                if queue.error:
                    return queue
                pull = queue.value.get("data", {}).get("repository", {}).get("pullRequest")
                if not isinstance(pull, dict) or not pull.get("id"):
                    return Result(error="github_queue_unknown")
                # Explicit squash text is scanned for a direct merge. A queue ignores
                # it and publishes its own defaults, which this caller did not scan.
                if (
                    action == "merge"
                    and "--disable-auto" not in options
                    and pull.get("isMergeQueueEnabled")
                    and {"--squash", "--subject", "--body", "--body-file"}.intersection(options)
                ):
                    return Result(error="github_queue_changed")
                if action == "ready" or "--disable-auto" in options or pull.get("isMergeQueueEnabled"):
                    mutation = (
                        "markPullRequestReadyForReview"
                        if action == "ready"
                        else "disablePullRequestAutoMerge"
                        if "--disable-auto" in options
                        else "enqueuePullRequest"
                    )
                    input_payload = {"pullRequestId": pull["id"]}
                    if action == "merge" and "--disable-auto" not in options and _opt(options, "--match-head-commit"):
                        input_payload["expectedHeadOid"] = _opt(options, "--match-head-commit")
                    return client.request(
                        "POST",
                        "graphql",
                        payload={
                            "query": f"mutation($input:{mutation[0].upper() + mutation[1:]}Input!){{{mutation}(input:$input){{clientMutationId}}}}",
                            "variables": {"input": input_payload},
                        },
                        timeout=timeout,
                        fresh=True,
                    )
                if pull.get("isMergeQueueEnabled") is not False:
                    return Result(error="github_queue_unknown")
                endpoint += "/merge"
                method = "PUT"
                payload = {
                    "merge_method": "squash",
                    "sha": _opt(options, "--match-head-commit"),
                    "commit_title": _opt(options, "--subject"),
                    "commit_message": payload.get("body"),
                }
                payload = {k: v for k, v in payload.items() if v is not None}
            elif action != "edit":
                return Result(error="github_unsupported_command")
            if action == "close" and "--comment" in options:
                comment = client.request(
                    "POST",
                    f"{root}/issues/{number}/comments",
                    payload={"body": _opt(options, "--comment")},
                    timeout=timeout,
                    fresh=True,
                )
                if comment.error:
                    return comment
        if action in {"create", "edit"} and (
            "--add-label" in options
            or "--remove-label" in options
            or "--label" in options
            or "--milestone" in options
            or "--remove-milestone" in options
        ):
            if kind == "pr" and action == "edit":
                endpoint = f"{root}/issues/{number}"
            if "--add-label" in options or "--remove-label" in options:
                labels = client.request("GET", f"{root}/issues/{number}/labels", timeout=timeout, fresh=True)
                if labels.error:
                    return labels
                payload["labels"] = sorted(
                    ({r["name"] for r in labels.value} | set(options.get("--add-label", [])))
                    - set(options.get("--remove-label", []))
                )
            if "--remove-milestone" in options:
                payload["milestone"] = None
            elif "--milestone" in options:
                resolved = _resolve_milestone_option(
                    client,
                    root,
                    _opt(options, "--milestone"),
                    timeout=timeout,
                    require_open=(kind == "pr" and action == "create"),
                )
                if isinstance(resolved, Result):
                    return resolved
                milestone_number, _, milestone_pages = resolved
                if kind == "pr" and action == "create":
                    pr_milestone = (milestone_number, milestone_pages)
                else:
                    payload["milestone"] = milestone_number
    elif kind == "run" and action == "cancel":
        endpoint, method = f"{root}/actions/runs/{number}/cancel", "POST"
    elif kind == "run" and action == "rerun":
        endpoint, method = (
            f"{root}/actions/runs/{number}/rerun" + ("-failed-jobs" if "--failed" in options else ""),
            "POST",
        )
    else:
        return Result(error="github_unsupported_command")
    result = client.request(method, endpoint, payload=payload, timeout=timeout, fresh=True)
    if result.error or pr_milestone is None:
        return result
    return _apply_pr_milestone(
        client, root, result, pr_milestone[0], timeout=timeout, observations=pr_milestone[1]
    )


def _format_value(value, options, *, api=False):
    expression = _opt(options, "--jq", "-q")
    if expression:
        # jq stays local: gh must not fetch again to format a cached response.
        # A raw body (bytes) is jq's own input, as for gh: an empty body prints nothing.
        source = value if isinstance(value, bytes) else json.dumps(value).encode()
        # A body or program jq rejects, a jq that outlives its timeout or cannot start is a typed refusal through
        # ``run``, never a traceback.
        try:
            done = subprocess.run(["jq", "-r", expression], env=_without_tokens(os.environ), input=source, capture_output=True, check=False, timeout=5)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("jq timed out on the response") from exc
        except OSError as exc:
            raise ValueError("jq could not run") from exc
        if done.returncode:
            raise ValueError(f"jq exited {done.returncode} on the response")
        return done.stdout
    if isinstance(value, bytes):
        return value
    if isinstance(value, str):
        return value.encode()
    if not api and "--json" not in options and isinstance(value, dict) and value.get("html_url"):
        return (value["html_url"] + "\n").encode()
    return json.dumps(value, ensure_ascii=False).encode()


def _translation_options(args):
    """Closed translation shapes; all other argv stays intact for real gh.

    Admission is separate. In particular -H means head in pr list, while
    -s means status in run list. Never guess at flags or requested fields.
    """
    repo = {"--repo", "-R"}
    formatting = {"--json", "--jq", "-q"}
    listing = formatting | repo | {"--limit", "-L"}
    basic = {"id", "number", "title", "body", "url", "state", "createdAt", "updatedAt", "closedAt", "labels"}
    pr = basic | {
        "headRefOid",
        "headRefName",
        "baseRefOid",
        "baseRefName",
        "isDraft",
        "mergedAt",
        "mergeCommit",
        "mergeable",
        "mergeStateStatus",
        "isCrossRepository",
        "additions",
        "deletions",
        "changedFiles",
        "files",
        "autoMergeRequest",
        "reviewDecision",
        "closingIssuesReferences",
        "statusCheckRollup",
        "reviews",
    }
    run = {
        "databaseId",
        "number",
        "displayTitle",
        "headSha",
        "headBranch",
        "status",
        "conclusion",
        "event",
        "url",
        "createdAt",
        "updatedAt",
        "workflowName",
        "workflowDatabaseId",
        "startedAt",
        "attempt",
    }
    shapes = {
        ("pr", "list"): (
            listing | {"--state", "-s"},
            pr - {"autoMergeRequest", "reviewDecision", "closingIssuesReferences"},
            0,
            0,
        ),
        ("pr", "view"): (formatting | repo, pr, 0, 1),
        ("issue", "list"): (listing | {"--state", "-s"}, basic, 0, 0),
        ("issue", "view"): (formatting | repo, basic, 1, 1),
        ("repo", "view"): (
            formatting,
            {"nameWithOwner", "isPrivate", "viewerPermission", "visibility", "defaultBranchRef"},
            0,
            1,
        ),
        ("run", "list"): (
            listing
            | {"--workflow", "-w", "--branch", "-b", "--event", "-e", "--status", "-s", "--commit", "-c", "--created"},
            run,
            0,
            0,
        ),
        ("run", "view"): (formatting | repo, run | {"jobs"}, 1, 1),
    }
    # Only these publishing flags have exact implementations. Unknown write
    # shapes also use the admitted native transport, without granting admission.
    text = {"--title", "--body", "--body-file"}
    for kind in ("pr", "issue"):
        shapes[(kind, "comment")] = (repo | {"--body", "--body-file"}, None, 1, 1)
        shapes[(kind, "create")] = (
            repo | text | {"--label", "--milestone"} | ({"--head", "--base", "--draft"} if kind == "pr" else set()),
            None,
            0,
            0,
        )
        shapes[(kind, "edit")] = (
            repo
            | text
            | {"--add-label", "--remove-label", "--milestone", "--remove-milestone"}
            | ({"--base"} if kind == "pr" else set()),
            None,
            1,
            1,
        )
        shapes[(kind, "close")] = (repo | {"--comment"} | ({"--reason"} if kind == "issue" else set()), None, 1, 1)
        shapes[(kind, "reopen")] = (repo, None, 1, 1)
    shapes[("pr", "merge")] = (
        repo | {"--squash", "--match-head-commit", "--subject", "--body", "--body-file", "--disable-auto"},
        None,
        1,
        1,
    )
    shapes[("pr", "ready")] = (repo, None, 1, 1)
    shapes[("pr", "update-branch")] = (repo, None, 1, 1)
    shapes[("run", "rerun")] = (repo | {"--failed"}, None, 1, 1)
    shapes[("run", "cancel")] = (repo, None, 1, 1)
    if len(args) < 3:
        return None
    api = args[1] == "api"
    tokens = args[2:] if api else args[3:]
    shape = (
        (
            {
                "--method",
                "-X",
                "--input",
                "--header",
                "-H",
                "--field",
                "-F",
                "--raw-field",
                "-f",
                "--paginate",
                "--slurp",
                "--jq",
                "-q",
            },
            None,
            1,
            1,
        )
        if api
        else shapes.get(tuple(args[1:3]))
    )
    if shape is None:
        return None
    allowed, fields, minimum, maximum = shape
    # Preflight before parsing: an unknown valued flag must not steal a
    # positional argument or be silently treated as a boolean.
    iterator = iter(tokens)
    for token in iterator:
        if token == "--":
            break
        if token.startswith("-"):
            flag, eq, value = token.partition("=")
            if flag not in allowed:
                return None
            boolean = flag in {
                "--draft",
                "--remove-milestone",
                "--squash",
                "--disable-auto",
                "--failed",
                "--paginate",
                "--slurp",
            }
            if boolean and eq:
                return None
            if not eq and not boolean and next(iterator, None) is None:
                return None
    options, positional = _options(tokens)
    if any(
        short in options and long in options
        for short, long in {
            "-R": "--repo",
            "-L": "--limit",
            "-q": "--jq",
            "-X": "--method",
            "-s": "--status" if args[1] == "run" else "--state",
            "-w": "--workflow",
            "-b": "--branch",
            "-e": "--event",
            "-c": "--commit",
            "-f": "--raw-field",
            "-F": "--field",
            "-H": "--header",
        }.items()
    ):
        return None
    if not minimum <= len(positional) <= maximum:
        return None
    if args[1:3] == ["pr", "merge"] and re.fullmatch(r"[0-9]+", positional[0]) is None:
        return None
    if any(
        len(values) > 1
        for flag, values in options.items()
        if flag
        not in {"--label", "--add-label", "--remove-label", "-H", "--header", "-f", "--raw-field", "-F", "--field"}
    ):
        return None
    if fields is not None:
        requested = set(str(_opt(options, "--json", default="")).split(","))
        if "--json" not in options or not requested <= fields:
            return None
    if api:
        if set(options) & {"--field", "-F"} and set(options) & {"--raw-field", "-f"}:
            return None
        if "--input" in options and set(options) & {"--field", "-F", "--raw-field", "-f"}:
            return None
        if "{" in positional[0] or "}" in positional[0]:
            return None
        if "--slurp" in options and "--paginate" not in options:
            return None
        if "--paginate" in options and _opt(options, "--method", "-X", default="GET").upper() != "GET":
            return None
        if "--paginate" in options and (
            set(options) & {"--header", "-H", "--input", "--field", "-F", "--raw-field", "-f"}
        ):
            return None
        for flag in ("--field", "-F", "--raw-field", "-f"):
            for entry in options.get(flag, []):
                key, eq, value = entry.partition("=")
                if not eq or "[" in key or (flag in {"--field", "-F"} and value.startswith("@")):
                    return None
                if flag in {"--field", "-F"} and (re.fullmatch(r"[+-]\d+|0\d+", value) or "{" in value or "}" in value):
                    return None
    return options, positional


def _native_buckets(args, host="github.com"):
    """Rate-limit buckets a native ``gh`` argv can spend, ``secondary`` always included.

    ``gh api`` is classified from its one positional endpoint, normalised as
    ``GitHubClient.request`` does; ``gh search`` from its subcommand. Every
    other command, and a ``gh api`` whose endpoint cannot be determined, may
    spend ``core`` or ``graphql``. An unrelated exhausted bucket must not block
    the command.
    """
    buckets = {"secondary"}
    command = args[1] if len(args) > 1 else ""
    if command == "search":
        # Search's valued flags include child-specific filters accepted before
        # the subcommand. Its -w is boolean, unlike workflow commands' -w.
        _, positional = _options(
            args[2:],
            valued_flags={
                "--app",
                "--assignee",
                "--author",
                "--author-date",
                "--author-email",
                "--author-name",
                "--base",
                "--checks",
                "--closed",
                "--commenter",
                "--comments",
                "--committer",
                "--committer-date",
                "--committer-email",
                "--committer-name",
                "--created",
                "--extension",
                "--filename",
                "--followers",
                "--forks",
                "--good-first-issues",
                "--hash",
                "--head",
                "--help-wanted-issues",
                "--include-forks",
                "--interactions",
                "--involves",
                "--jq",
                "--json",
                "--label",
                "--language",
                "--license",
                "--limit",
                "--match",
                "--mentions",
                "--merged-at",
                "--milestone",
                "--number-topics",
                "--order",
                "--owner",
                "--parent",
                "--project",
                "--reactions",
                "--repo",
                "--review",
                "--review-requested",
                "--reviewed-by",
                "--search-type",
                "--size",
                "--sort",
                "--stars",
                "--state",
                "--team-mentions",
                "--template",
                "--topic",
                "--tree",
                "--updated",
                "--visibility",
                "-L",
                "-R",
                "-q",
                "-t",
            },
        )
        buckets.update(
            {"code_search" if positional[0] == "code" else "search"} if positional else {"search", "code_search"}
        )
    elif command == "api":
        options, positional = _options(args[2:])
        # Exactly one positional is the endpoint. Zero, or a second one (a
        # flag this parser does not model took a value), is undeterminable.
        hostname = _opt(options, "--hostname")
        host_class, path = _canonical_endpoint(
            positional[0] if len(positional) == 1 else None,
            hostname if isinstance(hostname, str) else host,
        )
        if host_class == "rejected":
            raise ValueError("GitHub endpoint host mismatch")
        buckets.update({_endpoint_bucket(path)} if path is not None else {"core", "graphql"})
    else:
        buckets.update({"core", "graphql"})
    return frozenset(buckets)


# --- gh api: the request a native command line makes, as gh 2.98.0 builds it -----------------
#
# ``-F`` has one meaning per gh 2.98.0 command family (``gh <family> <command> --help``): a typed
# ``gh api`` field, the release notes file of ``gh release create|edit``, the body file of
# ``gh issue|pr comment|create|edit`` and ``gh pr review|merge``. Only ``gh api`` fields shape a
# request this client classifies; a body or notes file is never read for admission.
_DASH_F = {"api": "--field", "release": "--notes-file", "issue": "--body-file", "pr": "--body-file"}
# gh 2.98.0 ``gh api`` flags (pkg/cmd/api/api.go) by pflag spelling: (name, takes a value).
_GH_API_FLAGS = {
    "--hostname": ("hostname", True),
    "--method": ("method", True),
    "-X": ("method", True),
    "--field": ("field", True),
    "-F": ("field", True),
    "--raw-field": ("raw-field", True),
    "-f": ("raw-field", True),
    "--header": ("header", True),
    "-H": ("header", True),
    "--preview": ("preview", True),
    "-p": ("preview", True),
    "--input": ("input", True),
    "--template": ("template", True),
    "-t": ("template", True),
    "--jq": ("jq", True),
    "-q": ("jq", True),
    "--cache": ("cache", True),
    "--include": ("include", False),
    "-i": ("include", False),
    "--slurp": ("slurp", False),
    "--paginate": ("paginate", False),
    "--silent": ("silent", False),
    "--verbose": ("verbose", False),
    "--allow-escape-sequences": ("allow-escape-sequences", False),
}
# gh fills these from the current repository (fillPlaceholders); this client does not.
_GH_PLACEHOLDER = re.compile(r":(?:owner|repo|branch)\b|\{(?:owner|repo|branch)\}", re.ASCII)
_GO_TRUE, _GO_FALSE = {"1", "t", "T", "TRUE", "true", "True"}, {"0", "f", "F", "FALSE", "false", "False"}
_UNRESOLVED = object()


def _gh_api_argv(tokens):
    """``(flags, positional, end)`` of ``gh api`` arguments as gh 2.98.0's pflag parser reads them, else ``None``.

    ``flags`` maps a flag's name to its values in order; ``end`` is the index of the ``--`` that
    ends the flags, else ``len(tokens)``. A long flag takes ``--name=value`` or the next
    argument; shorthands combine (``-iXPOST``), attach (``-Fkey=value``) or take ``-F=value``;
    ``-`` is positional. An unknown flag, a missing value or help is ``None``: gh sends no request.
    """
    flags, positional, queue = {}, [], [str(token) for token in tokens]
    end = len(queue)
    while queue:
        token = queue.pop(0)
        if token == "--":
            end -= len(queue) + 1
            positional.extend(queue)
            break
        if not token.startswith("-") or token == "-":
            positional.append(token)
            continue
        if token.startswith("--"):
            spelling, eq, value = token.partition("=")
            if spelling not in _GH_API_FLAGS:
                return None
            name, valued = _GH_API_FLAGS[spelling]
            if valued and not eq:
                if not queue:
                    return None
                value = queue.pop(0)
            elif not valued:
                value = True if not eq else True if value in _GO_TRUE else False if value in _GO_FALSE else None
                if value is None:
                    return None
            flags.setdefault(name, []).append(value)
            continue
        shorthands = token[1:]
        while shorthands:
            if "-" + shorthands[0] not in _GH_API_FLAGS:
                return None
            name, valued = _GH_API_FLAGS["-" + shorthands[0]]
            if len(shorthands) > 2 and shorthands[1] == "=":
                value, shorthands = shorthands[2:], ""
                if not valued:
                    value = True if value in _GO_TRUE else False if value in _GO_FALSE else None
                    if value is None:
                        return None
            elif not valued:
                value, shorthands = True, shorthands[1:]
            elif len(shorthands) > 1:
                value, shorthands = shorthands[1:], ""
            elif queue:
                value, shorthands = queue.pop(0), ""
            else:
                return None
            flags.setdefault(name, []).append(value)
    return flags, positional, end


def _go_atoi(text):
    """Go's ``strconv.Atoi``: an optionally signed ASCII decimal within int64, else ``None``."""
    match = re.fullmatch(r"([+-]?)0*([0-9]+)", text, re.ASCII)
    if match is None or len(match[2]) > 19:
        return None
    number = int(match[1] + match[2])
    return number if -(2**63) <= number < 2**63 else None


def _gh_typed(text, read):
    """gh 2.98.0 ``magicFieldValue`` of a ``-F`` value (pkg/cmd/api/fields.go).

    ``@path`` and ``@-`` are a file's or standard input's text (``read``); then an int, a
    boolean or null; any other value is the string, unless gh would fill a repository
    placeholder into it.
    """
    if text.startswith("@"):
        return read(text[1:])
    number = _go_atoi(text)
    if number is not None:
        return number
    if text in ("true", "false"):
        return text == "true"
    if text == "null":
        return None
    return _UNRESOLVED if _GH_PLACEHOLDER.search(text) else text


def _gh_fields(raw, typed, value_of):
    """gh 2.98.0 ``parseFields``: raw fields, then typed ones, into nested parameters, else ``None``.

    Bracketed keys nest objects (``a[b]=1``) and append to arrays (``a[]=1``); a key without
    ``=`` is an empty array only when it ends in ``[]``. Overriding a field, or a type
    conflict, is gh's error: no request.
    """
    params = {}
    for entry, magic in [*((entry, False) for entry in raw), *((entry, True) for entry in typed)]:
        value_index, keystack, key_start = 0, [], 0
        for position, char in enumerate(entry):
            if char == "[":
                if key_start == 0:
                    keystack.append(entry[:position])
                key_start = position + 1
            elif char == "]":
                keystack.append(entry[key_start:position])
            elif char == "=":
                if key_start == 0:
                    keystack.append(entry[:position])
                value_index = position + 1
                break
        if not keystack:
            return None
        if value_index == 0:
            if keystack[-1] != "":
                return None
            value = None
        else:
            value = entry[value_index:]
            if magic:
                value = value_of(value)
        target, is_array, subkey = params, False, ""
        for key in keystack:
            if key == "":
                is_array = True
                continue
            if subkey != "":
                target = _gh_slice(target, subkey, key) if is_array else _gh_map(target, subkey)
                is_array = False
                if target is None:
                    return None
            subkey = key
        if is_array:
            if value is None:
                target[subkey] = []
            elif subkey not in target:
                target[subkey] = [value]
            elif isinstance(target[subkey], list):
                target[subkey].append(value)
            else:
                return None
        elif subkey in target:
            return None
        else:
            target[subkey] = value
    return params


def _gh_map(params, key):
    if key not in params:
        params[key] = {}
    return params[key] if isinstance(params[key], dict) else None


def _gh_slice(params, previous, key):
    if previous not in params:
        params[previous] = [{}]
        return params[previous][0]
    existing = params[previous]
    if not isinstance(existing, list):
        return None
    if existing and isinstance(existing[-1], dict):
        if key not in existing[-1]:
            return existing[-1]
        if existing[-1][key] is None:
            return None  # gh's reflect.TypeOf(nil).Kind() panics: no request
        if isinstance(existing[-1][key], list):
            return existing[-1]
    existing.append({})
    return existing[-1]


def _gh_contains_unresolved(value):
    if value is _UNRESOLVED:
        return True
    if isinstance(value, dict):
        return any(_gh_contains_unresolved(item) for item in value.values())
    return isinstance(value, list) and any(_gh_contains_unresolved(item) for item in value)


def _gh_group(params):
    """gh 2.98.0 ``groupGraphQLVariables``: ``query`` and ``operationName`` stay top-level, every other field is a variable."""
    top = {key: value for key, value in params.items() if key in ("query", "operationName")}
    variables = {key: value for key, value in params.items() if key not in top}
    return {**top, "variables": variables} if variables else top


def _go_json(value):
    """The bytes Go's ``encoding/json.Marshal`` writes for gh's parameters: sorted keys, compact, HTML-safe."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    for char, escape in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), (" ", "\\u2028"), (" ", "\\u2029")):
        text = text.replace(char, escape)
    return text.encode()


def _gh_add_query(path, params):
    """gh 2.98.0 ``addQuery`` (pkg/cmd/api/http.go): parameters as ``url.Values``, keys sorted."""
    if not params:
        return path
    pairs = []

    def add(key, value):
        if isinstance(value, str):
            pairs.append((key, value))
        elif value is None:
            pairs.append((key, ""))
        elif isinstance(value, bool):
            pairs.append((key, "true" if value else "false"))
        elif isinstance(value, int):
            pairs.append((key, str(value)))
        elif isinstance(value, dict):
            for subkey, item in value.items():
                add(subkey, item)
        elif isinstance(value, list):
            for item in value:
                add(key + "[]", item)

    add("", params)
    pairs.sort(key=lambda pair: pair[0])
    query = "&".join(quote_plus(key, safe="") + "=" + quote_plus(value, safe="") for key, value in pairs)
    return path + ("&" if "?" in path else "?") + query


class _Stdin:
    """A command's standard input as gh reads it: once, whole (:func:`_gh_api_call` refuses a second reader)."""

    def __init__(self, data):
        self.data = (
            b""
            if data is None
            else data.encode()
            if isinstance(data, str)
            else bytes(data)
            if isinstance(data, (bytes, bytearray, memoryview))
            else None
        )

    def take(self):
        data, self.data = self.data, b""
        if data is None:
            raise GitHubUnpreparedRequest("invalid_body_type")
        return data


def _source_bytes(source, stdin, cwd):
    """The exact bytes gh reads from a ``--input`` or ``@`` source, whatever its size.

    ``-`` is the command's standard input (:class:`_Stdin`), which gh is given unchanged. A
    path, relative to the command's working directory, is opened without blocking and read only
    if it is a regular file, which gh then reads itself. A pipe or device is refused unread: what
    this client read from it could not be what gh reads, and it can neither block nor be consumed.
    """
    if source == "-":
        return stdin.take()
    path = Path(source)
    path = path if path.is_absolute() else Path(cwd or ".") / path
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except (OSError, ValueError):
        raise GitHubUnpreparedRequest("body_unreadable") from None
    with open(descriptor, "rb", closefd=True) as handle:
        mode = os.fstat(descriptor).st_mode
        if not stat.S_ISREG(mode):
            raise GitHubUnpreparedRequest("body_unreadable" if stat.S_ISDIR(mode) else "body_not_replayable")
        try:
            return handle.read()
        except OSError:
            raise GitHubUnpreparedRequest("body_unreadable") from None


@dataclass
class _GhApiCall:
    """The request one ``gh api`` command line makes, as gh 2.98.0 builds it (pkg/cmd/api)."""

    method: str
    endpoint: str
    host: str | None
    flags: dict
    unresolved: bool
    build: Any

    def body(self):
        """The exact body bytes, ``None`` for none, or ``_UNRESOLVED_BODY``; raises when gh's sources cannot be read."""
        return self.build()[1]


def _gh_api_call(tokens, *, stdin, cwd):
    """The request ``gh api <tokens>`` sends, else ``None`` when gh 2.98.0 would send none.

    One reading for admission and translation: pflag argv (:func:`_gh_api_argv`), gh's own
    argument checks, fields (:func:`_gh_fields`, raw before typed) and the method gh defaults
    to (POST once there are fields or ``--input``). ``build()`` reads every source gh reads,
    in gh's order, and returns ``(url, body)``: ``--input`` is the body verbatim and the fields
    become query parameters; otherwise a GET carries the fields as query parameters and any
    other method as gh's JSON (``graphql`` keeps ``query`` and ``operationName`` top-level and
    groups every other field under ``variables``).
    """
    parsed = _gh_api_argv(tokens)
    if parsed is None:
        return None
    flags, positional, _ = parsed

    def last(name, default=None):
        return flags[name][-1] if name in flags else default

    if len(positional) != 1:
        return None
    endpoint, given_method, input_file = positional[0], last("method", "GET"), last("input") or None
    paginate, slurp = last("paginate") is True, last("slurp") is True
    outputs = [last("verbose") is True, last("silent") is True, bool(last("jq")), bool(last("template"))]
    if (
        (paginate and given_method.upper() != "GET" and endpoint != "graphql")
        or (paginate and input_file)
        or (slurp and (last("jq") or last("template") or not paginate))
        or sum(outputs) > 1
    ):
        return None
    raw, typed = flags.get("raw-field", []), flags.get("field", [])
    shape = _gh_fields(raw, typed, lambda text: _gh_typed(text, lambda _source: ""))
    # gh reads standard input once and closes it: a second reader fails before any request.
    stdin_readers = sum(entry.partition("=")[2] == "@-" for entry in typed if "=" in entry) + (input_file == "-")
    if shape is None or stdin_readers > 1:
        return None
    method = given_method if "method" in flags else "POST" if shape or input_file else "GET"
    method = method.upper() or "GET"
    fields_unresolved = _gh_contains_unresolved(shape)

    def build():
        if fields_unresolved and not input_file and method != "GET":
            return endpoint, _UNRESOLVED_BODY
        stream = _Stdin(stdin)

        def text_of(source):
            return _source_bytes(source, stream, cwd).decode(errors="replace")

        # gh reads the fields' sources first (``@-`` takes standard input), then ``--input``.
        params = _gh_fields(raw, typed, lambda text: _gh_typed(text, text_of))
        if input_file:
            return _gh_add_query(endpoint, params), _source_bytes(input_file, stream, cwd)
        if not params:
            return endpoint, None
        if method == "GET":
            return _gh_add_query(endpoint, params), None
        return endpoint, _go_json(_gh_group(params) if endpoint == "graphql" else params)

    unresolved = fields_unresolved or _GH_PLACEHOLDER.search(endpoint) is not None
    return _GhApiCall(method, endpoint, last("hostname"), flags, unresolved, build)


def _normalize_native(args, host, pools, *, stdin=None, cwd=None):
    """:func:`_normalize` of a native ``gh`` command line.

    A ``gh api`` request is what gh builds (:func:`_gh_api_call`); its body is read only if
    admission needs it. Any other command, and argv gh would refuse, is classified by its vetted
    landing flow alone (:data:`_DASH_F`: its ``-F`` names a body or notes file, never a field).
    """
    call = (
        _gh_api_call(args[2:], stdin=stdin, cwd=cwd)
        if len(args) > 2 and _DASH_F.get(str(args[1])) == "--field"
        else None
    )
    if call is not None:
        host_class, path = _canonical_endpoint(call.endpoint, call.host or host)
        if host_class not in {"unknown", "rejected"}:
            return _normalize(call.method, path, pools, call.body)
    flow = "landing" if _landing_flow() else None
    classification = "invalid" if len(args) > 1 and args[1] == "api" else "command"
    return _Request("", None, tuple(pools), flow, provenance=_Provenance(classification))


def _argv_landing_flow(args):
    """The landing flow a ``gh`` command line opens: a landing verb or a CI status read."""
    if len(args) < 3 or Path(str(args[0])).name not in {"gh", "gh.real"}:
        return None
    command = (str(args[1]), str(args[2]))
    if command in {("pr", "merge"), ("pr", "review")}:
        return "landing-verb"
    options, _ = _options([str(arg) for arg in args[3:]])
    if command == ("run", "rerun") and (True in options.get("--failed", []) or {"--job", "-j"} & set(options)):
        return "landing-verb"
    rollup = command == ("pr", "view") and "statusCheckRollup" in str(_opt(options, "--json", default="")).split(",")
    return "ci-status" if command == ("pr", "checks") or rollup else None


@dataclass(frozen=True)
class _Presentation:
    """How a ``gh api`` command line presents GitHub's response, read by :func:`_gh_api_argv`.

    ``end`` is where its flags end among the arguments after ``api``.
    """

    include: bool
    paginate: bool
    verbose: bool
    end: int


def _gh_api_presentation(args):
    """The response-presentation flags of a ``gh api`` command line, else ``None`` (gh sends no request)."""
    if len(args) < 2 or str(args[1]) != "api":
        return None
    parsed = _gh_api_argv(args[2:])
    if parsed is None:
        return None
    flags, _, end = parsed

    def given(name):
        return flags.get(name, [False])[-1] is True

    return _Presentation(given("include"), given("paginate"), given("verbose"), end)


# gh's report of a failing response on standard error (pkg/cmd/api): its message and HTTP status.
_GH_HTTP_ERROR = re.compile(rb"^gh: (?:(.*) \(HTTP ([0-9]{3})\)|HTTP ([0-9]{3}))\r?$", re.MULTILINE)


def _gh_reported(response, report):
    """Whether ``report`` (a :data:`_GH_HTTP_ERROR` match) is gh's report of ``response``.

    gh names the status, after the error body's ``message`` when it has one.
    """
    message, status = report[0], int(report[1] or report[2])
    try:
        body = json_depth.loads(response.body, max_depth=_JSON_MAX_DEPTH)
    except (ValueError, RecursionError):
        body = None
    stated = body.get("message") if isinstance(body, dict) and isinstance(body.get("message"), str) else ""
    return response.status == status and stated.encode() == message


def _native_response(output, error, *, paginate, complete):
    """GitHub's response to a ``gh api --include`` run, from gh's own framing: ``(response, end)``, else ``None``.

    gh writes each response's frame (:func:`_frame`) before its body, on success and on HTTP
    errors alike, so the first frame starts standard output. Without ``--paginate`` it is the
    only response. A paginated run repeats a frame per page, each after a newline, and stops at
    the first page that fails: a first page that failed is the first frame. Otherwise the
    failing page's frame is the last one, followed only by GitHub's own error body, and gh
    reports its status (after that body's message) on standard error; it is read only when that
    report matches it and the output is ``complete`` (not cut short by the response ceiling).
    Frame-like text anywhere else is a body (what ``--jq`` or ``--template`` rendered from
    GitHub's data) and is never read as GitHub's headers.
    """
    first = _frame(output)
    if first is None or not paginate or not 200 <= first[0].status < 300:
        return first
    reports = _GH_HTTP_ERROR.findall(error)
    start = output.rfind(b"\nHTTP/")
    while complete and reports and start > 0:
        framed = _frame(output, start + 1)
        if framed is not None:
            return framed if _gh_reported(framed[0], reports[-1]) else None
        start = output.rfind(b"\nHTTP/", 0, start)
    return None


_GRAPHQL_PRIMARY = re.compile(rb"(GraphQL|gh): API rate limit (?:already )?exceeded for user ID [0-9]+\.")


def _empty_graphql_window(budget, now):
    return budget is not None and budget[0] == 0 and now < budget[1] and not _budget_reset_implausible(budget[1], now)


def _probe_graphql_limit(client, now, runner):
    """Ask the same credential once, through normal admission. Never replay the command."""
    # A healthy response can belong to another window. Keep the short backoff
    # separate from measured windows, and only on GraphQL.
    fallback = ["graphql:unknown"], int(now + SECONDARY_HOLD_SECONDS), "pool_exhausted"
    if runner is not None and client.runner is not runner and client.transport is None:
        from copy import copy

        client = copy(client)
        client.runner = runner
    try:
        result = client.request(
            "POST", "graphql", payload={"query": "{rateLimit{remaining resetAt}}"}, fresh=True
        )
    except (OSError, subprocess.SubprocessError, sqlite3.Error):
        return fallback
    if result.error == "github_rate_limited":
        # request() already persisted any Retry-After or pool observation.
        return [], result.reset_at, result.reason
    budget = _budget_headers(result.headers)
    if not result.error and budget is None:
        data = result.value.get("data")
        rate = data.get("rateLimit") if isinstance(data, dict) else None
        if isinstance(rate, dict) and type(rate.get("remaining")) is int:
            when = _iso_time(rate.get("resetAt"))
            if when is not None:
                budget = rate["remaining"], int(when.timestamp())
    if _empty_graphql_window(budget, now):
        return ["graphql"], budget[1], "pool_exhausted"
    return fallback


def _native_limit(client, request, pools, returncode, response, error, runner):
    """Store native GraphQL observations and return a failed command's refusal, if any.

    GitHub's own status and headers decide as :meth:`GitHubClient.request` does. Without them,
    only gh's explicit GraphQL primary diagnostic identifies a pool. Other rate-limit text stays synthetic.
    """
    budget = _budget_headers(response.headers) if response is not None else None
    graphql = request.path == "graphql"
    if not returncode:
        if graphql and budget is not None:
            with suppress(sqlite3.Error, OSError), client._db() as db:
                _store_budget(db, client.scope, "graphql", *budget, now=client.clock())
        return None
    now = client.clock()
    limit = _limit_hold(response, now, graphql=graphql) if response is not None else None
    if limit is None and (response is None or (graphql and response.status == 200)):
        primary = _GRAPHQL_PRIMARY.fullmatch(ANSI.sub(b"", error).strip())
        if primary and "graphql" in pools and (graphql or primary[1] == b"GraphQL"):
            if _empty_graphql_window(budget, now):
                limit = [], budget[1], "pool_exhausted"
            else:
                limit = _probe_graphql_limit(client, now, runner)
        elif b"rate limit" in error.lower():
            limit = [_SYNTHETIC_HOLD], int(now + SECONDARY_HOLD_SECONDS), "secondary_hold"
    if limit is None:
        return None
    holds, reset, _reason = limit
    # GitHub's pool observation: the resource it names, else the one pool the command spends.
    resource = (
        (response.headers.get("x-ratelimit-resource") or (pools[0] if len(pools) == 1 else None))
        if budget is not None
        else None
    )
    refusal = _limit_refusal(
        limit, {resource: budget} if resource is not None else {}, pools, request.settled_class(), now
    )
    # Read before this call's own writes, which may not get the writer lock: a refusal they cannot
    # store still reports the budgets other callers have committed.
    committed = refusal
    for persist_attempt in range(2):
        try:
            with client._db() as db:
                committed = _stored_refusal(committed, db, client.scope, pools, request.settled_class(), now)
                if resource is not None:
                    _store_budget(db, client.scope, resource, *budget, now=now)
                for hold in holds:
                    _store_budget(db, client.scope, hold, 0, reset, now=now)
                stored = _stored_refusal(refusal, db, client.scope, pools, request.settled_class(), now)
            return stored
        except (sqlite3.OperationalError, sqlite3.DatabaseError, OSError) as failure:
            if _transient_lock(failure):
                if persist_attempt == 0:
                    continue
                break
            if client.cache_dir is not None:
                client.cache_dir = None
                if persist_attempt == 0:
                    continue
            break
    return committed


def _native_command(args, client, runner, kwargs, *, preserve_argv=False):
    """Fall through once using the bounded, colour-safe native transport, inside the same admission.

    A ``gh api`` command line that is neither paginated nor verbose, and does not print
    GitHub's headers itself, runs with ``--include`` after its last flag, so GitHub's status and
    headers (a Retry-After included) come from gh's own framing (:func:`_native_response`).
    That frame is then removed: the caller's output is exactly what gh prints without it.
    """
    pools = sorted(_native_buckets(args, client.host) - {_SYNTHETIC_HOLD})
    request = _normalize_native(args, client.host, pools, stdin=kwargs.get("input"), cwd=_cwd(client))
    now = client.clock()
    budget_policy = client._effective_budget()
    def admit_native(db):
        core_row = None
        if "core" in pools and budget_policy is not None:
            row = db.execute(
                "SELECT remaining,reset FROM budget WHERE scope=? AND resource='core'",
                (client.scope,),
            ).fetchone()
            if row is not None and not _observation_reset_ignored("core", row[1], now):
                core_row = (row[0], row[1])
        return _admit(db, client.scope, request, now, caller_budget=budget_policy), core_row

    try:
        refusal, observed_core = client._read(admit_native)
    except GitHubUnpreparedRequest as refused:
        return _result_process(args, _unprepared(refused.reason), {}, kwargs)
    # The pool a count names: the one this command spends, else ``native`` when it may spend more than one.
    pool = pools[0] if len(pools) == 1 else "native"
    template = (
        github_usage.endpoint_template(request.method, request.path) if request.path else github_usage.command_label(args)
    )
    timeout = kwargs["timeout"] if preserve_argv and "timeout" in kwargs else kwargs.get("timeout") or 30
    slot = None
    if refusal is None:
        try:
            timeout, slot, refusal = client._pace(request, template, pool, timeout)
        except GitHubUnpreparedRequest as refused:
            return _result_process(args, _unprepared(refused.reason), {}, kwargs)
        now = client.clock()
    if refusal is not None:
        if budget_policy is not None and "core" in pools and request.settled_class() is None:
            budget_policy.note_refusal()
        if request.settled_class() != "landing":
            client._count(template, None, pool=pool, outcome="refused", limit=refusal)
        return _result_process(args, _limited(*refusal), {}, kwargs)
    reserved_core_budget = False
    if budget_policy is not None and "core" in pools and request.settled_class() is None:
        admitted, cap_refusal = budget_policy.reserve(now, observed_core=observed_core)
        if not admitted and cap_refusal is not None:
            client._count(template, None, pool=pool, outcome="refused", limit=cap_refusal, slot=slot)
            return _result_process(args, _limited(*cap_refusal), {}, kwargs)
        reserved_core_budget = True
    executable = client.env.get("AGENT_REAL_GH", "gh")
    executor = runner or client.runner
    if executor is None:
        from lu_machinery.opsec.prepublish import PublishBlocked, real_gh

        try:
            executable = real_gh({**client.env, "AGENT_ORIGINAL_PATH": client.env.get("PATH", os.defpath)})
        except PublishBlocked:
            if slot:
                client._count(template, 599, pool=pool, slot=slot)
            if reserved_core_budget and budget_policy is not None:
                budget_policy.release(now, charged=False)
            return _result_process(args, Result(error="github_transport_unavailable"), {}, kwargs)
    presentation = _gh_api_presentation(args)
    # gh merges paginated JSON pages only without --include, and --verbose prints no frame.
    injected = not preserve_argv and presentation is not None and not (presentation.include or presentation.paginate or presentation.verbose)
    command = [executable, *args[1:]]
    if injected:
        flags_end = 2 + presentation.end
        command = [executable, *args[1:flags_end], "--include", *args[flags_end:]]
    call = dict(
        input=kwargs.get("input").encode() if isinstance(kwargs.get("input"), str) else kwargs.get("input"),
        env=client.env,
        cwd=_cwd(client),
        timeout=timeout,
        capture_output=True,
        check=False,
    )
    response = None
    response_core: tuple[int, int] | None = None
    try:
        if executor is None:
            # An added frame is removed again: the ceiling bounds what the caller gets.
            native = _transport_process(command, limit=client.max_response_bytes, framed=injected, **call)
        else:
            native = executor(command, **call)
        output, error = (
            value.encode() if isinstance(value, str) else value or b"" for value in (native.stdout, native.stderr)
        )
        framed = (
            _native_response(
                output,
                error,
                paginate=presentation.paginate,
                complete=client.max_response_bytes is None or len(output) <= client.max_response_bytes,
            )
            if presentation is not None and (presentation.include or injected)
            else None
        )
        response = framed[0] if framed is not None else None
        if response is not None:
            resp_headers = {k.lower(): v for k, v in response.headers.items()}
            resp_pool = resp_headers.get("x-ratelimit-resource", "core" if "core" in pools else None)
            resp_budget = _budget_headers(resp_headers)
            if resp_pool == "core" and resp_budget is not None and not _observation_reset_ignored("core", resp_budget[1], now):
                response_core = resp_budget
    except BaseException:
        if slot:
            client._count(template, 599, pool=pool, slot=slot)
        raise
    finally:
        if reserved_core_budget and budget_policy is not None:
            budget_policy.release(
                now,
                charged=(response is None or response.status != 304),
                observed_core=response_core,
                prior_core=observed_core,
            )
    if injected and framed is not None:
        output = output[framed[1] :]
    counted = request.settled_class() != "landing"
    limited = None
    try:
        limited = _native_limit(client, request, pools, native.returncode, response, error, runner)
    finally:
        if counted and (not slot or response is not None or limited):
            # One slot however many requests gh made for it, with GitHub's status when gh
            # printed it. A landing command is not counted. A command whose request admission could not read
            # is named by its known command words.
            client._count(template, response.status if response is not None else None, pool=pool, limit=limited, slot=slot)
        elif slot and not counted:
            client._count(template, 599, pool=pool, slot=slot)
    if limited is not None:
        if budget_policy is not None and "core" in pools and request.settled_class() is None:
            budget_policy.note_refusal()
        return _result_process(args, _limited(*limited), {}, kwargs)
    if client.max_response_bytes is not None and len(output) > client.max_response_bytes:
        return _result_process(args, Result(error="github_response_too_large"), {}, kwargs)
    text = kwargs.get("text") or kwargs.get("universal_newlines") or kwargs.get("encoding")
    for key, value in (("stdout", output), ("stderr", error)):
        value = (
            value.decode(kwargs.get("encoding") or "utf-8", errors=kwargs.get("errors") or "strict") if text else value
        )
        setattr(native, key, value)
        target = kwargs.get(key)
        if target not in (None, subprocess.PIPE, subprocess.DEVNULL, subprocess.STDOUT):
            target.write(value)
        elif target is None and not kwargs.get("capture_output"):
            import sys

            stream = getattr(sys, key)
            (stream.buffer if isinstance(value, bytes) else stream).write(value)
    native.args = args
    if kwargs.get("check") and native.returncode:
        raise subprocess.CalledProcessError(native.returncode, args, output=native.stdout, stderr=native.stderr)
    return native


def _run_command(args, *, runner=None, client=None, fresh=False, allow_stale=False, native=False, **kwargs):
    """subprocess.run-compatible seam; non-GitHub commands pass through.

    A CompletedProcess carries ``github_result``. Stale reads also emit a
    typed diagnostic to stderr, never a silently fresh status. Admission of
    public writes remains the caller's responsibility.
    """
    if not args or Path(str(args[0])).name not in {"gh", "gh.real"}:
        return (runner or subprocess.run)(args, **kwargs)
    if args[1:] in (["--version"], ["version"]):
        environment = colour_safe_environment(kwargs.get("env"))
        kwargs["env"] = environment
        if runner is None:
            from lu_machinery.opsec.prepublish import PublishBlocked, real_gh

            try:
                executable = real_gh({**environment, "AGENT_ORIGINAL_PATH": environment.get("PATH", os.defpath)})
            except PublishBlocked:
                return _result_process(args, Result(error="github_transport_unavailable"), {}, kwargs)
            args = [executable, *args[1:]]
        return (runner or subprocess.run)(args, **kwargs)
    limit = kwargs.pop("max_response_bytes", None)
    if limit is not None and (type(limit) is not int or limit < 0):
        raise ValueError("invalid GitHub response byte limit")
    host_args = list(args[2:])
    host_options, _ = _options(host_args, canonicalize_hosts=True)
    cwd = kwargs.get("cwd")
    if client is not None and (limit is not None or allow_stale or "--hostname" in host_options):
        from copy import copy

        # Per-call host and read options must never retarget the caller's client.
        client = copy(client)
        client.env = dict(client.env)
        if limit is not None:
            client.max_response_bytes = (
                min(client.max_response_bytes, limit) if client.max_response_bytes is not None else limit
            )
    if client is None:
        client = GitHubClient(env=kwargs.get("env"), cwd=cwd, runner=runner, max_response_bytes=limit)
    if cwd is not None:
        _CALL_CWD.set((client, cwd))  # run() restores the caller's binding when this call ends.
    if allow_stale:
        client.allow_stale = True
    timeout = kwargs.get("timeout") or 30
    if (
        client.env.get("AGENT_NO_MERGE") == "1"
        and args[1:3] in (["pr", "merge"], ["pr", "review"])
        and (args[2] == "merge" or any(a.split("=", 1)[0] in {"--approve", "-a"} for a in args[3:]))
    ):
        return _result_process(args, Result(error="github_worker_write_forbidden"), {}, kwargs)
    if "--hostname" in host_options:
        client._configure_host(_opt(host_options, "--hostname"))
        args = [*args[:2], *host_args]
    if native:
        return _native_command(args, client, runner, kwargs, preserve_argv=True)
    translation = _translation_options(args)
    if translation is None:
        return _native_command(args, client, runner, kwargs)
    options, positional = translation
    aliases = {
        "-s": "--status" if args[1] == "run" else "--state",
        "-B": "--base",
        "-l": "--label",
        "-S": "--search",
        "-A": "--author",
        "-a": "--assignee",
    }
    if args[1] == "run":
        aliases.update({"-w": "--workflow", "-b": "--branch", "-e": "--event", "-c": "--commit"})
    for short, long in aliases.items():
        if short in options and long not in options:
            options[long] = options[short]
    if args[1] == "api":
        request_headers = {}
        for raw_header in options.get("-H", []) + options.get("--header", []):
            name, _, value = raw_header.partition(":")
            request_headers[name.strip()] = value.strip()
        # What is sent is what gh would send: the one reading admission also uses.
        call = _gh_api_call(args[2:], stdin=kwargs.get("input"), cwd=_cwd(client))
        if call is None or call.unresolved:
            return _native_command(args, client, runner, kwargs)
        try:
            endpoint, payload = call.build()
        except GitHubUnpreparedRequest:
            # A source this client will not read stays gh's own, inside the same admission.
            return _native_command(args, client, runner, kwargs)
        if "--input" in options:
            json_depth.loads(payload, max_depth=_JSON_MAX_DEPTH)
        method = call.method
        if "--paginate" in options and method == "GET":
            # gh applies --jq to each page, and prints a non-list page as its
            # own document. A merged value is a different result, so those
            # shapes keep the native command. List pages concatenate; --slurp
            # wraps every page.
            if "--slurp" not in options and ("--jq" in options or "-q" in options):
                return _native_command(args, client, runner, kwargs)
            pages = _pages(client, endpoint, timeout=timeout, fresh=fresh, paginate=True)
            if isinstance(pages, Result):
                result = pages
            elif "--slurp" not in options and any(not isinstance(page.value, list) for page in pages):
                return _native_command(args, client, runner, kwargs)
            else:
                result = pages[0]
                result.value = (
                    [page.value for page in pages]
                    if "--slurp" in options
                    else [item for page in pages for item in page.value]
                )
                _merge_observation(result, *pages)
        else:
            result = client.request(
                method, endpoint, payload=payload, timeout=timeout, fresh=fresh, headers=request_headers
            )
    else:
        kind, action = args[1:3]
        if action == "download":
            result = _download_command(client, kind, options, positional, timeout=timeout)
        elif action in {"view", "list", "checks", "diff"}:
            result = _read_command(client, kind, action, options, positional, timeout=timeout, fresh=fresh)
        else:
            result = _write_command(
                client, kind, action, options, positional, timeout=timeout, input=kwargs.get("input")
            )
    # REST 404 is not gh's "Could not resolve to a PullRequest". Review
    # checkouts encode issue numbers, and only native gh distinguishes that
    # absence from an unreadable guard.
    if (
        args[1:3] == ["pr", "view"]
        and result.status == 404
        and result.error in {"github_http_error", "github_pr_not_found"}
    ):
        return _native_command(args, client, runner, kwargs)
    return _result_process(args, result, options, kwargs, api=args[1] == "api")


@dataclass
class CommandFailure:
    status: int | None = None
    reset_at: int | None = None


_COMMAND_FAILURE: contextvars.ContextVar[CommandFailure | None] = contextvars.ContextVar(
    "github_command_failure", default=None
)


@contextmanager
def observe_command_failure() -> Iterator[CommandFailure]:
    """Keep one wrapped command's status and reset when its caller discards the result."""
    failure = CommandFailure()
    with _COMMAND_FAILURE.set(failure):
        yield failure


def run(args, *, runner=None, client=None, fresh=False, allow_stale=False, **kwargs):
    """Return command/configuration errors through the subprocess contract.

    A landing verb or CI status read is one landing operation: the reads it makes (the
    merge's queue lookup, the pull request behind a check rollup) share its landing class.
    """
    binding = _CALL_CWD.set(None)
    try:
        with _landing_operation(_argv_landing_flow(args) if args else None):
            return _run_command(args, runner=runner, client=client, fresh=fresh, allow_stale=allow_stale, **kwargs)
    except (subprocess.TimeoutExpired, TimeoutError, ConnectionError):
        if (failure := _COMMAND_FAILURE.get()) is not None:
            failure.status = 599  # Same transport failure as _unavailable().
        raise
    except ValueError:
        return _result_process(args, Result(error="github_invalid_command"), {}, kwargs)
    finally:
        _CALL_CWD.reset(binding)


def check_output(args, **kwargs):
    kwargs.pop("check", None)
    return run(args, check=True, stdout=subprocess.PIPE, **kwargs).stdout


def http_open(request, *, timeout=30, opener=None, **kwargs):
    """HTTP seam for existing TLS/redirect-constrained GitHub integrations.

    The supplied opener keeps its security policy. Credential lifecycle
    responses are never cached; only budget headers are persisted.
    """
    import io
    import urllib.error
    import urllib.request

    client = GitHubClient(
        env={
            "GH_HOST": request.full_url,
            "GH_TOKEN": request.get_header("Authorization") or "http-unauthenticated",
            "GH_ENTERPRISE_TOKEN": request.get_header("Authorization") or "http-unauthenticated",
        }
    )
    if client.host in _api_hosts("github.com"):
        client._configure_host("github.com")
    method = request.get_method()
    # The opener sends ``request`` itself. Admission reads its body only if the decision needs
    # it, capturing it once (:class:`_DeferredBody`); the opener then sends exactly those bytes.
    body = _DeferredBody(request.data) if request.data is not None else None

    def transport(_method, endpoint, headers, _body, request_timeout):
        outgoing = body.request_for(request) if body is not None else request
        for key, value in headers.items():
            if key.lower() not in {k.lower() for k in outgoing.headers}:
                outgoing.add_header(key, value)
        try:
            opened = (opener or urllib.request.urlopen)(outgoing, timeout=request_timeout, **kwargs)
        except urllib.error.HTTPError as exc:
            opened = exc
        with opened as response:
            return Response(response.status, dict(response.headers.items()), response.read())

    client.transport = transport
    try:
        # POST/DELETE token endpoints contain sensitive responses and have no read cache.
        result = client.request(
            method,
            request.full_url,
            payload=body,
            timeout=timeout,
            fresh=True,
            raw_response=True,
            headers=dict(request.header_items()),
        )
    finally:
        if body is not None:
            body.close()
    if result.error == GitHubUnpreparedRequest.code:
        raise GitHubUnpreparedRequest(result.reason)
    if result.error and result.error != "github_rate_limited":
        encoded = result.value if isinstance(result.value, bytes) else json.dumps(result.value).encode()
        raise urllib.error.HTTPError(
            request.full_url, result.status, "GitHub HTTP request failed", result.headers, io.BytesIO(encoded)
        )
    value = result.require_fresh()
    stream = io.BytesIO(value if isinstance(value, bytes) else json.dumps(value).encode() if value is not None else b"")
    stream.status = result.status
    stream.headers = result.headers
    return stream


def command(args, *, runner=None, **kwargs):
    """Preserve the publisher's injectable whole-command test seam.

    Production uses ``run``; injected command executors replace the entire
    client, rather than pretending to be an HTTP transport. HTTP-level tests
    inject GitHubClient.transport instead.
    """
    if runner is None:
        return run(args, **kwargs)
    kwargs["env"] = colour_safe_environment(kwargs.get("env"))
    return runner(args, **kwargs)


def rest_read(operation, repo, fields, *, runner=None, env=None, cwd=None, **kwargs):
    """REST equivalents of former named GraphQL reads, with legacy shapes; merge facts are a landing flow."""
    with _landing_operation("merge-facts" if operation == "merge-facts" else None):
        return _rest_read(operation, repo, fields, runner=runner, env=env, cwd=cwd, **kwargs)


def _rest_read(operation, repo, fields, *, runner=None, env=None, cwd=None, **kwargs):
    client = GitHubClient(env=env, cwd=cwd)
    observed = []

    def get(endpoint, *, paginate=False, optional=False):
        args = ["gh", "api", "--method", "GET", endpoint]
        if paginate:
            args += ["--paginate"]
        proc = (
            command(
                args,
                runner=runner,
                client=client,
                fresh=operation != "budget",
                capture_output=True,
                text=True,
                cwd=cwd,
                env=env,
                timeout=kwargs.get("timeout"),
            )
            if runner is None
            else command(
                args, runner=runner, capture_output=True, text=True, cwd=cwd, env=env, timeout=kwargs.get("timeout")
            )
        )
        observed.append(getattr(proc, "github_result", None))
        if proc.returncode:
            observation = getattr(proc, "github_result", None)
            if optional and observation and observation.status == 404:
                return None
            if optional and runner is not None:
                # Command adapters may serialize the client's typed result.
                with suppress(ValueError, TypeError):
                    detail = json_depth.loads(proc.stdout, max_depth=_JSON_MAX_DEPTH)
                    if detail.get("error") == "github_http_error" and detail.get("status") == 404:
                        return None
            refusal = refusal_of(proc, injected=runner is not None)
            if refusal is not None:
                raise refusal
            raise RuntimeError("GitHub REST read failed")
        return json_depth.loads(proc.stdout, max_depth=_JSON_MAX_DEPTH)

    root = f"repos/{repo}"
    try:
        if operation == "budget":
            rate = get("rate_limit")["resources"]["graphql"]
            from datetime import UTC, datetime

            value = {
                "data": {
                    "rateLimit": {
                        **{k: rate[k] for k in ("limit", "remaining", "used")},
                        "resetAt": datetime.fromtimestamp(rate["reset"], UTC).isoformat().replace("+00:00", "Z"),
                    }
                }
            }
        elif operation == "default-head":
            repository = get(root)
            branch = repository["default_branch"]
            head = get(root + "/commits/" + quote(branch, safe=""))
            value = {
                "data": {
                    "repository": {
                        "nameWithOwner": repository["full_name"],
                        "defaultBranchRef": {"name": branch, "target": {"oid": head["sha"]}},
                    }
                }
            }
        elif operation == "pr-bases":
            rows = get(root + "/pulls?state=open&per_page=100", paginate=True)
            count = get("search/issues?" + urlencode({"q": f"repo:{repo} is:pr is:open", "per_page": 1}))
            if count.get("incomplete_results") is not False or type(count.get("total_count")) is not int:
                raise ValueError("incomplete GitHub search")
            value = {
                "data": {
                    "repository": {
                        "pullRequests": {
                            "totalCount": count["total_count"],
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [{"number": r["number"], "baseRefOid": r["base"]["sha"]} for r in rows],
                        }
                    }
                }
            }
        elif operation == "issue-states":
            states = {}
            for number in fields["numbers"]:
                issue = get(root + f"/issues/{number}", optional=True)
                if issue is not None:
                    if not isinstance(issue, dict) or not isinstance(issue.get("state"), str):
                        raise ValueError("malformed GitHub issue state")
                    states[f"i{number}"] = {"number": number, "state": issue["state"].upper()}
                else:
                    states[f"i{number}"] = None
            value = {"data": {"repository": states}}
        elif operation in {"issue-parent", "issue-scope", "subissues", "subissues-next", "subissue-batch"}:

            def _repo_slug(row):
                if not isinstance(row, dict):
                    raise ValueError("malformed GitHub issue row")
                repo_url = row.get("repository_url")
                if not isinstance(repo_url, str) or not repo_url.isascii() or "/repos/" not in repo_url:
                    raise ValueError("malformed GitHub repository_url")
                slug = repo_url.split("/repos/", 1)[1].strip()
                owner, sep, name = slug.partition("/")
                if (
                    not sep
                    or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug)
                    or slug.endswith(".git")
                    or owner in {".", ".."}
                    or name in {".", ".."}
                ):
                    raise ValueError("malformed GitHub repository_url")
                return slug

            def _summary_total(row):
                summary = row.get("sub_issues_summary")
                if summary is None:
                    return None
                if not isinstance(summary, dict):
                    raise ValueError("malformed GitHub sub_issues_summary")
                total = summary.get("total")
                if total is not None and (type(total) is not int or total < 0):
                    raise ValueError("malformed GitHub sub_issues_summary.total")
                return total

            def connection(number, cursor=None):
                if cursor is not None:
                    # This client returns complete REST collections. An opaque
                    # GraphQL cursor cannot safely be reinterpreted as a page.
                    raise ValueError("obsolete GitHub pagination cursor")
                rows = get(root + f"/issues/{number}/sub_issues?per_page=100", paginate=True)
                if not isinstance(rows, list):
                    raise ValueError("malformed GitHub sub_issues list")
                nodes = []
                for r in rows:
                    if not isinstance(r, dict) or type(r.get("number")) is not int or r["number"] < 1:
                        raise ValueError("malformed GitHub sub_issue row")
                    nodes.append(
                        {
                            "number": r["number"],
                            "repository": {"nameWithOwner": _repo_slug(r)},
                            "subIssuesSummary": {"total": _summary_total(r)},
                        }
                    )
                return {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}

            if operation == "subissue-batch":
                issues = {}
                for number, cursor in fields["cursors"].items():
                    parent = get(root + f"/issues/{number}", optional=True)
                    if parent is None:
                        issues[f"i{number}"] = None
                        continue
                    if not isinstance(parent, dict):
                        raise ValueError("malformed GitHub issue row")
                    issue = {"subIssues": connection(number, cursor)}
                    if number in fields["body_roots"] and cursor is None:
                        body = parent.get("body")
                        if body is not None and not isinstance(body, str):
                            raise ValueError("malformed GitHub issue body")
                        issue["body"] = body
                    issues[f"i{number}"] = issue
                value = {"data": {"repository": issues}}
            else:
                number = fields["number"]
                issue = get(root + f"/issues/{number}")
                if not isinstance(issue, dict):
                    raise ValueError("malformed GitHub issue row")
                if operation in {"issue-parent", "issue-scope"}:
                    parent = get(root + f"/issues/{number}/parent", optional=True)
                    if parent is not None:
                        if (
                            not isinstance(parent, dict)
                            or type(parent.get("number")) is not int
                            or parent["number"] < 1
                            or not isinstance(parent.get("html_url"), str)
                        ):
                            raise ValueError("malformed GitHub parent row")
                        parent = {
                            "number": parent["number"],
                            "url": parent["html_url"],
                            "repository": {"nameWithOwner": _repo_slug(parent)},
                        }
                    if (
                        "number" not in issue
                        or not isinstance(issue.get("state"), str)
                        or not isinstance(issue.get("html_url"), str)
                    ):
                        raise ValueError("malformed GitHub issue row")
                    row = {
                        "number": issue["number"],
                        "state": issue["state"].upper(),
                        "url": issue["html_url"],
                        "parent": parent,
                    }
                    if operation == "issue-scope":
                        body = issue.get("body")
                        labels = issue.get("labels")
                        if (
                            (body is not None and not isinstance(body, str))
                            or not isinstance(labels, list)
                            or any(not isinstance(r, dict) or not isinstance(r.get("name"), str) for r in labels)
                        ):
                            raise ValueError("malformed GitHub issue scope")
                        row.update(body=body, labels={"nodes": [{"name": r["name"]} for r in labels]})
                else:
                    body = issue.get("body")
                    if body is not None and not isinstance(body, str):
                        raise ValueError("malformed GitHub issue body")
                    row = {"body": body, "subIssues": connection(number, fields.get("cursor"))}
                value = {
                    "data": {
                        "repository": {"nameWithOwner": _repo_slug(issue), "issue": row}
                    }
                }
        elif operation == "merge-facts":
            groups = {}
            for slug, number in fields["batch"]:
                groups.setdefault(slug, []).append(number)
            data, errors = {}, []
            for i, (slug, numbers) in enumerate(groups.items()):
                alias = f"r{i}"
                data[alias] = {}
                for number in numbers:
                    pull_alias = f"p{number}"
                    try:
                        pull = get(f"repos/{slug}/pulls/{number}")
                        data[alias][pull_alias] = {"mergedAt": pull["merged_at"]}
                    except GitHubRateLimited:
                        raise
                    except (RuntimeError, ValueError, KeyError, TypeError):
                        errors.append({"message": "GitHub pull request lookup failed", "path": [alias, pull_alias]})
            value = {"data": data}
            if errors:
                value["errors"] = errors
        else:
            raise ValueError("unknown REST read")
    except GitHubRateLimited as exc:
        result = Result(error=exc.code, reset_at=exc.reset_at, status=429, reason=exc.reason)
    except (ValueError, KeyError, TypeError):
        result = Result(error="github_invalid_read")
    except RuntimeError:
        result = Result(error="github_read_failed", status=502)
    else:
        result = Result(
            value,
            stale=any(r.stale for r in observed if r),
            age_seconds=max((r.age_seconds for r in observed if r), default=0),
            reset_at=next((r.reset_at for r in observed if r and r.reset_at), None),
            reason=next((r.reason for r in observed if r and r.reason), None),
        )
    return _result_process(["github", operation], result, {}, kwargs)


def queue_read(operation, repo, fields, *, env=None, cwd=None, **kwargs):
    """Queue-only GraphQL fields joined to ordinary conditional REST reads; a landing flow."""
    with _landing_operation("queue-read"):
        return _queue_read(operation, repo, fields, env=env, cwd=cwd, **kwargs)


# What the REST reads also give; a state only GraphQL knows stays unknown.
_MERGE_STATES = frozenset({"CLEAN", "BLOCKED", "BEHIND", "DIRTY", "UNSTABLE", "DRAFT"})


def _only_pull_requests_failed(response, aliases):
    """Whether each error of a queue snapshot names one pull request; that one is unknown, the others are read."""
    if response.error != "github_graphql_error" or response.reason != "graphql_errors" or response.status != 200:
        return False
    paths = [entry.get("path") for entry in _graphql_errors(response.value)]
    return all(
        isinstance(path, list) and len(path) > 1 and path[0] == "repository" and str(path[1]) in aliases
        for path in paths
    )


def _queue_read(operation, repo, fields, *, env=None, cwd=None, **kwargs):
    client = GitHubClient(env=env, cwd=cwd)
    timeout = kwargs.get("timeout") or 30
    owner, name = repo.split("/", 1)
    observations = []
    if operation == "queue-snapshot":
        ordinary = _read_command(
            client,
            "pr",
            "list",
            {
                "--repo": [repo],
                "--state": ["open"],
                "--limit": ["1000"],
                "--json": ["id,number,title,isDraft,headRefOid,isCrossRepository,baseRefName,labels"],
            },
            [],
            timeout=timeout,
            fresh=True,
        )
        observations.append(ordinary)
        if ordinary.error:
            return _result_process(["github", operation], ordinary, {}, kwargs)
        rows = ordinary.value
        # One query answers for every pull request: a request for each would cost the keeper its run (#3198).
        selections = "__typename " + " ".join(
            f"p{r['number']}:pullRequest(number:{r['number']}){{isInMergeQueue mergeStateStatus autoMergeRequest{{enabledAt}}}}"
            for r in rows
        )
        selections += " " + " ".join(
            f"q{i}:mergeQueue(branch:{json.dumps(branch)}){{url}}"
            for i, branch in enumerate(sorted(fields["branches"]))
        )
        query = (
            "query($owner:String!,$name:String!){rateLimit{remaining cost resetAt} repository(owner:$owner,name:$name){"
            + selections
            + "}}"
        )
        response = client.request(
            "POST", "graphql", payload={"query": query, "variables": {"owner": owner, "name": name}}, timeout=timeout
        )
        if response.error and not _only_pull_requests_failed(response, {f"p{r['number']}" for r in rows}):
            return _result_process(["github", operation], response, {}, kwargs)
        observations.append(response)
        data = response.value.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("repository"), dict):
            return _result_process(["github", operation], Result(error="github_queue_unknown"), {}, kwargs)
        repository = data["repository"]
        for row in rows:
            membership = repository.pop(f"p{row['number']}", None)
            membership = membership if isinstance(membership, dict) else {}
            row["isInMergeQueue"] = membership.get("isInMergeQueue")
            row["autoMergeRequest"] = membership.get("autoMergeRequest")
            state = membership.get("mergeStateStatus")
            row["mergeStateStatus"] = state if isinstance(state, str) and state in _MERGE_STATES else "UNKNOWN"
        repository["pullRequests"] = {"totalCount": len(rows), "pageInfo": {"hasNextPage": False}, "nodes": rows}
        value = {"data": data}
    elif operation == "queue-status":
        # These are internal REST facts, including the derived merged
        # boolean; they are not a gh --json command vocabulary.
        ordinary = _read_command(
            client,
            "pr",
            "view",
            {
                "--repo": [repo],
                "--json": ["number,title,state,merged,mergeable,mergeStateStatus,headRefName,headRefOid,baseRefName"],
            },
            [str(fields["number"])],
            timeout=timeout,
            fresh=True,
        )
        if ordinary.error:
            return _result_process(["github", operation], ordinary, {}, kwargs)
        observations.append(ordinary)
        query = "query($owner:String!,$name:String!,$number:Int!,$branch:String!){repository(owner:$owner,name:$name){pullRequest(number:$number){isInMergeQueue isMergeQueueEnabled mergeQueueEntry{id position state enqueuedAt estimatedTimeToMerge jump solo headCommit{oid}}} mergeQueue(branch:$branch){url nextEntryEstimatedTimeToMerge entries(first:50){totalCount nodes{position state enqueuedAt estimatedTimeToMerge pullRequest{number}}}}}}"
        response = client.request(
            "POST",
            "graphql",
            payload={"query": query, "variables": {"owner": owner, "name": name, **fields}},
            timeout=timeout,
        )
        if response.error:
            return _result_process(["github", operation], response, {}, kwargs)
        observations.append(response)
        value = response.value
        repository = (value.get("data") or {}).get("repository")
        if isinstance(repository, dict) and isinstance(repository.get("pullRequest"), dict):
            repository["pullRequest"] = {**ordinary.value, **repository["pullRequest"]}
    else:
        raise ValueError("unknown queue operation")
    result = Result(
        value,
        stale=any(r.stale for r in observations),
        age_seconds=max(r.age_seconds for r in observations),
        reset_at=next((r.reset_at for r in observations if r.reset_at), None),
        reason=next((r.reason for r in observations if r.reason), None),
    )
    return _result_process(["github", operation], result, {}, kwargs)


def _graphql_errors(value):
    """Return the response's ``errors`` entries; any other shape has none."""
    errors = value.get("errors") if isinstance(value, dict) else None
    return errors if isinstance(errors, list) else []


GRAPHQL_ENVELOPE_KEYS = frozenset({"data", "errors", "extensions"})
"""Top-level keys permitted by the GraphQL over HTTP response specification."""
GRAPHQL_ERROR_REASONS = frozenset(
    {
        "invalid_json",
        "invalid_envelope",
        "invalid_errors",
        "invalid_data",
        "invalid_extensions",
        "graphql_errors",
    }
)
"""The closed set of typed reasons a GraphQL response is refused."""


class GitHubGraphQLEnvelopeError(ValueError):
    """A GitHub GraphQL response failed strict JSON decoding or envelope validation."""

    code = "github_graphql_error"

    def __init__(self, reason: str):
        if reason not in GRAPHQL_ERROR_REASONS:
            raise AssertionError(f"untyped GitHub GraphQL envelope error: {reason!r}")
        self.reason = reason
        super().__init__(f"{self.code} reason={reason}")


def _strict_object_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON object member")
        obj[key] = value
    return obj


def _strict_float(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"non-finite JSON number: {token}")
    return value


def loads_strict_json(raw, *, max_depth=_JSON_MAX_DEPTH):
    """Decode UTF-8 JSON strictly: no BOM, no duplicate object keys, no non-finite numbers, bounded depth."""
    if isinstance(raw, (bytes, bytearray)):
        text = bytes(raw).decode("utf-8")
    elif isinstance(raw, str):
        text = raw
    else:
        raise ValueError("JSON payload must be str or bytes")
    return json_depth.loads(
        text,
        max_depth=max_depth,
        object_pairs_hook=_strict_object_pairs,
        parse_float=_strict_float,
        parse_constant=_reject_constant,
    )


def validate_graphql_envelope(document):
    """Require a spec-compliant success GraphQL response envelope (GraphQL over HTTP §7.1).

    Allowed top-level members are ``{"data", "errors", "extensions"}``. Any ``errors``
    member (including empty or falsey values), any unknown top-level member, a missing or
    non-object ``data`` member, or a non-object ``extensions`` member raises
    :class:`GitHubGraphQLEnvelopeError` with a closed-set reason.
    """
    if not isinstance(document, dict) or not set(document) <= GRAPHQL_ENVELOPE_KEYS:
        raise GitHubGraphQLEnvelopeError("invalid_envelope")
    if "extensions" in document and not isinstance(document["extensions"], dict):
        raise GitHubGraphQLEnvelopeError("invalid_extensions")
    if "data" in document and document["data"] is not None and not isinstance(document["data"], dict):
        raise GitHubGraphQLEnvelopeError("invalid_data")
    if "errors" in document:
        errors = document["errors"]
        if not isinstance(errors, list) or not errors or any(not isinstance(entry, dict) for entry in errors):
            raise GitHubGraphQLEnvelopeError("invalid_errors")
        raise GitHubGraphQLEnvelopeError("graphql_errors")
    if "data" not in document or not isinstance(document["data"], dict):
        raise GitHubGraphQLEnvelopeError("invalid_data")
    return document


def parse_graphql_envelope(raw, *, max_depth=_JSON_MAX_DEPTH):
    """Strictly decode ``raw`` as JSON and validate its GraphQL response envelope."""
    try:
        document = loads_strict_json(raw, max_depth=max_depth)
    except (ValueError, RecursionError):
        raise GitHubGraphQLEnvelopeError("invalid_json") from None
    return validate_graphql_envelope(document)


def _is_graphql_rate_limited(document):
    """True when a validated GraphQL error document reports a primary GraphQL rate limit."""
    return any(
        isinstance(entry.get("type"), str) and entry["type"] in {"RATE_LIMIT", "RATE_LIMITED"}
        for entry in document["errors"]
    )


def _media_type(headers) -> str:
    raw = headers.get("content-type")
    if not isinstance(raw, str):
        return ""
    return raw.split(";", 1)[0].strip().lower()


def _is_graphql_media_type(headers) -> bool:
    return _media_type(headers) == "application/graphql-response+json"


def _is_json_media_type(headers) -> bool:
    media = _media_type(headers)
    return media == "application/json" or media.endswith("+json")


def _is_plain_http_error_body(body: bytes, headers: dict, exc: BaseException) -> bool:
    """True only for non-JSON HTTP gateway/proxy text (e.g. 502 HTML), never undecodable JSON/UTF-8."""
    if _is_json_media_type(headers) or not isinstance(exc, json.JSONDecodeError) or exc.msg == "Extra data":
        return False
    stripped = body.lstrip(b" \t\r\n")
    if not stripped or body.startswith(b"\xef\xbb\xbf") or stripped.startswith(b"\xef\xbb\xbf"):
        return False
    return stripped[0] not in (ord("{"), ord("["), ord('"'))


def _classify_graphql_response(response, headers, *, raw_response, reset_at, now):
    """Single classifier for every GraphQL HTTP response (2xx and non-2xx)."""
    success = 200 <= response.status < 300
    if not response.body:
        if not success and (response.status == 304 or not _is_graphql_media_type(headers)):
            return Result(None, status=response.status, error="github_http_error", reset_at=reset_at, headers=headers)
        return Result(
            response.body,
            status=response.status,
            error="github_graphql_error",
            headers=headers,
            reason="invalid_json",
            empty_body=True,
        )
    try:
        value = loads_strict_json(response.body)
    except (ValueError, RecursionError) as exc:
        if not success and _is_plain_http_error_body(response.body, headers, exc):
            return Result(
                response.body, status=response.status, error="github_http_error", reset_at=reset_at, headers=headers
            )
        return Result(
            response.body,
            status=response.status,
            error="github_graphql_error",
            headers=headers,
            reason="invalid_json",
            empty_body=False,
        )
    if (
        not success
        and isinstance(value, dict)
        and not _is_graphql_media_type(headers)
        and not (set(value) & GRAPHQL_ENVELOPE_KEYS)
        and isinstance(value.get("message"), str)
    ):
        return Result(value, status=response.status, error="github_http_error", reset_at=reset_at, headers=headers)
    try:
        validate_graphql_envelope(value)
    except GitHubGraphQLEnvelopeError as exc:
        if exc.reason == "graphql_errors" and _is_graphql_rate_limited(value):
            # A classification, not yet the caller's refusal: the request path reconciles this reset
            # with stored admission (:func:`_stored_refusal`) before :func:`_limited` reports it.
            return Result(
                status=429, error="github_rate_limited", reset_at=reset_at or int(now + 60), reason="pool_exhausted"
            )
        return Result(
            value,
            status=response.status,
            error="github_graphql_error",
            headers=headers,
            reason=exc.reason,
        )
    if not success:
        return Result(
            value,
            status=response.status,
            error="github_graphql_error",
            headers=headers,
            reason="invalid_envelope",
        )
    return Result(
        response.body if raw_response else value,
        status=response.status,
        headers=headers,
        empty_body=False,
    )


def _response_result(response, headers, *, graphql, raw_response, reset_at, now):
    """Classify a response independently of budget/cache persistence."""
    success = 200 <= response.status < 300
    if raw_response and success and not graphql:
        return Result(response.body, status=response.status, headers=headers, empty_body=not response.body)
    if graphql:
        return _classify_graphql_response(
            response,
            headers,
            raw_response=raw_response,
            reset_at=reset_at,
            now=now,
        )
    try:
        value = json_depth.loads(response.body, max_depth=_JSON_MAX_DEPTH) if response.body else None
    except ValueError:
        value = response.body
    if not success:
        return Result(value, status=response.status, error="github_http_error", reset_at=reset_at, headers=headers)
    return Result(
        response.body if raw_response else value,
        status=response.status,
        headers=headers,
        empty_body=not response.body,
    )


def _graphql_error_detail(value):
    """Redact object errors, keeping at most ten and 7 KiB of JSON, plus a truncation marker."""
    from lu_machinery.opsec.prepublish import CREDENTIAL_TOKEN_PATTERN

    def text(field):
        return CREDENTIAL_TOKEN_PATTERN.sub("[REDACTED]", field)[:500] if isinstance(field, str) else None

    errors, size = [], 2
    for entry in _graphql_errors(value):
        if not isinstance(entry, dict):
            continue
        detail = {"type": text(entry.get("type")), "message": text(entry.get("message"))}
        size += len(json.dumps(detail).encode()) + 2
        if len(errors) == 10 or size > 7 * 1024:
            errors.append({"type": "TRUNCATED", "message": "Additional GraphQL errors omitted"})
            break
        errors.append(detail)
    return errors


def _result_process(args, result, options, kwargs, *, api=True):
    if result.error:
        if (observed := _COMMAND_FAILURE.get()) is not None:
            observed.status = result.status
            # On other responses this is a budget observation, not a retry instruction.
            observed.reset_at = result.reset_at if result.error == "github_rate_limited" else None
        detail = {"error": result.error, "reset_at": result.reset_at}
        if result.error == "github_rate_limited":
            detail["reason"] = result.reason
        elif result.error == "github_http_error":
            detail["status"] = result.status
        elif result.error == GitHubUnpreparedRequest.code:
            detail["reason"] = result.reason
        elif result.error == "github_graphql_error":
            detail["errors"] = _graphql_error_detail(result.value)
            if result.reason:
                detail["reason"] = result.reason
        elif result.error in _MILESTONE_RESULT_ERRORS:
            if result.reason:
                detail["reason"] = result.reason
            if result.reason == "milestone_patch_failed":
                detail["status"] = result.status
        elif result.error in {"github_unsupported_command", "github_invalid_command"} and result.reason:
            detail["reason"] = result.reason
        if isinstance(result.created_pr, dict):
            for key in ("pr_number", "pr_url"):
                if key in result.created_pr:
                    detail[key] = result.created_pr[key]
        output = json.dumps(detail).encode()
        error = output
        code = 75 if result.error == "github_rate_limited" else 1
    else:
        # As for gh, a response with no body has nothing for jq to read: it prints nothing.
        empty = result.empty_body and _opt(options, "--jq", "-q")
        output = b"" if empty else _format_value(result.value, options, api=api)
        error = (
            json.dumps({"stale": True, "age_seconds": result.age_seconds, "reset_at": result.reset_at}).encode()
            if result.stale
            else b""
        )
        code = 0
    if kwargs.get("text") or kwargs.get("universal_newlines") or kwargs.get("encoding"):
        output, error = output.decode(kwargs.get("encoding") or "utf-8"), error.decode()
    completed = subprocess.CompletedProcess(args, code, output, error)
    completed.github_result = result
    for key, content in (("stdout", output), ("stderr", error)):
        target = kwargs.get(key)
        if target not in (None, subprocess.PIPE, subprocess.DEVNULL, subprocess.STDOUT):
            target.write(content)
        elif target is None and not kwargs.get("capture_output"):
            import sys

            stream = getattr(sys, key)
            if isinstance(content, bytes):
                stream.buffer.write(content)
            else:
                stream.write(content)
    if kwargs.get("check") and code:
        failure = subprocess.CalledProcessError(code, args, output=output, stderr=error)
        failure.github_result = result
        raise failure
    return completed


def _download_command(client, kind, options, positional, *, timeout):
    import fnmatch
    import io
    import stat
    import zipfile

    repo = _repo(options, client)
    root = f"repos/{repo}"
    pattern = _opt(options, "--pattern", "-p", default="*")
    if kind == "release":
        tag = positional[0] if positional else None
        release = client.request(
            "GET",
            root + "/releases/" + ("tags/" + quote(tag, safe="") if tag else "latest"),
            timeout=timeout,
            fresh=True,
        )
        if release.error:
            return release
        selected = [r for r in release.value.get("assets", []) if fnmatch.fnmatchcase(r["name"], pattern)]
    elif kind == "run":
        pages = _pages(
            client,
            f"{root}/actions/runs/{positional[0]}/artifacts?per_page=100",
            timeout=timeout,
            fresh=True,
            paginate=True,
        )
        if isinstance(pages, Result):
            return pages
        selected = [
            r
            for page in pages
            for r in page.value["artifacts"]
            if fnmatch.fnmatchcase(r["name"], pattern) and not r.get("expired")
        ]
    else:
        return Result(error="github_unsupported_command")
    if not selected:
        return Result(error="github_asset_not_found")
    output = _opt(options, "--output", "-O")
    if output and len(selected) != 1:
        return Result(error="github_asset_ambiguous")
    directory = Path(_opt(options, "--dir", "-D", default=_cwd(client) or Path.cwd()))
    for row in selected:
        endpoint = f"{root}/releases/assets/{row['id']}" if kind == "release" else row["archive_download_url"]
        downloaded = client.request(
            "GET", endpoint, headers={"Accept": "application/octet-stream"}, timeout=timeout, fresh=True
        )
        if downloaded.error:
            return downloaded
        if not isinstance(downloaded.value, bytes):
            return Result(error="github_asset_invalid")
        if output == "-":
            return downloaded
        if kind == "release":
            destination = Path(output) if output else directory / row["name"]
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(downloaded.value)
        else:
            destination = directory if len(selected) == 1 else directory / row["name"]
            destination.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(io.BytesIO(downloaded.value)) as archive:
                for member in archive.infolist():
                    path = Path(member.filename)
                    if path.is_absolute() or ".." in path.parts or stat.S_ISLNK(member.external_attr >> 16):
                        return Result(error="github_archive_unsafe")
                    target = (destination / path).resolve()
                    if not target.is_relative_to(destination.resolve()):
                        return Result(error="github_archive_unsafe")
                archive.extractall(destination)
    return Result("")


def timer(function):
    """A timer skips one run on a typed limit; it does not wait or retry.

    Its run is optional (:func:`_admission`): after its first refusal it sends nothing more, and a
    run that starts after a reset waits a random offset of up to :data:`REENTRY_JITTER_SECONDS`
    past it, so optional jobs never all re-enter at the moment a hold ends.
    """
    from functools import wraps

    @wraps(function)
    def wrapped(*args, **kwargs):
        run = _OPTIONAL_RUN.set(_OptionalRun(int.from_bytes(os.urandom(2), "big") % (REENTRY_JITTER_SECONDS + 1)))
        try:
            return function(*args, **kwargs)
        except GitHubRateLimited as exc:
            print(f"GitHub timer: skipped github_rate_limited reset_at={exc.reset_at} reason={exc.reason}")
            return 0
        except subprocess.CalledProcessError as exc:
            observation = getattr(exc, "github_result", None)
            if (
                exc.returncode != 75
                or not isinstance(observation, Result)
                or observation.error != "github_rate_limited"
            ):
                raise
            reset = observation.reset_at
            print(f"GitHub timer: skipped github_rate_limited reset_at={reset} reason={observation.reason}")
            return 0
        finally:
            _OPTIONAL_RUN.reset(run)

    return wrapped


def rate_limited_command(function):
    """Keep an exhausted publishing preflight in the typed command contract.

    On the publisher's vetted ``publish`` entry point, a verb that lands a PR runs as one
    landing operation, so its readiness and recovery reads share the verb's landing class.
    """
    from functools import wraps

    code = getattr(function, "__code__", None)
    vetted = code is not None and _code_identity(code) == (
        os.path.realpath(machinery_path(_PUBLISHER_ENTRY_POINT[0])),
        _PUBLISHER_ENTRY_POINT[1],
    )

    @wraps(function)
    def wrapped(*args, **kwargs):
        verb = args[0] if args else kwargs.get("verb")
        landing = vetted and isinstance(verb, str) and verb in _PUBLISHER_LANDING_VERBS
        try:
            with _landing_operation("publisher-landing-verb" if landing else None):
                return function(*args, **kwargs)
        except GitHubRateLimited as exc:
            result = Result(
                error=exc.code,
                reset_at=exc.reset_at,
                status=429,
                reason=exc.reason,
                created_pr=exc.created_pr,
            )
            return _result_process(["github", "publish"], result, {}, kwargs)

    return wrapped
