"""Opt-in, body-free wake sender. Only a terminal gateway reply writes to Fleet."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, sleep

from lu_machinery import agent_identity
from lu_machinery.common.github_client import loads_strict_json
from lu_machinery.common.repo_root import project_interpreter
from lu_machinery.control_plane.storage import StoreId, assert_component_supported
from lu_machinery.fleet_comms.artifacts import ArtifactStore
from lu_machinery.fleet_comms.authority import (
    EXTERNAL_WAKE_NAMESPACE,
    NOTICE_DIGEST_KIND,
    AuthorityService,
    load_external_recipients,
)
from lu_machinery.fleet_comms.efficiency_metrics import AUTHORITY_DELIVERY_ID_RE
from lu_machinery.fleet_comms.migrations import verify_applied_migrations
from lu_machinery.fleet_comms.paths import assert_store_write_allowed, default_plane_root

BOT_SCRIPT_ENV = "LU_SIGNALS_BOT_SCRIPT"
BOT_CONFIG_ENV = "LU_SIGNALS_BOT_CONFIG"
SETTINGS_ENV = "LU_FLEET_EXTERNAL_WAKE"
_UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_BACKOFF = (5, 10, 20, 40, 60)  # not-a-parameter: fixed per-recipient wake retry sequence (#2779)
_REPLIES = ("accepted", "retryable", "auth_failed", "permanent_rejected")

# Bound work per bot even if every queued delivery already has a receipt.
# Use the delivery-order index and only look up message kind on a receipt miss.
_PAGE = 1024  # not-a-parameter: scan quantum measured against the 50 ms turn budget (#2779)
_NEXT = """
    SELECT d.created_at, d.delivery_id,
           CASE WHEN (?, d.delivery_id) IN (SELECT namespace, idempotency_key FROM authority_idempotency)
                THEN 0 ELSE EXISTS (
                    SELECT 1 FROM comms_messages m WHERE m.message_id = d.message_id
                    AND m.kind <> ? AND (m.kind = 'stop' OR d.deadline_at IS NULL OR d.deadline_at > ?)
                ) END
    FROM authority_deliveries d
    WHERE d.state = 'queued' AND d.recipient = ?
      AND (d.created_at, d.delivery_id) > (?, ?) AND d.created_at <> ?
    ORDER BY d.created_at, d.delivery_id LIMIT ?
"""


def _settings() -> dict[str, str]:
    enabled = loads_strict_json(os.environ.get(SETTINGS_ENV, "").strip() or "{}")
    if not isinstance(enabled, dict):
        raise ValueError("invalid wake settings")
    if enabled:
        names, status = load_external_recipients(agent_identity.default_assignments_path())
        for bot, since in enabled.items():
            if status != "available" or bot not in names or not isinstance(since, str):
                raise ValueError("invalid external recipient or activation time")
            if datetime.strptime(since, _UTC_FORMAT).replace(tzinfo=UTC).strftime(_UTC_FORMAT) != since:
                raise ValueError("expected UTC seconds")
    return enabled


@contextmanager
def _gateway_file(key: str) -> Iterator[int]:
    # A bad setting pointing at a FIFO must not block other bots before the timeout starts.
    with open(os.environ[key], "rb", opener=lambda path, flags: os.open(path, flags | os.O_NONBLOCK)) as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise OSError("expected a regular gateway file")
        yield file.fileno()


def _wake(bot: str, did: str) -> str:
    # Pass open files by descriptor so process listings contain neither configured path.
    # executable pins the interpreter. Python uses argv[0] and PATH to locate its venv.
    try:
        interpreter = project_interpreter()
        with _gateway_file(BOT_SCRIPT_ENV) as script, _gateway_file(BOT_CONFIG_ENV) as config:
            done = subprocess.run(
                [
                    "python", "-I", f"/proc/self/fd/{script}", "--config", f"/proc/self/fd/{config}",
                    "wake", "--bot", bot, "--delivery-id", did,
                ],
                executable=interpreter, pass_fds=(script, config),
                env={"PATH": str(interpreter.parent) + os.pathsep + os.defpath},
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=3, check=False,  # not-a-parameter: reserve the rest of the ten-second turn for the peer
            )
    except (OSError, subprocess.SubprocessError):
        return "retryable"
    if done.returncode == 0:
        for word in _REPLIES:
            if done.stdout in (word.encode(), word.encode() + b"\n"):
                return word
    return "retryable"


@dataclass
class _Recipient:
    since: str
    failures: int = 0
    due: float = 0
    after: tuple[str, str] | None = None

    def scan(self, root: Path, bot: str) -> str | None:
        """Advance past skipped rows. Wrap at the end so late inserts are seen next pass."""
        now = datetime.now(UTC).strftime(_UTC_FORMAT)
        params = (EXTERNAL_WAKE_NAMESPACE, NOTICE_DIGEST_KIND, now, bot,
                  *(self.after or (self.since, "")), self.since, _PAGE)
        with ArtifactStore.open_readonly(root=root) as store:
            conn = store.connection
            verify_applied_migrations(conn)
            for count, (created, did, eligible) in enumerate(conn.execute(_NEXT, params), 1):
                if eligible:
                    if not isinstance(did, str) or not AUTHORITY_DELIVERY_ID_RE.fullmatch(did):
                        raise ValueError("invalid delivery identifier")
                    return did
                self.after = (created, did)
                if count == _PAGE:
                    return None
        self.after = None
        return None

    def send_one(self, root: Path, bot: str) -> bool:
        """Return whether another delivery can be tried immediately, after the other bots."""
        if monotonic() < self.due:
            return False
        did = self.scan(root, bot)
        if did is None:
            return self.after is not None
        result = _wake(bot, did)
        if result == "retryable":
            self.due = monotonic() + _BACKOFF[self.failures]
            self.failures = min(self.failures + 1, len(_BACKOFF) - 1)
            return False
        if result == "auth_failed":
            self.due = float("inf")
        else:
            with AuthorityService(root=root) as service:
                service.record_external_wake(did, result)
            self.failures = 0
        if result != "accepted":
            print(json.dumps({"status": result, "bot": bot, "delivery_id": did}), flush=True)
        return result != "auth_failed"


def run() -> None:
    recipients = {name: _Recipient(since) for name, since in _settings().items()}
    if not recipients:
        print(json.dumps({"status": "switched off"}))
        return
    if not all(os.environ.get(key, "").strip() for key in (BOT_SCRIPT_ENV, BOT_CONFIG_ENV)):
        raise ValueError("gateway unconfigured")
    assert_component_supported(StoreId.FLEET_COMMS, "authority_service")
    root = default_plane_root()
    assert_store_write_allowed(root / "comms.sqlite3", package_file=__file__)
    with (root / "external-wake.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while True:
            more = False
            for bot, recipient in recipients.items():
                if recipient.send_one(root, bot):
                    more = True
            if not more:
                # Poll idle inboxes once a second, waking earlier for a retry.
                now = monotonic()
                next_retry = min((r.due for r in recipients.values() if r.due > now), default=now + 1)
                sleep(min(1, next_retry - now))
