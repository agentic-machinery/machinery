"""Machine-readable Monitor API and dashboard contracts.

The registry is intentionally family-based: most Monitor endpoints belong to
router families with the same source and freshness behavior. Tests verify that
every public FastAPI route and literal dashboard HTML page matches a contract.

The declarations here cover the machinery routes and pages. The product
contribution adds its own (``scripts.project_api.route_contracts``), and the
lookups read both: machinery first, then product
(Monitor split, C-4687).
"""

from __future__ import annotations

import os
import unicodedata
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from .product_contribution import ProductContribution, has_suffix, installed_product

ContractKind = Literal["http", "websocket"]
MatchType = Literal["exact", "prefix"]
RouteLocality = Literal["host_affine", "cluster_authoritative", "mixed"]


def _top() -> str:
    """Unresolved name of this file's top package directory."""
    return Path(os.path.abspath(__file__)).parents[1].name


def _rel(*parts: str) -> str:
    return "/".join((_top(), *parts))


def _mod(*parts: str) -> str:
    return ".".join((_top(), *parts))


@dataclass(frozen=True)
class RouteContract:
    pattern: str
    match: MatchType
    kind: ContractKind
    purpose: str
    source_of_truth: str
    freshness: str
    consumers: tuple[str, ...]
    overlap: str
    stale_risk: str
    recommendation: str
    locality: RouteLocality = "host_affine"
    mutates: bool = False
    replacement: str | None = None
    response_schema_version: str | None = None

    def matches(self, path: str, kind: ContractKind) -> bool:
        if self.kind != kind:
            return False
        if self.match == "exact":
            return path == self.pattern
        prefix = self.pattern.rstrip("/")
        return path == prefix or path.startswith(f"{prefix}/")

    @property
    def specificity(self) -> tuple[int, int]:
        return (1 if self.match == "exact" else 0, len(self.pattern))

    def to_dict(self) -> dict:
        data = asdict(self)
        data["consumers"] = list(self.consumers)
        return data


# Characters that show nothing: controls, format (bidi), unassigned, private-use and surrogate
# code points, line and paragraph separators, and the letters and symbols drawn as blanks.
_INVISIBLE_CATEGORIES = frozenset({"Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp"})
_BLANK_GLYPHS = frozenset("\u115f\u1160\u2800\u3164\uffa0")


def _visible_text(text: str) -> str:
    """``text`` as one line of visible text, or ``""`` when a reader would see nothing.

    Invisible characters are dropped and runs of whitespace collapse to one space. What is
    left counts only when it holds a letter, number, punctuation mark or symbol.
    """
    kept = "".join(
        ch for ch in text if unicodedata.category(ch) not in _INVISIBLE_CATEGORIES and ch not in _BLANK_GLYPHS
    )
    line = " ".join(kept.split())
    return line if any(unicodedata.category(ch)[0] in "LNPS" for ch in line) else ""


@dataclass(frozen=True)
class PageContract:
    file: str
    url: str
    purpose: str
    source_of_truth: str
    freshness: str
    consumers: tuple[str, ...]
    overlap: str
    stale_risk: str
    recommendation: str
    label: str = ""
    nav_group: str = ""

    @property
    def nav_label(self) -> str:
        """The name the Monitor navigation shows, never empty.

        The declared label, else one derived from the file name, else from the URL path
        (``/`` is "Home"), else the URL itself. Each candidate is cleaned to one line of
        visible text (``_visible_text``) and used only if something visible is left.
        """
        if label := _visible_text(self.label):
            return label
        if self.url == "/":
            return "Home"
        file_name = Path(self.file).name
        # The file name without its suffix, by the rule has_suffix states (``PurePath.stem`` changed in 3.14).
        stem = file_name.rpartition(".")[0] if has_suffix(file_name) else file_name
        for source in (stem, self.url.strip("/")):
            if name := _visible_text(source.replace("-", " ").replace("_", " ")):
                return name.capitalize()
        return _visible_text(self.url) or "Untitled page"

    def to_dict(self) -> dict:
        data = asdict(self)
        data["consumers"] = list(self.consumers)
        return data


