# Unified Daily On-Server Intake (`lu_machinery.intake`)

Unified daily on-server intake job (`agentic-machinery/machinery#3019`, epic `#2862`).
Replaces the external security-news and drift-check routines with deterministic
collection, bounded impact triage, idempotent persistence into `news_store`
(`/api/news`), a single concise Fleet Comms alert to `claude-cto` on `HIGH`
impact items, and one tracked issue for news that changes a site's pages
([Site updates](#site-updates)).

## Commands

### 1. Run security news immediately (zero LLM spend)

```bash
.venv/bin/python -I -m lu_machinery.intake run --collectors secnews --no-llm --json
```

### 2. Run all collectors with bounded LLM triage

```bash
.venv/bin/python -I -m lu_machinery.intake run --json
```

Optional flags:

- `--collectors secnews,advisories,cli,kubedojo,drift`: choose a subset of collectors.
- `--dry-run`: validate all collected items and triage outputs without persisting or alerting.
- `--no-llm`: deterministic rule-based impact scoring (`rules-v1`) with zero LLM calls.
- `--baseline`: run the `cli` collector in baseline mode (`cli-baseline:<cli>:<version>`),
  covering installed-to-latest deltas and 90-day release feature highlights.
- `--include-dpkg`: include installed OS packages from `dpkg-query` for `advisories` matching
  and Ubuntu USN filtering in `secnews`.
- `--inventory-path <path.json>`: optional OS/kernel inventory JSON forwarded to `advisories`
  and `secnews` USN matching.
- `--kubedojo-repo <path>`, `--infra-repo <path>`, `--product-repo <path>`: explicit repo
  checkouts (auto-discovered from `LU_PRODUCT_ROOT` / sibling checkouts when present).
- `--state-dir <dir>`: directory for atomic `alerted_keys.json` state tracking delivered and
  pending HIGH CTO alerts (defaults to `/var/lib/machinery/batch_state/intake` or `$LU_STATE_ROOT/batch_state/intake`).

### 3. Inspect programmatic full-stack coverage

```bash
.venv/bin/python -I -m lu_machinery.intake coverage --json
.venv/bin/python -I -m lu_machinery.intake coverage --include-siblings --include-dpkg --json
```

Exits `0` when every programmatically derived component has a mapped intake feed,
and `1` when any component is unmapped. `tests/intake/test_stack_coverage.py`
enforces this guard automatically in CI on `machinery`.

## Collectors

| Collector | Sources | Topic | Event key |
| --- | --- | --- | --- |
| `secnews` | The Hacker News RSS, Ubuntu USN RSS (stack-filtered) | `security` | `secnews:thn:<CVE\|sha>` / `usn:<USN-ID>` |
| `advisories` | `lu_machinery.security.advisory_match` (OSV + CISA KEV + lockfiles/inventory) | `security` | `<CVE\|GHSA\|USN>` |
| `cli` | AGY manifest, GitHub releases for Claude, Codex, OpenCode and T3 Code, and existing CLI health metrics | `ai` | `cli:<cli>:<ver>`, `cli-baseline:<cli>:<ver>` or `cli-drift:<cli>:<digest>` |
| `kubedojo` | GitHub releases and commits, official announcements and Kubestronaut requirements | `kubedojo` (project `kube-dojo`) | `kubedojo:<slug>:<version, commit or digest>` |
| `drift` | Loopback Monitor `/api/orient?lean=true` (`git`, `health`, `runtime`), `/api/ops/v1/alerts`, `lu-driver-state journal list` (`incident`/`escalation`), `gh` PR/milestone checks (honors A1 held PRs `#13700/#13688/#13693/#13696`) | `servers` | `drift:<YYYYMMDD>:<kind>` |

### CLI releases and installed versions

Add `release_watch: {github: owner/repository}` to a pin in
`lu_machinery/config/stack_pins.yaml`. The watch uses `cli_health.cli` when
present and otherwise uses the pin name. For large asset lists, set
`page_size: 2` inside the watch to split ten candidates over five pages.
The AGY watch reads its manifest URL from `cli_health.latest`.
New watches use the rules by default. Only releases from watches with
`classify: true` can use the existing model call. Comparing versions costs
no model calls.

The collector reads the local Prometheus instant vector for
`lu_cli_health_info` and `lu_cli_health_last_run_timestamp_seconds`.
Accepted reading age is `cli_health_schedule.interval_s + cli_health_schedule.margin_s`
from `lu_machinery/config/stack_pins.yaml` (one 6-hour timer interval plus a
1-hour margin). When an opaque `server` label is present it is used; unlabelled
node targets differing by `job`/`instance` are mapped deterministically to
opaque `server-1`, `server-2`, ... labels (`job="node"` first) so server
addresses never appear in published items. Stale, missing, empty, or conflicting
server readings stay `unknown` and mark the collector `degraded` with a warning
so a whole column of `unknown` never looks like success. Host-installed tools
without a repository pin (`pinned: unknown`, `source: host`) are reported as
`unpinned`, while pinned tools show `pinned=<version>`. Only differing known
versions produce a separate item. Intake never probes a peer.

Release reports quote up to two complete, verified lines. The report flags
omitted text and distinguishes missing evidence from a source search failure.
Matching files contain a quoted flag or interface term and refer to the CLI.
Inspect the linked release before acting on a pin recommendation.

### Feed coverage and failure handling

- Daily intake reads the CISA KEV catalog over pinned HTTPS. Only HTTP 403 triggers
  one request to [CISA’s official mirror](https://github.com/cisagov/kev-data).
  Both reads reject redirects and enforce the safe client's 10 MiB hard limit.
  Check `kev_source` in collector metadata for the last endpoint tried. An unreadable
  catalog leaves KEV exposure unknown and reports a collector error.
- Codex releases include large asset lists. Intake reads up to five pages of two
  candidates each, retaining the 2 MiB limit per response. If no stable release is
  present, it checks GitHub’s latest stable release endpoint once. Drafts and
  prereleases stay out of both daily and baseline results.
- KubeDojo reads the [Kubernetes blog](https://kubernetes.io/feed.xml),
  [CNCF announcements](https://www.cncf.io/announcements/feed/) and
  [Linux Foundation Education](https://training.linuxfoundation.org/feed/).
  It watches Kubernetes releases and deprecations, certification and curriculum
  changes (including CKA, CKAD, CKS, KCNA, KCSA, CKNE and CNPE), and graduation
  of watched projects. Entries use a digest of the official article URL.
- Some eligibility changes appear only in the [Kubestronaut FAQ](https://www.cncf.io/training/kubestronaut/kubestronaut-faq/)
  or [Golden Kubestronaut requirements](https://training.linuxfoundation.org/certification/golden-kubestronaut-bundle/).
  Intake checks both pages for dated requirement paragraphs. Each distinct notice
  gets a digest of its whitespace-normalized text, independent of curriculum commits.
  Exam and eligibility updates score HIGH in deterministic triage. A LOW or
  MEDIUM verdict overrides a collector keyword. A known exploited match or
  confirmed exposure remains urgent.
  Check `matched_by_slug` and collector errors separately. A failed source leaves
  successful sources available.

## Security & OPSEC Boundaries

- **SSRF & transport safety (`http_safe.py`):** Explicit HTTPS-only public-host
  allowlist, port 443 only, no URL credentials, IP-literal rejection, DNS resolution
  verified against public global IPs (blocking loopback, private, link-local, and
  cloud metadata ranges), IP-pinned TLS connections with SNI/cert verification,
  re-validated redirects (max 3 hops), bounded timeouts (`<= 30s`), and byte caps.
- **XXE-safe XML (`parse_xml_safe`):** Pure-Python XML parser with no DTD or custom
  entity expansion engine, explicitly rejecting `<!DOCTYPE`, `<!ENTITY`,
  `<?xml-stylesheet`, null bytes, and excessive nesting depth or payload size.
- **Untrusted data framing & LLM isolation (`triage.py`):** External RSS/release text is
  stripped, sanitized, wrapped inside `<<<BEGIN_UNTRUSTED_EXTERNAL_DATA>>>` /
  `<<<END_UNTRUSTED_EXTERNAL_DATA>>>` markers, and passed on stdin only. The model
  (`claude-haiku-5-5`, `mechanical_classification`) runs in a fresh empty `0700` temporary
  working directory with a stripped environment (`PATH`/`HOME`/`LANG` only, plus
  `CLAUDE_CONFIG_DIR` for Claude login when set; no repository cwd or ambient secrets) and
  has no tool: no built-in tools (`--tools ""`), ambient MCP servers
  (`--strict-mcp-config --mcp-config <empty-json>`), settings (`--setting-sources ""`),
  files that the text names as `@path` (a `Read` deny in `--settings`),
  slash commands (`--disable-slash-commands`) or session persistence
  (`--no-session-persistence`). When it fails, the rules (`rules-v1`) score the item. AGY
  must not read this text: its web search runs against every deny rule in its settings.
- **Proposals only:** Intake never auto-upgrades pins or edits host state; every
  `suggested_action` is explicitly tagged `[proposal - awaiting security review]`.
- **OPSEC (P8):** All persisted titles, summaries, and CTO alerts are scrubbed via
  `lu_machinery.api.opsec_scan` so private hostnames, IPs, and filesystem paths
  never enter `news_store` or public outputs.

## Persistence & Alerting

- Writes idempotently via `LU_NEWS_STORE_CLI` (`add --event-key ...`) or direct
  `news_store.add_news` with per-item transaction/savepoint isolation (`0` duplicate rows
  on re-run; items become visible on `GET /api/news`).
- Existing `event_key`s are read completely before triage (exact Postgres `ANY(%s)` query
  or full paginated scan on CLI/HTTP backends) and fail closed on lookup error, so old items
  past row 100 never re-alert and lookup failures never treat all items as unseen.
  A known daily or weekly item can still become urgent on a later confirmed
  exposure. Key-only legacy listings permit an idempotent update without a
  second alert.
- Sends **one** concise Fleet Comms message to `claude-cto` per run **only** when
  unalerted `HIGH`-impact, KEV/active-exposure, or urgent-drift items exist; silent otherwise.
- Pending HIGH alert payloads are durably written to `<state-dir>/alerted_keys.json` before
  publishing and marked alerted only **after** publish succeeds, so publish failures are
  retried cleanly on the next run without duplicating already-alerted items.

## Site updates

`lu_machinery/intake/site_updates.py` (`#3098`) runs as the last step of every `intake run`. It files news
that changes what a site teaches as one issue in that site's repository.

| Site | What matches | Issue |
| --- | --- | --- |
| KubeDojo | A new Kubernetes minor version, from its release or a blog title | one per minor version |
| KubeDojo | A named exam or a new certification, with a word for a change in the title; a dated Kubestronaut notice | one per exam set, one for Kubestronaut |
| KubeDojo | A new minor version of a tool with a file in `docs/pins/`; the deprecation or retirement of a watched tool | one per tool and version |
| Learn Ukrainian | НМТ or ЗНО in the title. No collector reads a Ukrainian exam source yet | one for the exam |

- **The rest:** patch releases, unpinned tools and security news file nothing. If the rules cannot decide on
  a curriculum commit or an announcement, the stream coordinator gets a message with the link. No model runs.
- **The issue** has the sources with dates, the pages and pin files that name the subject, a proposed change,
  and criteria. An exam change has a `due: YYYY-MM-DD` on its last criterion. The issue is linked under the
  newest epic of the stream in `issue_streams.yaml`, and the first slot of the area in
  `area_assignments.yaml` gets one message.
- **No duplicates:** the body has an update key (``Update key: `site-update:kubernetes-1.38` ``) and a hidden
  marker for each source. Later news with the same key is added to the open issue. After the issue is closed,
  only an urgent item (a release or an exam change) opens a new one. To make the intake use an issue that
  you filed by hand, add the update key line to its body. It then gets the sources, and a dated criterion if
  none has that date. A run waits for another run through `site_updates.lock` in the state directory.
- **Failures:** the step keeps no other state. It looks at all collected items on every run, so the next run repairs
  a failed write while the item is still in the feed (30 days for most sources). An error is listed under
  `site_updates` in the report and the run exits 1.
- **Preview:** `.venv/bin/python -I -m lu_machinery.intake run --collectors kubedojo --no-llm --dry-run --json`
  prints each planned issue under `site_updates.issues`. It reads GitHub and writes nothing.

To add a site or a rule, edit `Site` and `match_item` in that module, and add the case to
`tests/intake/test_site_updates.py`.

## Scheduling

The `05:30 UTC` systemd timer and host unit wiring land separately in `machinery-infra`.
