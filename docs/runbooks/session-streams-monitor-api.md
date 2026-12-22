# Session streams Monitor API (Sol PR-K)

Read-only Monitor surfaces for epic session streams. **No silent cutover.**

## Fleet Observer routes (pre-flip)

The `/api/fleet/*` routes are the read-only observer for durable fleet-comms
evidence during soak. They do not start work, apply migrations, change process
state, retrieve artifact bodies, or alter cutover authority. File handoffs
remain authoritative in every currently implemented plane mode.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/fleet/health` | Sanitized mode, health, schema, and pre-flip authority posture |
| GET | `/api/fleet/overview` | Durable requests/messages/reviews/dead-letter/ACP counts |
| GET | `/api/fleet/requests` | Deterministic, paginated request metadata with applicable filters |
| GET | `/api/fleet/authority/jobs` | Authority queue metadata with canonical `Source` / `Agent` / `Via`; payload and result artifacts are omitted |
| GET | `/api/fleet/acp/conversations` | Existing body-free ACP conversation and round read model |

Collection routes accept bounded `limit`/`offset`; applicable routes support
`kind`, `state`, `agent`, `source`, `pr`, `conversation`, `since`, and `until`
filters. Artifact content is deliberately omitted. Missing databases and
optional tables return deterministic empty availability states, not a write or
bootstrap attempt.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/session-streams/v1/health` | DB reachability / repo identity |
| GET | `/api/session-streams/v1/status/{stream_id}` | Lease/handoff diagnosis (`epic:N`) |
| GET | `/api/session-streams/v1/digest/{stream_id}?limit=20` | Pinned + recent entries |

Status and digest never serve a holder's lease identity: status omits `session_id`,
`holder_instance_id` and `holder_process_id`, and every entry's `session_id` reads
`[redacted]`, as in the epics lease projection (machinery-infra#1659).

Message plane status remains `/api/comms/v1/plane-status`; query it rather than
hard-coding a mode. The default and any authority change remain operator/advisor
gated, and this observer does not perform either action.

Parent: #5512 · stream #4707.

## Relationship Map data

`GET /api/epics/graph/v1` serves the read-only relationship map of issue-stream
areas, epic lease and status nodes, and cached issue membership. Missing,
incomplete or unknown membership is reported as such, never as a zero count.
For design context, see [monitor-epics-graph-map.md](../design/monitor-epics-graph-map.md).

## Milestones and issue progress

The machinery home at `/machinery` includes a progress section backed by
`GET /api/milestones`. It covers every repository in the fleet repository registry.
Each public milestone includes its title, description's first line, due date,
GitHub open/closed counts, percent complete, and linked open issues with labels.
Private repositories return counts and percent only; milestone text, dates,
identifiers, issue details and links are withheld regardless of the request peer.
The registry's `public-` role prefix admits public text; all other roles are private.

The existing dashboard polls every 30 seconds. The existing single-flight TTL
cache refreshes this collection off-loop every five minutes while requested.
No new service or periodic job is installed. The first request returns `pending`
while the collector runs. Healthy displayed data is at most seven minutes old,
including collection and page polling; older data is marked stale. The response
and page show the source age, including collection time. Upstream failures are
unknown, never a verified empty list. This bound assumes the page remains open
and GitHub responds within the collector's 20-second per-repository deadline.

GitHub REST exposes summaries and issues separately. Each collection refresh
uses a conditional milestones-list read and, for public repositories with open
milestones, one repository-wide open-issues-list read, plus pagination. Private
repositories need only the milestones list. The shared cached GitHub reader
reuses ETags. Warm page polls within the five-minute TTL make no GitHub calls.
The JSON `rest_reads` field reports collection read attempts per repository;
the shared reader may also initialize its authenticated identity once.
The 20-page safety ceiling is explicit partial data, never complete progress.

### Current goal status

`GET /api/milestones?view=monitor` adds `project_status` (`project-status.v1`), which the
KubeDojo card on `/projects` shows first. The default response does not carry it. It reads
stored collections only, so it adds no GitHub request.

The current goal is the one open milestone whose description's first line starts with
`Goal:` (exact case, leading spaces allowed) followed by text. No marker reads
`goal_not_marked`, two read `goal_ambiguous` and a marker without text reads `goal_text_empty`.

| Reading | What it counts | Source |
| --- | --- | --- |
| `goal` | The marked milestone | Milestone list |
| `done` | Closed and total issues in the goal, never pull requests | Fleet GraphQL read |
| `in_progress` | Open pull requests and live workers of the whole project | Fleet GraphQL read, dispatcher tasks |
| `blocked` | The goal's open issues that planning reports as blocked | Planning dependencies |
| `pace` | Issues closed in the goal on the last 14 completed UTC days, in two 7-day halves | Closed-issue history |
| `lessons` | Accepted and total English lessons of the whole project, per track; parked languages are named, not counted | KubeDojo's own coverage report |

Every reading has `value`, `state` (`ok`, `partial`, `stale`, `withheld` or `unknown`), `reason`,
`observed_at`, `expires_at` and `source`. Only `ok` has a value. A reading expires with its own source
(live workers after 60 seconds) or 210 seconds after the snapshot was built, whichever is first; `done`,
`blocked` and `pace` also expire with the goal. The server and an open page then withdraw the value.
An incomplete milestone or issue list withholds the goal. `blocked` is unknown, never 0, when a goal issue has no settled dependency answer
(`goal_dependencies_unresolved`) or when the sources saw different open issues (`source_snapshots_differ`).
To settle an issue, give it a `## Dependencies` section with one reference per line, or `none`.

GitHub's milestone counts include pull requests, matching GitHub's progress.
The progress list includes issues only. Percent is closed / (open + closed) × 100,
rounded to one decimal; an empty milestone is 0%.
The module ships under the existing `graft lu_machinery` packaging rule. Agent
extension deployment inventory does not enumerate API modules or tests.