ROUTE_CONTRACTS: tuple[RouteContract, ...] = (
    RouteContract(
        "/api/epics/v1",
        "prefix",
        "http",
        "Remote TTL-fenced epic registry, lease claim, heartbeat, handoff, release, and bounded digest projection.",
        "API-host SessionStreamStore seeded at process start from the release snapshot's "
        f"{_rel('config', 'issue_streams.yaml')}; no PID probe and no GitHub enrichment.",
        "Registry identity is fresh at the last successful API restart; lease state and bounded digest are read per request, "
        "while the epic listing (5 s TTL) and /api/epics/v1/health store audit (60 s TTL) cache by exact SQLite DB+WAL generation.",
        ("remote orchestrators", "launchers", "Monitor"),
        "Complements local session-supervisor hooks; it is the remote authority for v1 epic leases and a snapshot projection for registry identity.",
        "high if callers treat lease: null as never claimed, or treat registry status as live parity rather than last-restart snapshot state",
        "keep as the M2 registry-seeded remote lifecycle contract",
        locality="cluster_authoritative",
        mutates=True,
    ),
    RouteContract(
        "/api/session-streams/v1/coordinators",
        "exact",
        "http",
        "Read-only coordinator roster: goal, team, 24h results and waits for trusted callers; name and live/resting state only publicly.",
        "Issue-stream registry, session leases, delegate records, Fleet status reports and the stored pull-request projection.",
        "Reads a current lease, a fresh active-task snapshot and the latest valid report for its exact turn. "
        "Freshness headers reflect the active-task snapshot. Incomplete public PR reads are marked as such. "
        "Unavailable inputs remain unknown. Report summaries use the local Monitor body-read guard.",
        ("index.html", "operators"),
        "Shows the CTO and registered streams even when no coordinator is running.",
        "medium if an unavailable source is mistaken for a missing coordinator",
        "keep",
        response_schema_version="coordinator-status.v1",
    ),
    RouteContract("/api/session-streams/v1/coordinators/{coordinator_id}", "exact", "http",
                  "Trusted Monitor detail for one coordinator ('cto' or 'epic:<N>'): goal, live team, 24h results and waits.",
                  "Stored coordinator inventory, leases, Fleet status reports, owner waits and pull-request projection.",
                  "Loopback-only (body-read guard), served from stored snapshots without per-request task scans; 400/404/403.",
                  ("operators", "agents"), "Detail view paired with /api/session-streams/v1/coordinators.",
                  "medium if incomplete history or unknown liveness is treated as complete or dead", "keep",
                  response_schema_version="coordinator-detail.v1"),
    RouteContract(
        "/api/session-streams",
        "prefix",
        "http",
        "Read-only session-stream status and digest surfaces.",
        "SessionStreamStore.",
        "No route cache; every request reads the configured database.",
        ("agents", "Monitor", "session-stream consumers"),
        "Complements the remote /api/epics/v1 lifecycle projection; it never exposes filesystem paths.",
        "medium if callers treat local inventory as remote lease authority",
        "keep as the path-free session-stream observability contract",
        locality="mixed",
        response_schema_version="session-streams.v3",
    ),
    RouteContract(
        "/api/ops/v1/test-slots",
        "exact",
        "http",
        "Host test-slot pool (#10662): slots in use, holders by task, the FIFO queue with positions, and wait times.",
        "This host's private test-slot pool directory: flock-live holder records and queue tickets "
        f"({_rel('common', 'test_slots.py')}).",
        "Read live per request; flock decides liveness, so a crashed holder disappears at once. No cache. "
        "`placement_servers` holds the other servers' counts, cached for 30 seconds.",
        ("operators", "dispatch", "agents"),
        f"Same data as `python -m {_mod('common', 'test_slots')} status --json`; dispatch admission reads the queue depth.",
        "low; read-only and path-free",
        "keep",
        response_schema_version="test-slots.status.v1",
    ),
    RouteContract(
        "/api/ops/v1/load-samples",
        "exact",
        "http",
        "Bounded high-load attribution: CPU command names and test-slot holders (#10715).",
        "Ignored batch_state load-samples ring on this Monitor host.",
        "Existing Monitor periodic collector; above LU_LOAD_SAMPLE_THRESHOLD, at most once per 60 seconds; last 500 samples.",
        ("operators", "agents"),
        "Complements the live test-slot status; CPU shares use one CPU as 100%.",
        "low; read-only, command names only, no process arguments or paths",
        "keep",
        response_schema_version="load-samples.v1",
    ),
    RouteContract(
        "/api/ops/v1/alerts",
        "exact",
        "http",
        "Alerts firing now in the host Alertmanager, in plain English. Each row has eight keys: alertname (a listed name, else UnrecognizedAlert), title, meaning, next_step, subject, owner, severity and starts_at, plus optional marks needs_owner, down_for_owner and own_check (present only when true; never on UnrecognizedAlert). The title, meaning and next_step come from a fixed table keyed by alert name and are null for UnrecognizedAlert. The owner is the Fleet page area name from alert_owners.yaml, or null when unmapped. The subject comes only from fixed, packaged or configured allow-listed label sets (pool, cli, site, repo, host, source, unit, category, reason, incident); known private repositories appear as 'a private repository', public-registry repositories not yet confirmed public via confirmed_public_by_key appear as 'a repository (visibility not confirmed yet)', servers use neutral opaque names, and unlisted label values are never echoed and appear as their kind with '(name not listed)'. Identical alerts measured by multiple exporters (including host scrapes differing only in job and exported_host) deduplicate to one row at highest severity and earliest start. The severity (critical, warning, info, none or unknown) and starts_at (a normalised UTC time, or null) are read per instance and sanitised. The dead-man heartbeat is a flag, not a row.",
        "The loopback Alertmanager v2 alerts API (active, silenced and inhibited alerts are read; suppressed rows are never emitted, and alerts with silencedBy are used only to suppress a matching CtoCriticalIncident alongside active targets).",
        "15-second cache; its cheap loopback read refreshes on expiry before returning. A 60-second display bound allows cache-hit age, the collector, page and HTTP budgets even with concurrent readers. Observation age is exposed in snapshot headers. An unreachable Alertmanager is unknown, never an empty list.",
        ("index.html", "operators"),
        "Complements Prometheus and the alert relay; annotation text and every label other than the sanitised alert name, severity and allow-listed subject (instance, job and the generator URL among them) are never returned.",
        "low; read-only and allow-listed",
        "keep as the machinery home's alerts reading",
    ),
    RouteContract(
        "/api/ops/v1/disk",
        "exact",
        "http",
        "Disk use per server, filesystem and category (#2302): bytes, share of used, 7-day change, items, oldest item "
        "age, retention limit and bytes over it, plus each filesystem's used, unmeasured and unreadable figures and "
        "whether its categories add up to used bytes within the census tolerance. A server without census series is "
        "unknown; unreported_servers counts node exporters that serve no census.",
        f"The hourly census series ({_rel('hygiene', 'disk_census.py')}) each server's node exporter serves, read "
        "from the loopback Prometheus; the 7-day change is the same series 7 days earlier.",
        "60-second cache over the census's hourly runs; a server whose last run is over 3 hours old is stale. An "
        "unreachable Prometheus or a refused series is unknown, never an empty list.",
        ("index.html", "operators", "retention enforcement"),
        "Complements Prometheus and its alert rules; instance, job and every other scrape label stay server-side, "
        "and only names the census's own rules admit pass, so no host path is served.",
        "low; read-only and path-free",
        "keep",
        response_schema_version="ops-disk-census.v1",
    ),
    RouteContract(
        "/api/ops/v1/incidents",
        "exact",
        "http",
        "Open journal incidents (infra #2275), oldest first: id, server, unit, owner, area, count, first and last seen, "
        "age, reopened and alerted. status tells an empty list apart: ok is a complete, fresh snapshot; unknown "
        "with a null open_count and no rows is a missing, unreadable, foreign or malformed snapshot; unknown "
        "(incomplete_run) keeps the rows and count of a run that could not read every journal, at any age; stale "
        "is a complete snapshot older than the writer's 30-minute bound, with its rows.",
        "The SRE watch's lu-journal-incidents.v1 snapshot in batch_state (journal-incidents/latest.json), "
        "written every 12 minutes from both servers' journals.",
        "Read per request; no cache. Observation age is exposed in snapshot headers.",
        ("operators", "agents"),
        "Complements the alerts reading and the SRE watch's per-incident message to the CTO; log text and "
        "closed incidents stay server-side.",
        "low; read-only and allow-listed",
        "keep",
        response_schema_version="ops-journal-incidents.v1",
    ),
    RouteContract(
        "/api/ops/v1/tool-readiness",
        "exact",
        "http",
        "Whether each agent role has the tools its job needs on each server (#3073): one row per server, seat and tool "
        "with pass, fail or not_run, the error text, the change since that cell was last measured and since when its "
        "case is open. not_run measured nothing and is never a pass. status is unknown when no run is stored or the "
        "store or its newest run is unreadable, and stale once two daily runs are missing.",
        f"The append-only runs {_rel('ops', 'tool_readiness.py')} writes in batch_state "
        "(tool-readiness/), from one short real task per seat and server each day.",
        "Read per request; no cache. Observation age is exposed in snapshot headers.",
        ("index.html", "operators", "agents", "weekly retro"),
        "Complements the launch-time tool checks: those refuse one task, this shows every role each day. Error text is "
        "redacted, stripped of host paths and withheld when the privacy scan flags it.",
        "low; read-only and allow-listed",
        "keep",
        response_schema_version="ops-tool-readiness.v1",
    ),
    RouteContract(
        "/artifacts",
        "prefix",
        "http",
        "Human artifact browser and approved documentation artifact serving.",
        "docs, audit, and other approved artifact roots.",
        "No route cache; serves artifacts.html for browser requests and JSON/file listings on demand.",
        ("artifacts.html", "humans"),
        "Serves artifact metadata for artifacts.html and approved file listings.",
        "low",
        "keep",
    ),
    RouteContract(
        "/files",
        "prefix",
        "http",
        "Approved documentation artifact serving alias.",
        "docs, audit, and other approved artifact roots.",
        "No route cache; live filesystem serving with extension/root allowlists.",
        ("humans", "agents"),
        "Alias of /artifacts file serving without the browser page default.",
        "low",
        "keep",
    ),
    RouteContract(
        "/api/fleet/seats",
        "exact",
        "http",
        "Configured Fleet Comms seats, cloud tests, and an independent live view of reports from the owner's computers.",
        "Driver and external recipient registries, SQLite Fleet Comms deliveries, live session-stream leases, the "
        "gateway's last external contacts and own-report.v1 files, and the records cloud_test_run keeps in the scratch root.",
        "The bare path serves stored seats. ?view=own-computers is a live read with bounded session and usage rows.",
        ("fleet.html", "subscriptions.html", "comms.html", "operators", "agents"),
        "Seat ids also filter Fleet deliveries. The query view reads the latest report per session and sums seven days "
        "of received reports for display, independently of subscription limits and the routing budget.",
        "medium if unavailable sources are mistaken for no queued mail or no live lease",
        "keep as the read-only seat projection",
        locality="cluster_authoritative",
        mutates=False,
    ),
    RouteContract(
        "/api/fleet/deliveries",
        "exact",
        "http",
        "Paged Fleet Comms delivery records for exact roster seats.",
        "SQLite authority deliveries joined to allowlisted sender and kind labels.",
        "Per-request read-only snapshot. Limit and offset page one consistent SQLite read.",
        ("comms.html", "operators", "agents"),
        "The queued filter shares its recipient set with the seat backlog count.",
        "high if message content or labels outside the approved vocabulary escape the projection",
        "keep as the body-free delivery projection",
        locality="cluster_authoritative",
        mutates=False,
    ),
    RouteContract(
        "/api/fleet/messages/{message_id}/body",
        "exact",
        "http",
        "Read one visible Fleet message body. Returns typed expired, oversized, withheld, corrupt and unavailable states.",
        "Canonical Fleet Comms SQLite authority, configured delivery roster and the message's verified CAS body reference.",
        "Loopback-only, on demand, read-only and no-store. Bounds raw bytes, serialized response, SQLite work and concurrency.",
        ("comms.html", "operators"),
        "Uses the same local access guard and secrets-and-paths redaction as the ACP transcript route.",
        "high if body content crosses the operator boundary",
        "keep as the on-demand Fleet message reader",
        locality="cluster_authoritative",
    ),
    RouteContract(
        "/api/fleet/messages/{message_id}/thread",
        "exact",
        "http",
        "Page the visible metadata in the selected message's thread, channel and conversation.",
        "Canonical Fleet Comms SQLite authority and configured delivery roster.",
        "Loopback-only, on demand, read-only and no-store. An offset page contains no bodies.",
        ("comms.html", "operators"),
        "The message body route uses the same visibility rule. This route supplies IDs for further selection.",
        "high if unrelated or hidden message records appear in a thread",
        "keep as the metadata-only Fleet thread reader",
        locality="cluster_authoritative",
    ),
    RouteContract(
        "/api/fleet",
        "prefix",
        "http",
        "Read-only observer for Fleet Comms: plane health, seats, deliveries, message bodies and threads, and ACP conversations.",
        "Fleet-comms v1 read models, endpoint registry metadata, and sanitized runtime/ACP projections.",
        "No response cache except the default acp/conversations page, served stale-while-revalidate (state_helpers.swr_route): the last value at once with its true age in X-Snapshot-Age-S for 15 s; every other route opens the durable plane in SQLite read-only mode. Lists have deterministic order and bounded limit/offset pages; inline bodies are preview-only, redacted, and never fetch artifact blobs.",
        ("operators", "agents"),
        "Consolidates observation previously spread across comms, runtime, ACP, and session-stream pages; legacy pages remain during the pre-flip soak.",
        "medium if a consumer mistakes the observer for plane authority or relies on an absent optional table as evidence of no historical work",
        "keep as the pre-flip consolidated observer; file handoffs remain authoritative and all fleet routes are read-only",
        locality="cluster_authoritative",
        response_schema_version="comms.v2",
    ),
    RouteContract(
        "/api/comms",
        "prefix",
        "http",
        "Fleet Comms metrics, plane status, body-free inbox counts and batch progress.",
        "Fleet Comms authority plane (read-only) and build state.",
        "Metrics has a startup-warmed 30-second cache with background refresh and a 120-second display bound allowing two page cycles and collection margin. Other routes read live. No route mutates state.",
        ("progress.html", "fleet.html", "agents"),
        "Fleet Comms is the only message store; the legacy broker and channel stores are removed (#515).",
        "low/medium",
        "keep",
        locality="mixed",
        response_schema_version="comms.v2",
    ),
    RouteContract(
        "/api/delegate/active",
        "exact",
        "http",
        "Active delegated task summaries without a request-time history scan.",
        "Context-owned snapshot of task JSON and process liveness, warmed during startup.",
        "One background writer waits 5 seconds between collections. Snapshot headers expose age including collection time, a 60-second bound and fresh/stale state. Before the first successful collection: 503, unknown age, Retry-After 2. A read that wakes the writer waits up to 2 seconds for a fresh dispatch inventory, then can return the last observation with its true age.",
        ("index.html", "fleet.html", "agents"),
        "Active view of /api/delegate/tasks. The opt-in view=monitor shows worker activity without repository "
        "or task identifiers. queued lists the starts that wait for host capacity, in order, with position, age and the "
        "limit each one hit; only trusted local reads without view=monitor get it, and it is absent while none waits.",
        "Observation can lag by the refresh delay plus collection time; inspect the age header.",
        "keep",
    ),
    RouteContract(
        "/api/delegate",
        "prefix",
        "http",
        "Delegated task list, active task count, and task result detail.",
        "batch_state/tasks/*.json, process liveness, and task result files.",
        "Recent tasks uses one 30-second background snapshot with a 90-second bound and observation age in headers; a read that wakes it waits at most 0.5 s. /api/delegate/tasks serves the last matching page with its true age in X-Snapshot-Age-S, shares it across limits for the same status, and refreshes it after 10 s. The first read of a status waits for a history scan. Other reads use the task cache and live filesystem/process checks.",
        ("fleet.html", "agents"),
        "Complements /api/orient.delegate.",
        "low",
        "keep",
    ),
    RouteContract(
        "/api/credits",
        "exact",
        "http",
        "Read-only per-page credits gauges and per-page contribution rows (#2336). Without repo, lists configured "
        "public repositories; with repo, returns per-surface totals, writer/reviser/checker counts, incomplete and "
        "checkout staleness; with page, returns the page's canonical rows and public-safe store verification.",
        f"Configured product primary checkouts via {_rel('config', 'fleet_repos.yaml')} credits_map, "
        "credits/summary.json, credits/<surface>/*.jsonl, and read-only store digest checks.",
        "Read live per request; Cache-Control: no-store; never mutates storage and never exposes host paths.",
        ("operators", "agents"),
        "Read-only Monitor view over the credits files written by python -m lu_machinery.credits sync.",
        "low; read-only, path-free, fails closed with credits_not_configured for unconfigured repositories",
        "keep as the read-only page-credits observer",
        response_schema_version="credits_api.v1",
    ),
    RouteContract(
        "/api/worktrees",
        "exact",
        "http",
        "Active git worktree registry.",
        "git worktree list --porcelain, per-worktree git status, and git log -1.",
        "No route cache; each git subprocess has a bounded timeout.",
        ("agents", "cold-start tooling", "worktree hygiene"),
        "Complements /api/git/cleanup.",
        "low; failures degrade to empty/error payload",
        "keep",
    ),
    RouteContract(
        "/api/runtime/routing",
        "exact",
        "http",
        "How work was routed, for the Routing page: one row per dispatch and review seat in the last 24 hours (safe "
        "work description or 'Work description unavailable', confirmed public project display name, what was asked, "
        "the model and pool chosen, who chose each where the record proves it, the admission outcome, any recorded "
        "substitution) with per-lane counts, and the subscription pools in page order.",
        "Hot task records (batch_state/tasks) with the admission snapshot each dispatch records, the Monitor project "
        f"catalog, and the start-refusal and pid-less liveness rules of {_rel('orchestration', 'dispatch_admission.py')}.",
        "recent is one scan of the task records, served stale-while-revalidate (state_helpers.cache_read_swr): while "
        "a newer scan runs, the last good reading stays served with its true age up to 90 s (refreshed after 30 s, "
        "stale after 90 s); a cold or expired read waits up to 0.5 s before answering pending and retrying after 3 s. "
        "Its age_s and X-Snapshot-Age-S count from the scan's as_of. Store readability is probed on every request: "
        "a listing fault is typed unknown with its reason at once, never zero, and unreadable records make the scan partial.",
        ("routing.html", "operators", "agents"),
        "Replaces /api/runtime/routing-assignments, whose routing-reservation ledger lost its only writer when the "
        "sealed formal review path was retired; reads the task records dispatch already writes instead of keeping a "
        "second record.",
        "medium if a review row's model is read as the resolver's pick (the task record keeps the seat that ran, "
        "not who chose it)",
        "keep as the routing observer; routing stays with the brief, the account choice, admission and the resolver",
        response_schema_version="routing.v1",
    ),
    RouteContract(
        "/api/runtime/subscriptions",
        "exact",
        "http",
        "Every subscription account's weekly usage, unspent headroom verdict at reset, pace, 5-hour and scoped windows, credits, banked resets and plan renewal or end, one row per account grouped by provider. Also lists non-retired catalog model IDs.",
        "The Monitor's validated per-account Claude snapshots, the host usage cache (Codex, AGY, Grok+Cursor), the operator's plan-facts file and the fleet model catalog.",
        "The subscriptions section of the collector's stored routing budget, refreshed every minute, never a provider call; each account carries its read time and is stale after 15 minutes; missing usage is typed unknown and an unreadable catalog is null.",
        ("index.html", "agents", "operators"),
        "The routing-budget route with include_subscriptions=true serves the same stored section to the pages. The console command python -m lu_machinery.api.subscriptions prints the underlying usage snapshot.",
        "medium if a stale or unknown reading is read as current headroom",
        "keep as the subscriptions view",
    ),
    RouteContract(
        "/api/ai-accounts/v1",
        "exact",
        "http",
        "Server-ranked limits (weekly, 5-hour and prepaid credit run-outs soonest first, unspent nearest reset first, "
        "fine summary and unknown with reasons, each with separate routing state), non-ended subscription quota and "
        "prepaid API credit figures with a source and age per figure.",
        "Live Monitor subscription, pool-status and API-account readers, cached dispatch spend estimates, and optional provider reports.",
        "Subscription windows, routing verdicts and in-memory API balances are read fresh per request so they agree with "
        "Subscriptions; task-store credit spend scans use a bounded SWR cache and provider reports carry their observation age. "
        "Unreadable, stale or lower-bound figures stay unknown.",
        ("index.html", "subscriptions.html", "ai-accounts.html", "operators", "agents"),
        "The brief and Budget use the prepaid credit pools in their account tables. Budget and AI Accounts use the limits ranking.",
        "medium if estimated remaining credit or delayed billing data is treated as a current provider balance",
        "use for ranked limits, account and credit checks",
        response_schema_version="ai-accounts.v1",
    ),
    RouteContract(
        "/api/provider-limits/v1",
        "exact",
        "http",
        "Every watched provider model with a daily request limit, one row per account and model: used today, limit, left, "
        "when the next day starts, age of the reading and state (ok, left_over, used_up, unknown).",
        "The provider's own usage meter for the use; provider_limits.yaml for the models, the limits and the date a "
        "person read them.",
        "The snapshot collector reads the meter every 10 minutes and at the start of a day; a request never does. The "
        "meter itself runs up to 150 seconds behind. A failed read keeps the last one until 25 minutes, then the row is unknown.",
        ("subscriptions.html", "operators", "agents"),
        "/api/ai-accounts/v1 has prepaid credit and subscription windows; this has free daily room that is lost at the end of the day.",
        "medium if an unknown row is read as zero use",
        "use to plan recordings within the free daily room",
        response_schema_version="provider-limits.v1",
    ),
    RouteContract(
        "/api/runtime/acp/conversations/{conversation_id}/transcript",
        "exact",
        "http",
        "Loopback-only read-only ACP discussion transcript with explicit per-turn and transcript states "
        "(ok, body_expired, withheld, missing_or_corrupt, oversized_or_partial, backend_unavailable). "
        "Only allowlisted producers (acpx-discuss:<lane> turns and authority-message ACP turns) and kinds "
        "(request, reply, synthesis) are served; anything off-allowlist is withheld with a typed reason. "
        "Every allowed body and label passes through redact_text then sanitize_text server-side before caps "
        "and serialization; redaction is best-effort for secrets and filesystem paths only (hostnames and "
        "IP addresses are not redacted). "
        "Redaction covers plain text and JSON (including JSON nested inside JSON strings up to the depth "
        "cap); other encodings (base64, URL-encoding, HTML entities, compression) are out of scope. "
        "Only a body (or nested string) that is one complete JSON object, array or string is redacted "
        "structurally; any other text, whatever it starts with, is plain text and its JSON escapes are not "
        "decoded. A standalone finite number stays plain text; a non-finite number, or an integer too long "
        "to convert anywhere inside structured JSON, is missing_or_corrupt (body_redaction_failed). "
        "Structured JSON deeper than 64 containers or 4 nested JSON strings, and text nested more than 512 "
        "levels before its first syntax error, is withheld (redaction_depth_exceeded). "
        "Turns are every stored message of the conversation in persistence order, whether or not an event "
        "links it (round shown where an event links it), then any event-linked message id with no stored "
        "row as missing_or_corrupt (message_row_missing). "
        "A malformed conversation id is HTTP 400 (invalid_conversation_id); 404 means only a valid id "
        "that a completed lookup did not find. "
        "Bounded by raw-body bytes, whole serialized response bytes, SQL "
        "row count checked before materialization, SQLite busy timeout, and a concurrency semaphore.",
        "Fleet Comms SQLite store (read-only) and content-addressed body artifacts under blobs/sha256.",
        "Read live per request; no route cache (Cache-Control: no-store); GET never mutates storage.",
        ("fleet.html", "operators"),
        "Uses the shared local body-read access guard (loopback listener, direct loopback peer, exact Host "
        "and Origin, Sec-Fetch-Site in {same-origin, none}, no Forwarded or X-Forwarded-* headers). "
        "Body-free timelines stay on /api/runtime/acp/conversations/{conversation_id}.",
        "medium; redaction covers secrets and filesystem paths only, not hostnames or IP addresses",
        "keep as the loopback-only ACP transcript reader contract",
        locality="cluster_authoritative",
        mutates=False,
    ),
    RouteContract(
        "/api/runtime",
        "prefix",
        "http",
        "Agent runtime inventory, usage, ACPX shadow evidence, ACP conversation observability, default-model quota headroom, recent calls and cached transport health.",
        "Runtime config, usage JSONL, the fleet-comms ACP SQLite store, and the sanitized probe receipt.",
        "Logins uses one request-triggered background snapshot, a 600-second refresh interval and a 900-second display bound allowing probe and page timing. The ACP conversation list is served stale-while-revalidate (state_helpers.swr_route): the last value at once with its true age in X-Snapshot-Age-S, per limit, refreshed after 15 s. Other routes read live files/env/SQLite. ACPX is aggregate evidence only and never launches a probe; ACP transcripts use the exact transcript contract (loopback-only, no-store, secrets-and-paths redaction only); transport health carries receipt expiry.",
        ("index.html", "subscriptions.html", "fleet.html", "agents"),
        "Usage complements /api/state/routing-budget and cost endpoints.",
        "medium; transcript bodies are restricted to the local conversation reader with secrets-and-paths redaction only",
        "keep",
        locality="mixed",
    ),
    RouteContract(
        "/api/state/routing-budget",
        "exact",
        "http",
        "Per-agent soft-cap burn, routing recommendation, and Cursor Auto and API windows. "
        "Pool rows carry the unspent headroom verdict at weekly reset alongside the dispatcher's required and current burn. "
        "The Subscriptions page requests the per-account snapshot with ?include_subscriptions=true.",
        f"{_rel('config', 'agent_budgets.yaml')}, cost records, delegate in-flight state, process-local CodexBar, and the usage and plan-facts inputs shared with /api/runtime/subscriptions.",
        "15-second routing cache with background refresh of expired snapshots. On restart the default dispatch route can serve the saved snapshot at its original age while the first build runs, marked by X-Snapshot-Restored. Directory-entry changes request an immediate refresh. Checks for in-place task changes and lane error text run at most once per 5 seconds per snapshot while polled. Age, state and the 900-second source bound are exposed in snapshot headers. Subscription usage has its own background scheduler. HTTP ?fresh_codexbar=true starts a refresh and returns cache/LKG without waiting for a probe.",
        ("subscriptions.html", "model-stats.html", "agents"),
        "Overlaps runtime usage and cost summaries but adds routing recommendation.",
        "low",
        "keep canonical for routing guidance",
    ),
    RouteContract(
        "/api/state/pace/v1",
        "exact",
        "http",
        "Compact per-account weekly subscription pace, 5-hour session window, weekly burn vs weekly-reset affordable "
        "rate in pp/h, optional earlier operational target_at, signed weekly headroom in pp/h (headroom_pp_per_h), "
        "live in_flight workers and recent-burn worker equivalent (headroom_workers, recent_burn_pp_per_h, "
        "recent_avg_workers), spend_down mode and remaining plan credits_left (or unknown when unreadable/stale), "
        "projected end-of-week usage or early run-out time, status class, and sign-in state for "
        "every active subscription account.",
        "Stored Monitor subscription snapshots, host usage cache, plan facts, pool pace configuration, cached "
        "pool_burn_attribution 1h burn and worker overlap, cached delegate active-task counts, and cached account "
        "sign-in readings.",
        "Local-only (shared body-read guard), Cache-Control: no-store. Read from existing reader caches only "
        "without starting probes or collections; missing or stale values stay explicit null/unknown, never zero. "
        "Observation age, bound and state are exposed in snapshot headers.",
        ("index.html", "subscriptions.html", "operators", "agents"),
        "The brief and Budget use this shared account projection. The brief API also includes a pace section.",
        "low; stale or unmeasured readings stay unknown and never fabricate zeros",
        "keep as the compact per-account pace endpoint",
        response_schema_version="state-pace.v1",
    ),
    RouteContract(
        "/api/issues/streams",
        "exact",
        "http",
        "Issue-stream hygiene report (#4708): orphans without a stream epic, multi-homed, pending native links.",
        "batch_state/issue_stream_audit.json auditor cache plus a runtime-only refresh state sidecar; ?fresh=true schedules one detached worker and needs a caller the shared local guard accepts.",
        "Cache TTL 3600s with a 7-day stale fallback; every response reports privacy-safe scheduled/running/terminal refresh state.",
        ("agents", "issue hygiene", "orchestrators"),
        "Stream-epic membership of every open issue.",
        "low — nonblocking single-flight refresh records allowlisted failure state without raw errors",
        "keep best-effort",
    ),
    RouteContract(
        "/api/issues/upkeep",
        "exact",
        "http",
        "Daily issue-upkeep report (#2205): likely duplicates, already-fixed, no-stream-epic and stale open issues across the fleet, each row with its evidence.",
        "Newest batch_state/reports/issue-upkeep-<UTC date>.json written by lu_machinery.hygiene.issue_upkeep (last ExecStart of the daily issue-quality-report unit); carries private-repository issue text, so only a caller the shared local guard accepts may read it.",
        "Daily at 07:00 UTC; every response reports age_s and report_outdated (older than 26 hours). Never calls GitHub.",
        ("claude-cto", "issue hygiene"),
        "Adds per-issue evidence to /api/issues/streams (membership) and the counts-only issue-quality report.",
        "low — a missed timer run shows as report_outdated, a failed read as incomplete coverage codes",
        "keep canonical for issue triage",
    ),
    RouteContract(
        "/api/rules",
        "exact",
        "http",
        "Condensed agent rule set for cold start.",
        "Deployed rule/source markdown files.",
        "Hash/ETag semantics when telemetry footer is disabled; otherwise generated per request.",
        ("agents", "docs"),
        "Replaces direct rule-file reads at cold start.",
        "low",
        "keep cold-start source of truth",
    ),
    RouteContract(
        "/api/session/current",
        "exact",
        "http",
        "Agent-specific current session handoff.",
        "docs/session-state/current.md router and current.<agent>.md handoff files.",
        "Hash/ETag semantics when telemetry footer is disabled; generated per request otherwise.",
        ("agents", "docs"),
        "Replaces direct session-state file spelunking.",
        "low",
        "keep cold-start source of truth",
    ),
    RouteContract(
        "/api/orient",
        "exact",
        "http",
        "One-shot agent and dashboard orientation snapshot. The lean steering view shows red pools first, then amber, "
        "with projected allowance left at weekly reset, hours to reset and live workers per pool.",
        "Git, GitHub issues, pipeline state, runtime files, delegate state, broker, wiki, governance, health, and session hints.",
        "Per-section TTLs in main.py; ?fresh=true invalidates orient cache entries and needs a caller the shared local guard accepts.",
        ("orient.html", "index.html", "agents"),
        "Aggregates many other API sections.",
        "low/medium when upstream collectors degrade",
        "keep cold-start source of truth",
        locality="mixed",
        response_schema_version="orient.v2",
    ),
    RouteContract(
        "/api/monitor/brief/v1",
        "exact",
        "http",
        "Daily Monitor brief for the home page, Fleet and agents: needs your answer, every running, starting and queued task "
        "below the task that started it, 12-hour task outcomes with recorded failure and refusal codes, the last sign on GitHub of each recorded cloud agent, unproven owner orders and overdue standing steps, blocked work, server-ranked limits running "
        "out, 24h delivered work (merged PRs plus journal decisions/applied changes), machinery trouble (alerts, work "
        "failures, disk and untrusted readings), and zero-decision lead selection.",
        "Stored Monitor readings only: owner waits, owner orders, the workers snapshot of the dispatch task store with the stored title "
        "of each task's open issue, coordinators, pull requests, planning blockers, subscription/credit "
        "limits, milestones history, cached journal, alerts, telemetry work-health log, and cached disk census.",
        "Local-only (shared body-read guard), Cache-Control: no-store, registered before the static catch-all. Reads "
        "stored observations only without starting collections, calling HTTP routes or calling providers. Every section "
        "carries source, observation time, age, bound, state and reason; private repositories appear as counts only, and "
        "a task of theirs without its title.",
        ("index.html", "fleet.html", "operators", "agents"),
        "Public-safe daily brief sharing stored readers with /api/orient?view=steering without changing orient or steering.",
        "low; missing, stale or refused sources stay typed unknown and never hide healthy sections",
        "keep as the shared home-page and agent daily brief",
        locality="mixed",
        response_schema_version="monitor-brief.v1",
    ),
    RouteContract(
        "/api/knowledge",
        "prefix",
        "http",
        "ADR-011 bounded Project Research Registry discovery: task-scoped pointer "
        "manifest and per-record compact digest bodies.",
        "docs/references/research-registry.yaml + docs/references/research-digests/** "
        "via the P1 validator primitives (scripts/audit/check_research_registry.py).",
        "No route cache; per-request deterministic registry load. Strong ETags: a "
        "context-scoped ETag on /manifest and the P1 content_hash on /record/{id}. "
        "Registry-serving endpoints obey the research_registry kill switch; /find and "
        "consumption metadata remain ungated.",
        ("agents", "dispatch", "cold-start tooling"),
        "Pointer index for /api/state/manifest's research component; bodies never enter cold start.",
        "low; disabled or a failed load degrades to an empty/disabled projection",
        "keep as the research discovery surface",
    ),
    RouteContract(
        "/api/state/pages/v1",
        "exact",
        "http",
        "All content pages across workflow kinds declared in the content repository's plans/workflow/*.json files, "
        "sorted with missing required steps first and filterable by ?kind= and ?missing=.",
        "Stored page-life snapshot collected from content plans/workflow/*.json, content proof records, git commit "
        "history, local task records, and public telemetry review verdicts; never runs git or GitHub in the request.",
        "Local-only (shared body-read guard), Cache-Control: no-store. Served from the snapshot store in snapshot mode "
        "(180 s refresh, 420 s stale bound) with live wall-clock age and explicit warming/unavailable states.",
        ("pages.html", "operators", "agents"),
        "Lists missing workflow steps across lives, history lessons, A1 lessons, and any future curriculum kind.",
        "low; missing workflow files or stale snapshots stay explicitly marked",
        "keep as the page-life list read API",
        locality="mixed",
        response_schema_version="page-life-list.v1",
    ),
    RouteContract(
        "/api/state/page/v1/{kind}/{slug}",
        "exact",
        "http",
        "Ordered workflow life of one content page: each step's status (done, missing, does not count, next, or not "
        "yet), proof (file, commit, task, verdict), models, timestamps, points raised and dispositions, sources, "
        "recordings, tasks, and Monitor-only non-private prompts (private tutor text shown by name and fingerprint only).",
        "Stored page-life snapshot collected from content plans/workflow/*.json, content proof records, git commit "
        "history, local task records, and public telemetry review verdicts; never runs git or GitHub in the request.",
        "Local-only (shared body-read guard), Cache-Control: no-store. Served from the stored snapshot with live "
        "wall-clock age; returns 404 when the page is absent and 503 while warming.",
        ("pages.html", "operators", "agents"),
        "Single-page workflow trace answering how a page was made and what it still waits for.",
        "low; unproved steps stay missing, does not count, next, or not yet, and private tutor text is never exposed",
        "keep as the single-page workflow detail API",
        locality="mixed",
        response_schema_version="page-life-detail.v1",
    ),
    RouteContract(
        "/api/state/page-live/v1",
        "exact",
        "http",
        "Pages with workers, open pull requests, the checkout commit and the latest successful publication.",
        "Current public activity and the shared background GitHub reader for the page history.",
        "Local-only, no-store. Unreadable records return 503. GitHub has a separate time and state.",
        ("pages.html", "operators"),
        "Keeps activity visible between collections of the stored page list.",
        "low; no task identities, prompts or private activity",
        "keep beside the stored list",
        locality="mixed",
        response_schema_version="page-life-live.v1",
    ),
    RouteContract(
        "/api/state/page-live/v1/{kind}/{slug}",
        "exact",
        "http",
        "One content page as it is now: the public page and each version of it in an open pull request, with steps "
        "counted by the same rules, the time of the last change and of this look, and the state of each source.",
        "Content files, task records, public telemetry, the page's permanent record and Fleet Comms, collected for this "
        "page when one of them moved. Open pull requests come from a background GitHub read; the request never waits for it.",
        "Local-only (shared body-read guard), Cache-Control: no-store. ?known=<revision> answers without the page when "
        "nothing changed. GitHub is read every 30 s while somebody looks, with conditional requests and an hourly budget. "
        "Returns 404 when the page is absent and 503 when our files cannot be read.",
        ("pages.html", "operators", "agents"),
        "Shows a change of state within 10 s, and a change on GitHub within 60 s.",
        "low; a late or unreachable source is named with its age",
        "keep beside the stored detail, which covers every page",
        locality="mixed",
        response_schema_version="page-life-live.v1",
    ),
    RouteContract(
        "/api/state/page-requests/v1/{kind}/{slug}",
        "exact",
        "http",
        "GET lists requests for a page. POST asks the coordinator for work or withdraws a request.",
        "Fleet Comms messages and deliveries, checked against the stored page workflow.",
        "Local only, no-store. Live receipts without message text. No new work from a stale workflow.",
        ("pages.html", "operators"),
        "Supplements the stored page detail with requests between collections.",
        "high; unverified sender, bounded requests only, no approvals or execution",
        "keep separate from the cached workflow",
        locality="mixed",
        mutates=True,
        response_schema_version="page-requests.v1",
    ),
    RouteContract(
        "/api/state/seat/v1",
        "exact",
        "http",
        "Unified per-seat operational snapshot (#3584): account verdicts from pool_pace.account_verdict, unread "
        "Fleet Comms deliveries and waiting senders (body-free), running/queued/just-ended tasks of the seat, "
        "its open pull requests with what each waits for, pages with missing workflow steps, open owner questions, "
        "and load/memory/disk of both servers.",
        "Stored Monitor snapshots and bounded local/loopback readers only: subscriptions/pool_pace, read-only "
        "Fleet Comms authority store, fleet_workers_router, git_hygiene_router, page_life_router, journal_router, "
        "and telemetry_router server health (15 s TTL cache).",
        "Local-only (shared body-read guard), Cache-Control: no-store. Sub-second read; each section reports its "
        "own fresh/stale/partial/unknown state and isolates reader failures.",
        ("coordinators", "agents"),
        "Single sub-second call replacing separate CTO-cycle calls across pace, inbox, tasks, PRs, pages, owner "
        "waits, and server health.",
        "low; missing, unreadable, or stale sources stay explicitly marked per section",
        "keep as the unified per-seat operational read API",
        locality="mixed",
        response_schema_version="state-seat.v1",
    ),
    RouteContract(
        "/api/state/manifest",
        "exact",
        "http",
        "Tiny cold-start manifest with hashes and URLs.",
        "Rules/session hash helpers plus static endpoint metadata.",
        "Generated per request; rules/session hashes let agents skip unchanged payloads.",
        ("agents", "monitor client"),
        "Index for /api/rules, /api/session/current, /api/orient, and the comms inbox.",
        "low",
        "keep cold-start source of truth",
    ),
    RouteContract(
        "/api/milestones",
        "exact",
        "http",
        "Open milestone summaries, open issue progress, and a bounded 14-day UTC history key (per-repository daily "
        "issues closed and PRs merged counts plus up to three recent public merges) for every registered fleet repository.",
        "Fleet repository registry, conditional GitHub REST collection reads through the shared cache (open milestones, "
        "open milestone issues, and one bounded closed-issues read per repository for history), and the cached PR "
        "snapshot's privacy flag.",
        "Milestone snapshot refreshes single-flight every 300s while requested (healthy at most 420s old; true age "
        "includes collection time; expired data is marked stale). The history key uses its own cache entry refreshed at "
        "most hourly (3600s) or on UTC day rollover (stale after 5400s or across a UTC day change); day counts are "
        "covered only when paging finishes inside the page cap and deadline, closed-unmerged PRs are excluded, and "
        "reopened issues are a documented limitation.",
        ("projects.html", "index.html", "operators"),
        "Private repositories (by registry role/visibility or missing, expired, or non-public PR snapshot privacy "
        "evidence) fail closed and return aggregate counts only for milestones and history: titles, descriptions, "
        "dates, issue details, URLs, and recent merges are withheld.",
        "medium if a stale, partial, or uncovered collection is mistaken for complete live progress",
        "Keep as the projects and milestones progress and history reading. The opt-in view=monitor adds the ordered "
        "public project catalog even when pending, applies presentation visibility, and reports typed configuration errors. "
        "It also adds project_status (project-status.v1) for public projects with goal_status enabled. "
        "Goal, done, in progress, blocked, pace and KubeDojo's accepted lessons per track come from stored "
        "collections only, each reading with its state, reason, source, observation time and expiry.",
        response_schema_version="milestones.v1",
    ),
    RouteContract(
        "/api/journal",
        "exact",
        "http",
        "Loopback-only project journal: newest-first operator-facing decisions, merges, and operational events per project.",
        "Read-only subprocess seam to the driver-state CLI configured by LU_DRIVER_STATE_CLI (`journal list --json`); never imports control_plane_pg.",
        "Bounded 15 s cache of available responses for bucketed offset-0 queries (keyed by CLI metadata stamp and filter tuple, Cache-Control: no-store, age in X-Snapshot-Age-S); arbitrary RFC3339 since, after_id, or non-zero offset reads live with bounded timeout. Unavailable CLI, DB, or invalid CLI payload is never cached and returns typed availability with entries [] and total null.",
        ("journal.html", "projects.html", "operators"),
        "Complements Fleet Comms deliveries and driver-state handoffs with an append-only plain-English project log.",
        "low; uses the shared local body-read guard (loopback listener and peer, exact Host/Origin, Sec-Fetch-Site in {same-origin, none}, no Forwarded/X-Forwarded-* headers), read-only, no-store",
        "Keep as the local journal read contract. The opt-in view=monitor accepts configured project keys and "
        "projects public entries and labels. The paging cursor stays usable when a visible total is unavailable.",
        locality="cluster_authoritative",
        mutates=False,
        response_schema_version="journal.v1",
    ),
    RouteContract(
        "/api/news",
        "exact",
        "http",
        "Loopback-only project news and security advisories: newest-first deduplicated events filtered by project, topic, urgency, and time.",
        "Read-only subprocess seam to the news-store CLI configured by LU_NEWS_STORE_CLI (`list --json`).",
        "Read per request (Cache-Control: no-store). Unavailable CLI, DB, or invalid payload returns typed availability with entries [] and total null.",
        ("news.html", "operators"),
        "Dedicated read API for external security advisories and project news beside /api/journal.",
        "low; uses the shared local body-read guard, read-only, strips control characters, validates HTTP(S) URLs, and tags every item as untrusted external data",
        "Keep as the local news and advisory read contract. The opt-in view=monitor withholds items referencing private, hidden, or unconfirmed projects.",
        locality="cluster_authoritative",
        mutates=False,
        response_schema_version="news.v1",
    ),
    RouteContract(
        "/api/cto/retros",
        "prefix",
        "http",
        "Weekly CTO retros, newest first, with their documents and each decision's delivery status: GET "
        "/api/cto/retros lists every retro with a count by status; GET /api/cto/retros/{YYYY-MM-DD} adds the "
        "decisions table.",
        "Read-only files in the private infra checkout (docs/cto/retros/<date>/, decisions.yaml schema "
        "retro-decisions.v1 or v2), resolved like the Monitor's other private-infra reads (resolve_work_private_root).",
        "Read per request (Cache-Control: no-store). A missing, unreadable or invalid decisions.yaml reads as "
        "unavailable with a typed reason, never as empty or done; a date that is not YYYY-MM-DD is refused with 422.",
        ("retros.html", "claude-cto", "operators"),
        "The retro record itself; the journal and milestones pages show other delivery views.",
        "low; uses the shared local body-read guard, read-only, never returns host paths, and redacts OPSEC scanner "
        "findings in free text",
        "keep as the retro decision delivery reading",
        response_schema_version="cto-retros.v1",
    ),
    RouteContract(
        "/api/state/owner-waits/v1",
        "exact",
        "http",
        "Loopback-only feed of decisions and actions waiting on the owner: open owner_wait items on every lane, "
        "oldest first, with lane, summary, since and blocked items.",
        "Read-only subprocess seam to the driver-state CLI configured by LU_DRIVER_STATE_CLI "
        "(`owner-wait list --json`); never imports control_plane_pg.",
        "Bounded 15 s cache of available responses (keyed by CLI metadata stamp with single-flight coalescing, "
        "Cache-Control: no-store, age in X-Snapshot-Age-S). as_of is the unchanged source observation time. "
        "Monitor ages as_of against HTTP Date and applies X-Snapshot-Stale-After-S independently to source and "
        "snapshot ages. Unavailable CLI, DB, "
        "or invalid CLI payload is never cached and returns typed availability with items [] and total null, never an empty feed.",
        ("machinery.js", "operators"),
        "Oldest decision and full list on Monitor home, compact section on other Monitor pages, via one shared refresh. "
        "Only a fresh complete empty reading says no waits; other states keep the last confirmed waits.",
        "low; uses the shared local body-read guard (403 is shown as not permitted), read-only, no-store. The "
        "projection is allowlisted: summaries are checked at write time, private-repository refs become a count. "
        "The opt-in view=monitor associates only confirmed public blocked references with selected project sources.",
        "keep as the owner-wait read contract",
        locality="cluster_authoritative",
        mutates=False,
        response_schema_version="owner_waits.v1",
    ),
    RouteContract(
        "/api/state/prompts/v1",
        "exact",
        "http",
        "What each regular prompt did, what it brought and cost, when it runs next with which model, and what waits for the owner.",
        "batch_state/regular-prompts/calendar.json joined with batch_state/page-history/prompt/*.json, the task records of runs that "
        "are not in the history yet, and the owner-wait reading.",
        "Read from the files per request, kept for 30 seconds (Cache-Control: no-store); as_of is the time of the reading. 503 "
        "calendar_* with Retry-After when there is no usable calendar. Unreadable runs or waits are marked and never read as none.",
        ("prompts.html", "operators", "coordinator"),
        "The page history of content pages is another view of the same store; owner-waits lists the decisions of every lane.",
        "low; loopback body-read guard, read-only, no task names, servers, accounts or private projects; free text is cleaned",
        "keep as the reading of the regular prompts",
        locality="cluster_authoritative",
        mutates=False,
        response_schema_version="regular-prompts.v1",
    ),
    RouteContract(
        "/api/state/owner-orders/v1",
        "exact",
        "http",
        "Loopback-only feed of unproven owner orders, actionable decisions, and overdue standing steps: counts by kind "
        "and age, transparent reduction buckets, reconciled stored issue state (open, closed_without_evidence, missing, "
        "unverified), red flags, and top-10 ranked items.",
        "Read-only subprocess seam to the driver-state CLI configured by LU_DRIVER_STATE_CLI "
        "(`owner-orders list --json`) plus stored planning issues for issue-state reconciliation; never imports "
        "control_plane_pg or calls GitHub live.",
        "Bounded 15 s cache of available responses (keyed by CLI metadata stamp with single-flight coalescing, "
        "Cache-Control: no-store, age in X-Snapshot-Age-S). Unavailable CLI, DB, or invalid payload is never cached "
        "and returns typed availability with items [] and total_unproven null.",
        ("index.html", "operators", "agents"),
        "Shows the same count and at-most-10 list on the Monitor home page as the twice-daily Fleet Comms digest.",
        "low; uses the shared local body-read guard, read-only, no-store, strips quoted owner speech and OPSEC scanner "
        "findings, and projects private repository refs as counts only.",
        "keep as the owner-orders read contract",
        locality="cluster_authoritative",
        mutates=False,
        response_schema_version="owner_orders.v1",
    ),
    RouteContract(
        "/api/fleet/model-stats",
        "exact",
        "http",
        "Per concrete model id, effective effort, role (write, review) and task class over a 24h, 7d, 30d, 90d or "
        "all window (view=full keeps by_class, tokens and weeks; view=page omits them and keeps model/effort totals "
        "plus charts): tasks, terminal status mix, landed tasks, median and p90 wall time, tokens, strict "
        "wall_hours_per_landed (null when any duration is missing) and wall_hours_observed (recorded hours per landed "
        "task when at most 1% or 1 of 10+ tasks is untimed), review verdicts and blocking findings of parsed reviews "
        "of record, reviewer levels, author-side review rounds, first-round approval per author, first reviewer and "
        "review class, what followed a blocked first round, routed catalog models idle in the window, cluster-grouped "
        "weekly allowance spent per landed task and ISO-week counts, each with its sample size (#581). Both views "
        "include token use and waste. view=tokens returns just that report and its window, without reply text or "
        "task ids. The report has normalized token totals, usage coverage, tokens per observed merged PR, work "
        "and waste breakdowns, cache hit ratios and five highest-volume runs. A failed run is waste only when its work "
        "was lost (lost_by_cause); one that cannot be decided is work type undecided. Unsupported attributions are null. "
        "The per-merge denominator needs readable mainline history for every registered repository. "
        "/metrics exports "
        "selected gauges from a public-scope snapshot (confirmed-public rows and public-repository merges only) "
        "for 7d, 30d, 90d, all and ISO weeks (omitting 24h, observed "
        "wall hours and chart series). Token gauges cover 24h and 7d: lu_tokens_fresh_input, lu_tokens_cached_input, "
        "lu_tokens_output and lu_tokens_per_merged_pr by model and work type, lu_tokens_waste by model and waste "
        "class, and lu_token_data_age_seconds. Figures without readings emit no sample. Comparisons list the "
        "observed effort levels. The unknown effort group is "
        "reported separately and excluded from model totals.",
        "The durable model-stats summary rows under batch_state/model-stats/, written at settlement and "
        "backfilled from hot and archived task records, plus whole-line X-Agent trailers on each registered "
        "repository's local origin/main (never fetched), the merged delivery each task recorded, and exact-head "
        "review verdict publications.",
        "One single-flight snapshot of all five windows, refreshed every 300s while the route or /metrics is read; "
        "healthy data at most 420s old; a request with no snapshot waits up to 15s for that collect, then answers "
        "pending with Retry-After 1, or 503 unavailable if the collect fails.",
        ("model-stats.html", "fleet.html", "operators"),
        "Joins the agent-runtime usage log (ACP runs only) and /api/fleet/workers/v1 (live workers); "
        "agent success counts runs without landing or rounds.",
        "medium if a low-sample rate or a confounded comparison is read as a routing verdict",
        "keep as the model value reading; routing stays a CTO decision",
        response_schema_version="model-stats.v2",
    ),
    RouteContract(
        "/api/fleet/model-stats/planning",
        "exact",
        "http",
        "Open-issue blocker ranking, ready cards with non-overlapping write paths, and pool allowance at next reset.",
        "Registered GitHub issue inventories and dependency states, the internal active delegate snapshot, "
        "the existing Prometheus pool series and cached subscription meters, and settled task allowance readings.",
        "Issue snapshots refresh on demand every 300 seconds and are stale after 420 seconds. "
        "The live-worker snapshot must be at most 10 seconds old to show ready-now entries. "
        "Meter reads refresh every 30 seconds. Unmeasured forecasts are unknown.",
        ("projects.html", "index.html", "model-stats.html", "operators"),
        "Private issue identities, issue text and worker paths stay internal. Private blockers have anonymous ranks. "
        "Ready-now requires an explicit path list in the card's scope. Files may use an extension and directories "
        "may use a trailing slash. The ./ prefix explicitly marks a repository-relative path.",
        "medium if incomplete inputs are mistaken for complete planning data",
        "Keep as a read-only planning view. The opt-in view=monitor keeps global coverage and demand, withholds hidden "
        "repository references, and annotates exact public references for projects selecting planning.",
        response_schema_version="model-planning.v1",
    ),
    RouteContract(
        "/api/git/pull-requests",
        "exact",
        "http",
        "Open pull requests and project status for every repository in the fleet registry: number, draft, age, CI rollup, cross-family review status and merge-queue position, plus per project the default-branch CI result, the lu-machinery version in the uv.lock at the default branch head (self for machinery; unknown when the lock is missing, cut short, malformed or has no single lu-machinery entry), and the count of live workers.",
        "One GitHub GraphQL read through the shared GitHub client over every registry repository, and the local live-worker snapshot for the worker counts.",
        "Startup warmup and a shared 120-second cache kept warm by a periodic 120-second background refresh (plus on-demand refresh if expired). The 210-second display bound allows two 30-second page cycles plus collection/HTTP margin without extra GitHub reads. Age, bound and state are exposed in snapshot headers. A failed read is unknown, never an empty list: an unreadable project stays listed with status unknown, a reason and unknown_since (the first consecutive failed reading since this Monitor started), and one unreadable project never hides the others.",
        ("index.html", "pull-requests.html", "projects.html", "fleet.html", "operators"),
        "A private repository returns counts and states only: PR numbers, links and creation times, titles, branch names and the lu-machinery pin are withheld.",
        "medium if a two-minute-old queue position is read as live",
        "Keep as the pull-requests and overview merge-queue reading. The opt-in view=monitor uses configured public "
        "labels and omits hidden repository groups, including empty groups.",
    ),
    RouteContract(
        "/api/git",
        "prefix",
        "http",
        "Git cleanup dry-run and open pull-request reporting.",
        "Local git branches, worktrees, and batch_state task metadata.",
        "/api/git/cleanup is served stale-while-revalidate (state_helpers.swr_route): the last value at once with its true age in X-Snapshot-Age-S, refreshed after 60 s (computed_at names the report time) and reusing git cherry answers for unchanged branch and main tips. The Monitor refreshes ?repo=<key> reports in the background after 120 s and caches their GitHub reads for 15 minutes. The scrape exports counts from the stored reports without a new read.",
        ("agents", "docs"),
        "Complements /api/worktrees.",
        "low/medium",
        "keep read-only cleanup planning",
    ),
    RouteContract(
        "/api/telemetry",
        "prefix",
        "http",
        "Tool-timing ingest and readback, and the caller-scoped telemetry queries under /api/telemetry/v1 (tasks, trace, errors, triggers, tests, deploy-check, capacity, servers, process-report). Module-build token routes are product routes under the same prefix.",
        "Telemetry SQLite state used by Monitor instrumentation and module-build PR reporting; the telemetry-event.v2 log under batch_state/telemetry/events/{public,private}/ read through lu_machinery.telemetry.query.",
        "No route cache; POST records tool timings and GET reads them. /api/telemetry/v1 reads the bounded event log live per request (Cache-Control: no-store).",
        ("telemetry.html", "agents", "runtime tooling"),
        "Complements optional telemetry footer, runtime usage logs, analytics cost summaries, and #6106 legacy comms retirement evidence. /api/telemetry/v1 shares its reader with the telemetry query CLI.",
        "low; /api/telemetry/v1 reads the private scope and surfaces host Grafana link settings only for a request passing the shared local body-read guard, every other caller sees confirmed-public events only and a uniform not_found for private, unclassified or unknown ids",
        "keep",
    ),
    RouteContract(
        "/api/health",
        "exact",
        "http",
        "API process health, uptime, resilience counters, machinery_version (installed lu-machinery release, or null), and loopback instance identity (opaque host id, checkout_sha/git_sha alias, serving_sha, serving_mode).",
        "API process state, LIVE_REPO_ROOT git HEAD, PROJECT_ROOT release layout, and resilience middleware counters.",
        "Generated per request with no response cache; checkout_sha caches git rev-parse HEAD by exact git HEAD/ref/packed-refs stat stamps.",
        ("health checks", "tests", "agents"),
        "Related to /api/orient.health.",
        "low",
        "keep",
        locality="host_affine",
    ),
    RouteContract(
        "/api/cluster/readiness",
        "exact",
        "http",
        "Cluster readiness: reports storage-seam authority and ability to open authority stores for cluster-authoritative reads without claiming multi-host HA.",
        f"{_rel('control_plane', 'storage.py')} authority resolution and authority store connectivity.",
        "Evaluated per request; no cache.",
        ("agents", "orchestrators", "monitor client", "tests"),
        "Complements host-affine /api/health; distinct cluster-authoritative readiness contract.",
        "low",
        "keep as canonical cluster readiness endpoint",
        locality="cluster_authoritative",
    ),
    RouteContract(
        "/api/occupancy",
        "exact",
        "http",
        "Opaque host occupancy: load fields, sanitized occupants {kind, agent, task_id, epic, optional instance_id}, burn_state in {active, idle, unknown}, top-level attention items empty_host_underused:<host_id> and empty_host_unknown_capacity:<host_id>; burn_sources has exactly atlas_job, driver, foundry and service, each with state in {active, clear, unknown} and non-negative observation_age_s. Default glance always includes host-teacher and mac-operator; host-job is a retired batch-host role and never appears, even if a MONITOR_OCCUPANCY_HOST_IDS mapping still points a canonical alias at it; empty-map Linux API fills host-teacher in-process.",
        "In-process atlas-jobs load cache plus local atlas-jobs registry, local session-stream driver leases and optional occupancy markers; host keys from MONITOR_OCCUPANCY_HOST_IDS (or empty-map API self-fill).",
        "Stale-while-revalidate via the existing HOST_LOAD_FRESH_S and HOST_LOAD_MAX_STALE_S load-cache constants; local marker TTL is DEFAULT_MARKER_TTL_S (15 minutes); never probes SSH on the request path.",
        ("operators", "dispatch", "tests", "qa-engineer", "grok-bot"),
        "Reuses GET /api/atlas-jobs/load cache; does not add a second probe board.",
        "low",
        "keep",
        mutates=False,
    ),
    RouteContract(
        "/api/fleet/projects/v1",
        "exact",
        "http",
        "Per opaque host: primary checkout vs origin/main, worktree count, service serving SHA drift (fresh|stale|unknown), and attention items.",
        "In-process live collection on the API host plus loopback-pushed TTL reports from remote reporters keyed by MONITOR_OCCUPANCY_HOST_IDS and mac-operator.",
        "Remote reports expire after 15 minutes without a heartbeat; origin_main_age_s > 3600 degrades drift to unknown; API host is always fresh in-process.",
        ("operators", "dispatch", "tests"),
        "Complements GET /api/occupancy; does not probe SSH on the request path.",
        "low",
        "keep",
        locality="mixed",
        mutates=False,
    ),
    RouteContract(
        "/api/fleet/projects/v1/report",
        "exact",
        "http",
        "Loopback-only ingest for sanitized per-host project-state documents from remote reporters; schema v2 adds required workers block semantics (missing workers => unreported, [] => verified zero) and optional allowlisted lane_usage weekly rows {lane, window, used_pct, resets_at}, and an optional running_work block with the running and waiting tasks of the reporter's own store, which only the local-only brief shows.",
        "In-process TTL store keyed by opaque host_id; reporter must be allowlisted via MONITOR_OCCUPANCY_HOST_IDS or mac-operator.",
        "Upsert immediately when collected_at is newer than the stored report; 409 stale_report when older or equal; collected_at bounds return 400; row expires after 15 minutes without a report.",
        ("operators", "dispatch", "tests"),
        "Push complement to GET /api/fleet/projects/v1 and GET /api/fleet/workers/v1; API host self-reports in-process without POST.",
        "low with loopback-only mutation and a short TTL",
        "keep",
        mutates=True,
    ),
    RouteContract(
        "/api/fleet/workers/v1",
        "exact",
        "http",
        "Per opaque host AI worker map: one row per source identity (driver, delegate, job, marker, project_state), host freshness plus its own report age_s, workers_status reported|unreported, unattributed host bucket for hostless leases, related links only with proof. Every configured placement server, and any server a live placed run recorded, is a host with its placed delegate runs (added to its own reported rows); unreadable placement settings add attention placement_settings_unreadable and a server name that is not a publishable opaque ID (or is reserved: local, unattributed, unknown, main) adds placement_server_not_opaque (its runs stay in unmapped_workers), in every host projection.",
        "Cache-only adapters: session-stream leases, local batch_state delegate tasks (placed runs under their placement server), placement settings, atlas-job registry, occupancy markers, and pushed project-state workers; never calls occupancy load refresh or SSH probes.",
        "Context-owned snapshot warmed during startup; one background writer waits 5 seconds between collections. A read that wakes it after two unread minutes waits at most 0.5 s for that collection. X-Snapshot-Age-S includes collection time and grows after refresh failures. Before the first successful collection: 503, unknown age, Retry-After 2. Requests retain the last good snapshot. Fresh hosts count toward counts.live; expired project-state reports yield freshness unknown and workers unreported; stale upstream does not synthesize worker rows.",
        ("operators", "dispatch", "tests"),
        "Complements GET /api/occupancy burn board without merging identities across sources.",
        "low",
        "keep",
        locality="mixed",
        mutates=False,
    ),
    RouteContract(
        "/api/releases/v1",
        "prefix",
        "http",
        "List machinery releases and read the pipeline for a release version.",
        "GitHub releases and pull requests, review-contract canary receipts, rehearsal receipt metrics, and the installed distribution.",
        "Reads on request. Missing or unreadable stage evidence appears as unknown.",
        ("releases.html", "operators", "agents"),
        "Release progress in Monitor without access to release logs.",
        "low; private PR links and raw receipts stay out of responses",
        "keep",
    ),
    RouteContract(
        "/favicon.ico",
        "exact",
        "http",
        "Browser icon probe: 204 with no body, because every Monitor page declares its own inline icon.",
        "None; a constant empty response.",
        "Static; generated per request, no cache.",
        ("humans",),
        "Pages carry <link rel=\"icon\" href=\"data:,\">; this only quiets direct /favicon.ico requests.",
        "low",
        "keep",
    ),
    RouteContract(
        "/api",
        "exact",
        "http",
        "API root: every active route grouped by purpose, so agents look a URL up instead of guessing (#3017).",
        "The app's own OpenAPI schema; deprecated operations are left out.",
        "Built once per app from its fixed routes; never stale while the process runs.",
        ("agents", "humans"),
        "A compact view of /openapi.json; /docs stays the interactive explorer.",
        "low; generated, never hand-written",
        "keep generated from the live routes",
        response_schema_version="api-index.v1",
    ),
    RouteContract(
        "/",
        "exact",
        "http",
        "Dashboard root static page.",
        "The declared product home, otherwise the machinery dashboard index.html.",
        "Static FileResponse; page fetches live API data client-side.",
        ("humans",),
        "Catch-all static route also serves other dashboard files.",
        "low",
        "keep",
    ),
    RouteContract(
        "/{path:path}",
        "exact",
        "http",
        "Static dashboard file serving catch-all.",
        "lu_machinery/api/dashboards/ (the machinery home at /machinery, and at / when the product declares no home), then the files the product entry declares (scripts/project_api/static/).",
        "Static files; machinery pages are served with the shared navigation rendered in; dashboard freshness comes from client-side API calls.",
        ("humans",),
        "Can hide missing page contracts unless dashboard files are scanned separately.",
        "medium",
        "keep; require explicit page contracts for the machinery pages and the product's declared pages",
    ),
)


