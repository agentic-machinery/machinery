"""Call consume repeatedly from one supervised service, sleeping on an empty inbox.

Load one trusted document with Settings.model_validate. Project keys are stable
identities, repository is the exact owner/name and binding selects an existing
read-only repository grant. All addresses are registered Fleet recipients.
Inject the trusted runner selected by service configuration, never by mail.
"""

import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated, Protocol, Self

from filelock import FileLock
from pydantic import BaseModel, Field, model_validator

from lu_machinery.api.opsec_scan import scan_text
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.secret_redactor import redact_text

Name = Annotated[str, Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,95}$")]
_REPO = r"[a-zA-Z0-9-]+/[a-zA-Z0-9_.-]+"
_REQUEST = re.compile(rf"Independent (?:read-only )?review requested for ({_REPO})#([1-9][0-9]{{0,9}})@([0-9a-fA-F]{{40}})")


class Project(BaseModel, extra="forbid", frozen=True):
    sender: Name
    contact: Name
    repository: str = Field(pattern=f"^{_REPO}$", max_length=140)
    binding: Name


class Settings(BaseModel, extra="forbid", frozen=True):
    recipient: Name
    coordinator: Name
    cto: Name
    projects: dict[Name, Project] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_routes(self) -> Self:
        projects = self.projects.values()
        if len({p.sender for p in projects}) != len(projects):
            raise ValueError("ambiguous project sender")
        addresses = {self.recipient, self.coordinator, self.cto, *(p.contact for p in projects)}
        if len(addresses) != 3 + len(projects):
            raise ValueError("overlapping service and project addresses")
        return self


@dataclass(frozen=True)
class Run:
    state: str
    head: str = ""
    verdict: str = ""
    summary: str = ""


class Runner(Protocol):
    """Authenticate by gateway receipt, never by the message's claimed sender.
    Refuse only via that receipt's trusted return route, idempotently by key.
    lookup reconciles dispatcher task + nonce via wait. None proves absence;
    ambiguous launch/read returns unknown. Only proven pre-verdict provider
    failures use provider_failed. start reserves the ID durably before launch,
    dispatches a pinned read-only snapshot and returns without waiting.
    active counts all outstanding reservations for the project, including retries.
    head returns a full open SHA, "closed", or None when unavailable.
    """

    def authenticate(self, message_id: str) -> str | None: ...
    def refuse(self, message_id: str, reason: str, key: str) -> None: ...
    def head(self, project: Project, pr: int) -> str | None: ...
    def active(self, key: str) -> int | None: ...
    def lookup(self, task: str) -> Run | None: ...
    def start(self, task: str, key: str, project: Project, pr: int, sha: str) -> None: ...


def _review(runner: Runner, key: str, project: Project, pr: int, sha: str) -> tuple[str, str]:
    label = f"{key}#{pr}@{sha}"
    base = "review-" + sha256(f"{project.repository}:{label}".encode()).hexdigest()[:40]
    retry = base + "-retry"
    # Check the retry first in case the original has already retired.
    task, run = retry, runner.lookup(retry)
    if run is None:
        task, run = base, runner.lookup(base)
    if run and run.state in ("running", "unknown", "spawning"):
        return run.state, f"{label} review {run.state}"

    current = runner.head(project, pr)
    if current == "closed":
        reason = "PR closed"
    elif not current or not re.fullmatch("[0-9a-f]{40}", current):
        reason = "current head unavailable"
    else:
        reason = f"head moved to {current}" if current != sha else ""

    if run:
        if run.state == "done" and run.head == sha and run.verdict in ("APPROVE", "REQUEST_CHANGES"):
            text = run.summary if len(run.summary) <= 16384 else ""
            text = "".join(c if c.isprintable() or c == "\n" else " " for c in text)
            safe = "" if scan_text(text) else (redact_text(text) or "")[:4000]
            return "final", f"Reviewed {label} {run.verdict} {reason}\n{safe}".strip()
        if task == retry or run.state != "provider_failed" or run.verdict or reason:
            return "failure", f"{label} review failed. {reason or 'No valid pinned verdict.'}"
        task = retry
    elif reason:
        return "final", f"{label} refused. {reason}"

    active = runner.active(key)
    if active not in (0, 1):
        return "waiting", f"{label} waiting for review capacity"
    runner.start(task, key, project, pr, sha)
    return "running", f"{label} review running"


def consume(fleet: AuthorityService, settings: Settings, runner: Runner) -> bool:
    """Process one available delivery. Leave pending work leased for later reconciliation."""
    address = settings.recipient
    # Serialize capacity check + reservation even across overlapping service starts.
    with FileLock(fleet.store.root / "external-reviews.lock"):
        lease = fleet.claim_next_delivery(address, address, lease_seconds=60, max_attempts=10080)
        if not lease:
            return False
        delivery = lease.delivery
        mid, did = delivery.message_id, delivery.delivery_id
        key = f"external-review:{did}:"
        # Publication may have committed before a crash. Never recompute that
        # reply against a different head or after the dispatcher record retires.
        if not fleet._marker("message", key + "final"):
            sender = runner.authenticate(mid)
            route = next(((k, p) for k, p in settings.projects.items() if p.sender == sender), None)
            if not route or fleet.get_message(mid).sender != sender:
                runner.refuse(mid, "Unauthorized project sender", key + "refusal")
            else:
                name, project = route
                body = fleet.read_delivery_body(did, worker_id=address, fence_token=lease.fence_token)
                match = _REQUEST.fullmatch(body.strip())
                state = "final"
                if not match:
                    reply = f"Invalid request. Example: Independent review requested for {project.repository}#12@{'a'*40}"
                elif match[1] != project.repository:
                    reply = "Unauthorized repository"
                else:
                    state, reply = _review(runner, name, project, int(match[2]), match[3].lower())
                recipients = [project.contact]
                if state == "failure":
                    recipients.extend((settings.coordinator, settings.cto))
                    state = "final"
                fleet.publish_message(sender=address, recipients=recipients, body=reply, idempotency_key=key + state)
                if state != "final":
                    return True
        fleet.acknowledge_delivery(did, worker_id=address, fence_token=lease.fence_token)
        return True