NAV_GROUPS: tuple[tuple[str, str, str], ...] = (
    ("brief", "Brief", "index.html"),
    ("projects", "Projects", "projects.html"),
    ("budget", "Budget", "subscriptions.html"),
    ("health", "Health", "telemetry.html"),
)

PAGE_CONTRACTS: tuple[PageContract, ...] = (
    PageContract(
        "index.html",
        "/machinery",
        "Daily Monitor brief: needs your answer, the agents working now, the tasks that finished and failed, blocked work, limits running out, 24h delivered work, one-line "
        "machinery trouble and one-line area-owner counts linking to /fleet#owners above folded Alerts, Disk, Tools and Repository main CI / live workers detail "
        "tables.",
        "GET /api/monitor/brief/v1, /api/state/pace/v1 and /api/ai-accounts/v1 for the account table, "
        "and GET /api/journal?since=24h&limit=100&view=monitor after first paint, plus "
        "on-demand folded detail reads from GET /api/ops/v1/alerts, "
        "/api/ops/v1/disk and /api/ops/v1/tool-readiness when opened or reporting a problem.",
        "HTTP reads every 30 seconds; a local one-second monotonic clock advances every reading's age and turns expired "
        "readings stale without reload while preserving focus, selection, scroll and opened disclosures.",
        ("humans", "operators"),
        "The daily brief home; full capacity, worker and pull-request tables live on /subscriptions, /fleet and /pull-requests.",
        "medium if a stale reading is read as current",
        "keep as the machinery overview home",
        label="Brief",
        nav_group="brief",
    ),
    PageContract(
        "projects.html",
        "/projects",
        "Projects: first one Top blockers list across all projects (most blocked work first, then oldest, with project "
        "and issue age), then one card per visible fleet project with open goals, native done/total progress bars, "
        "overdue and blocked work first, stale-data warnings, a 14-day completed UTC activity strip (issues closed and "
        "PRs merged in CSS bars with accessible daily counts), up to three recent public merges, and planning details below; "
        "each opted-in public project starts with its current goal, done, in progress, blocked and pace; "
        "private repositories show counts only.",
        "GET /api/milestones and GET /api/fleet/model-stats/planning with view=monitor. A selected project requests "
        "GET /api/journal or GET /api/git/pull-requests with view=monitor when configured for those sources.",
        "HTTP reads every 30 seconds against the 300-second shared GitHub milestones cache (420-second display bound), "
        "its hourly / UTC-day-rollover history cache (5400-second bound), and the 300-second planning issue snapshot "
        "(420-second bound); stale, partial, or uncovered readings are marked explicitly and never shown as zero.",
        ("humans", "operators"),
        "Primary mobile-friendly Projects page; /milestones redirects 308 permanently to /projects.",
        "medium if a stale, partial, or uncovered reading is mistaken for current progress or complete activity",
        "keep as the primary projects and goal progress page",
        label="Projects",
        nav_group="projects",
    ),
    PageContract(
        "subscriptions.html",
        "/subscriptions",
        "Budget: attention-first two-line account rows (signed out, runs out, unknown, lasts) with run-out and refill times; "
        "tapping an account opens its weekly and 5-hour windows, credit, plan and sign-in, while desktop shows all columns in one grid. "
        "Closed lists below show prepaid API credits with figure ages, pool usage, daily voice limits, computer reports and Cursor details.",
        "GET /api/state/pace/v1 and /api/ai-accounts/v1 for accounts and prepaid API credits. "
        "GET /api/state/routing-budget?include_subscriptions=true and /api/runtime/logins for pool usage, details and header chips. "
        "GET /api/fleet/seats?view=own-computers for computer-reported tokens. "
        "GET /api/provider-limits/v1 for daily voice limits.",
        "HTTP reads every 30 seconds with a local one-second age clock; stale, lower-bound or unverified readings stay unknown with their reason.",
        ("humans", "operators"),
        "Primary budget view; carries prepaid API credits in a closed list alongside /ai-accounts until /ai-accounts is retired.",
        "medium if a stale reading is read as current",
        "keep",
        label="Budget",
        nav_group="budget",
    ),
    PageContract(
        "ai-accounts.html",
        "/ai-accounts",
        "AI Accounts: prepaid API credits, optional Gemini project usage, and the source and live-ticking age of each figure, with a link to Subscriptions for subscription quotas.",
        "GET /api/ai-accounts/v1.",
        "Fetches on load and on request; local clock advances each figure's observation age while open.",
        ("humans", "operators"),
        "Prepaid credits companion to /subscriptions; duplicate subscription quota table removed.",
        "medium if a reader overlooks the age of provider or estimated figures",
        "use for fleet prepaid credit checks",
        label="AI Accounts",
        nav_group="budget",
    ),
    PageContract(
        "fleet.html",
        "/fleet",
        "Fleet: area owners first (plain area names, current owner and model, time window, state, Needs attention banner, "
        "live workers, landed today, needs, next, folded resting areas, and on-demand per-area ownership ledger), then "
        "agents at work (plain-English role, project, model, account, running time, optional open-PR title "
        "and status, and server reporting distinguishing fresh, stale, and missing Infra reports), then "
        "12-hour task outcomes from the local brief, owner-computer reports, external coordinators and the cloud sessions our tools started; "
        "folded keep/close decisions, Fleet Comms counters, seats, a link to "
        "/model-stats#token-use, legacy delivery-filter forwarding to /comms, and an on-demand loopback-only reader "
        "for ACP discussions with best-effort secrets-and-paths redaction.",
        "GET /api/session-streams/v1/coordinators (and on-demand /api/session-streams/v1/coordinators/{id} for the area ledger), "
        "/api/fleet/workers/v1, /api/delegate/active, /api/monitor/brief/v1, /api/delegate/recent, /api/comms/v1/metrics, /api/fleet/seats, "
        "/api/fleet/seats?view=own-computers, optional /api/git/pull-requests, "
        "and on-demand /api/fleet/acp/conversations and /api/runtime/acp/conversations/{conversation_id}/transcript.",
        "HTTP reads every 30 seconds for live panels. Load and polling make zero transcript requests. "
        "Opening Discussions loads the ACP list, and selecting a conversation opens its transcript using no-store "
        "and textContent rendering.",
        ("humans", "operators"),
        "Combines live agent dispatch activity, seats, Fleet Comms metrics, seven-day tokens, and on-demand ACP "
        "transcript reading; delivery browsing and message reading live on /comms.",
        "medium if a stale reading is read as current; transcript redaction covers secrets and filesystem paths only",
        "keep",
        label="Fleet",
        nav_group="health",
    ),
    PageContract(
        "comms.html",
        "/comms",
        "Comms: unresolved dead-lettered deliveries and jobs first (windowed by event with separate delivery/job counts, "
        "excluded cleanup listed apart, event-set-pinned paging, and next actor), queued/in-progress counts, and a "
        "filtered Fleet Comms delivery list beside an on-demand loopback-only message body and paged thread reader "
        "with best-effort secrets-and-paths redaction and responsive phone list/reader navigation.",
        "GET /api/comms/v1/metrics, /api/comms/v1/dead-letters, /api/fleet/seats, /api/fleet/deliveries, "
        "and on-demand /api/fleet/messages/{message_id}/body and /api/fleet/messages/{message_id}/thread.",
        "HTTP reads every 30 seconds for unresolved metrics/dead letters, seat roster, and filtered delivery list. "
        "Load and polling make zero body or thread requests. Selecting a message loads its body and paged thread "
        "metadata on demand using no-store and textContent rendering.",
        ("humans", "operators"),
        "Dedicated unresolved-delivery triage, delivery list, and message reader split out of Fleet; Fleet keeps live "
        "workers, recently finished dispatches, folded seats/metrics, and ACP discussions.",
        "medium if a stale delivery list is read as live; body redaction covers secrets and filesystem paths only",
        "keep",
        label="Comms",
        nav_group="health",
    ),
    PageContract(
        "pull-requests.html",
        "/pull-requests",
        "Pull requests and merge queue: open PRs for every fleet registry repository with draft/ready state, CI rollup, cross-family review status, queue position and age; an unreadable repository says unknown since its first failed reading.",
        "GET /api/git/pull-requests.",
        "HTTP reads every 30 seconds against the 120-second shared GitHub GraphQL cache (210-second display bound).",
        ("humans", "operators"),
        "Full per-repository tables backing the Overview merge queue summary.",
        "medium if a two-minute-old queue position is read as live",
        "keep",
        label="Pull requests",
        nav_group="projects",
    ),
    PageContract(
        "pages.html",
        "/pages",
        "How each page was made: every lesson, life and history lesson with its planned steps beside what really happened, "
        "the difference, the proof and what comes next. Pages that wait for something come first; ?page={kind}/{slug} is "
        "the address of one page, ?view=steps lists the steps and ?view=plan compares the plan, the files and the public site.",
        "GET /api/state/pages/v1, GET /api/state/page-live/v1/{kind}/{slug} and GET /api/state/page/v1/{kind}/{slug}. "
        "GET and POST /api/state/page-requests/v1/{kind}/{slug}.",
        "The list asks again when its answer is older than the 180-second collection (420-second stale bound). An open "
        "page asks every 5 seconds while it is visible, and names a late source with its age; a failed call keeps "
        "the last answer and says so, and an unknown value shows its reason.",
        ("humans", "operators"),
        "Shows requests alongside the proof of work. Only the coordinator can start work.",
        "high; confirmed clicks send bounded, unverified requests",
        "keep",
        label="Page history",
        nav_group="projects",
    ),
    PageContract(
        "prompts.html",
        "/prompts",
        "The regular prompts for the owner: one sentence on top, what waits for a word, then one line for each prompt with its "
        "result and next date; a tap opens the rest.",
        "GET /api/state/prompts/v1. The same template is written as one file with its data for a phone "
        "(lu_machinery.regular_prompts export-page).",
        "Reads on load and with the shared refresh; the age stands on top and is marked after 10 minutes.",
        ("humans", "operators", "coordinator"),
        "Milestones and journal show delivery; this page shows only the prompts of the calendar.",
        "low; read-only, says what could not be read",
        "keep",
        label="Regular prompts",
        nav_group="projects",
    ),
    PageContract(
        "routing.html",
        "/routing",
        "Routing: a flow picture of the four routing stages (who picks the model, which account pays, admission, what "
        "ran) with the last 24 hours' counts, and one row per recent dispatch and review seat with safe work "
        "description or 'Work description unavailable', what was asked, what was chosen, by whom where the record proves it, and why.",
        "GET /api/runtime/routing.",
        "HTTP reads every 30 seconds; keeps the last good reading with its true age while a newer scan runs up to the "
        "90-second bound, then says unknown; a store fault says unknown at once.",
        ("humans", "operators"),
        "Shows routing decisions; the Subscriptions page keeps the full per-account usage and Fleet the live worker list.",
        "medium if a review row's model is read as the resolver's pick",
        "keep",
        label="Routing",
        nav_group="budget",
    ),
    PageContract(
        "model-stats.html",
        "/model-stats",
        "Model quality, work categories, waste and speed: code/review/content quality scorecards, work-category "
        "distribution, best-value frontier, per-class job ranking, status mix, weekly trends, reviewer strictness "
        "and accuracy, wall-time distributions, collapsible write/review/author/risk/allowance tables, and token use "
        "and waste with coverage and provider mapping.",
        "GET /api/fleet/model-stats?window=24h|7d|30d|90d|all&view=page and view=samples.",
        "HTTP read on load and on window change; the model-stats snapshot is at most 420 seconds old and its age is "
        "shown.",
        ("humans", "operators"),
        "Reads /api/fleet/model-stats (view=page and view=samples); live subscription pool pacing belongs on "
        "/subscriptions and the machinery home.",
        "medium if a low-sample rate is read as a verdict",
        "keep",
        label="Model statistics",
        nav_group="budget",
    ),
    PageContract(
        "journal.html",
        "/journal",
        "Journal: newest-first per-project log of decisions, landed changes, and operational events, with filters, paging, and since-you-last-looked markers.",
        "GET /api/journal.",
        "HTTP reads every 30 seconds (Cache-Control: no-store); auto-refresh never advances the local last-seen marker. Unavailable CLI or DB shows a clear message, never an empty log.",
        ("humans", "operators"),
        "Dedicated area page for the append-only project journal.",
        "low; loopback-only API, read-only display with plain-text bodies",
        "keep",
        label="Journal",
        nav_group="brief",
    ),
    PageContract(
        "news.html",
        "/news",
        "News: newest-first security advisories and project news, one row per event, with project, topic, urgency, and time filters.",
        "GET /api/news.",
        "HTTP reads on load and every 30 seconds (Cache-Control: no-store). Unavailable store shows a clear message, never an empty feed.",
        ("humans", "operators"),
        "Dedicated area page for external advisories and project news beside Journal.",
        "low; loopback-only API, read-only escaped plain-text rendering with explicit untrusted external data markers",
        "keep",
        label="News",
        nav_group="brief",
    ),
    PageContract(
        "retros.html",
        "/retros",
        "Retros: each weekly CTO retro with its documents, a count of its decisions by status, and the decisions "
        "table (change, repository, milestone, issues, owner, status, reason, evidence, updated).",
        "GET /api/cto/retros and GET /api/cto/retros/{YYYY-MM-DD}.",
        "HTTP reads on load and every 30 seconds (Cache-Control: no-store). A retro whose decisions.yaml is missing "
        "or invalid shows as unavailable with the reason, never as an empty or finished list.",
        ("humans", "operators", "claude-cto"),
        "Dedicated page for looking back at how retro decisions were delivered.",
        "low; loopback-only API, read-only display with plain-text cells",
        "keep",
        label="Retros",
        nav_group="brief",
    ),
    PageContract(
        "releases.html",
        "/releases",
        "Browse machinery releases and inspect the pipeline for a selected release.",
        "GET /api/releases/v1",
        "Reads on load, page changes, and manual refresh.",
        ("humans", "operators"),
        "Monitor view of the read-only release API.",
        "low; reports unknown for missing evidence",
        "keep",
        label="Releases",
        nav_group="health",
    ),
    PageContract(
        "telemetry.html",
        "/telemetry",
        "Telemetry: failure-first window summary (what failed, where, and why, with clickable stage/code filters and admission refusals), per-server load, memory, root disk, and task attribution (main and second server), drill-down to any task's 6-stage trace timeline (admission, run settlement with agent/model, review rounds, CI, merge group, and merge), recent tasks, deploy regression checks, the on-demand weekly process health report (#1880), and links to host-configured Grafana dashboards and Loki queries.",
        "GET /api/telemetry/v1/tasks, /api/telemetry/v1/trace/{task_id}, /api/telemetry/v1/errors, /api/telemetry/v1/triggers, /api/telemetry/v1/tests, /api/telemetry/v1/deploy-check, /api/telemetry/v1/capacity, /api/telemetry/v1/servers, and /api/telemetry/v1/process-report.",
        "Live serialized HTTP reads on load, task pick, window change, and on-demand test/deploy inspection and weekly process report (Cache-Control: no-store); every section states its source, event count, and age, shows log-completeness warnings, renders unknown figures as unknown (never 0), and returns uniform not_found for private or unknown tasks.",
        ("humans", "operators"),
        "Dedicated Monitor UI over the telemetry query API; metric charts stay in Grafana.",
        "low; inherits /api/telemetry/v1 caller scoping (private tasks and host Grafana URLs stay behind the trusted local body-read guard) and contains no hardcoded localhost:PORT literals",
        "keep",
        label="Health",
        nav_group="health",
    ),
)


def all_route_contracts(product: ProductContribution | None = None) -> tuple[RouteContract, ...]:
    """Machinery route contracts, then the product's (the installed product when none is given)."""
    return (*ROUTE_CONTRACTS, *(installed_product() if product is None else product).route_contracts)


def all_page_contracts(product: ProductContribution | None = None) -> tuple[PageContract, ...]:
    """Product declarations replace machinery contracts for the same URL.

    The machinery home lives at ``/machinery``, so a product home at ``/`` that
    reuses the file name ``index.html`` does not hide its contract.
    """
    pages = (installed_product() if product is None else product).page_contracts
    return (*(page for page in PAGE_CONTRACTS if not any(p.url == page.url for p in pages)), *pages)


def contracts_for_route(path: str, kind: ContractKind = "http") -> list[RouteContract]:
    """Return matching contracts, most specific first."""
    return sorted(
        (contract for contract in all_route_contracts() if contract.matches(path, kind)),
        key=lambda item: item.specificity,
        reverse=True,
    )


def contract_for_route(path: str, kind: ContractKind = "http") -> RouteContract | None:
    matches = contracts_for_route(path, kind)
    return matches[0] if matches else None


def contract_for_page(filename: str) -> PageContract | None:
    for contract in all_page_contracts():
        if contract.file == filename:
            return contract
    return None
