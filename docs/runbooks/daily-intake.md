# Unified Daily On-Server Intake (`lu_machinery.intake`)

Unified daily on-server intake job (`agentic-machinery/machinery#3019`, epic `#2862`).
Replaces the external security-news and drift-check routines with deterministic
collection, bounded impact triage, idempotent persistence into `news_store`
(`/api/news`), and a single concise Fleet Comms alert to `claude-cto` on `HIGH`
impact items.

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
- `--qualify-helium --qualify-log <path.jsonl>`: week-1 qualification mode running both
  Gemini Helium (`gemini-helium-medium` via `agy`) and `claude-haiku-5-5`
  (`mechanical_classification`) on unseen items and appending structured comparison JSONL.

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
| `cli` | `agy` manifest (`stack_pins.yaml`), GitHub releases for `claude`, `codex`, `t3code` | `ai` | `cli:<cli>:<ver>` or `cli-baseline:<cli>:<ver>` |
| `kubedojo` | Kubernetes releases/deprecations, `cncf/curriculum` (CKA/CKAD/CKS), CNCF projects | `kubedojo` (project `kube-dojo`) | `kubedojo:<slug>:<ver>` |
| `drift` | Loopback Monitor `/api/orient?lean=true`, `lu-driver-state journal list`, `gh` PR/milestone checks (honors A1 held PRs `#13700/#13688/#13693/#13696`) | `servers` | `drift:<YYYYMMDD>:<kind>` |

## Security & OPSEC Boundaries

- **SSRF & transport safety (`http_safe.py`):** Explicit HTTPS-only public-host
  allowlist, port 443 only, no URL credentials, IP-literal rejection, DNS resolution
  verified against public global IPs (blocking loopback, private, link-local, and
  cloud metadata ranges), IP-pinned TLS connections with SNI/cert verification,
  re-validated redirects (max 3 hops), bounded timeouts (`<= 30s`), and byte caps.
- **XXE-safe XML (`parse_xml_safe`):** Pure-Python XML parser with no DTD or custom
  entity expansion engine, explicitly rejecting `<!DOCTYPE`, `<!ENTITY`,
  `<?xml-stylesheet`, null bytes, and excessive nesting depth or payload size.
- **Untrusted data framing:** External RSS/release text is stripped, sanitized,
  wrapped inside `<<<BEGIN_UNTRUSTED_EXTERNAL_DATA>>>` / `<<<END_UNTRUSTED_EXTERNAL_DATA>>>`
  markers for LLM triage, and never executed or followed for embedded links.
- **Proposals only:** Intake never auto-upgrades pins or edits host state; every
  `suggested_action` is explicitly tagged `[proposal - awaiting security review]`.
- **OPSEC (P8):** All persisted titles, summaries, and CTO alerts are scrubbed via
  `lu_machinery.api.opsec_scan` so private hostnames, IPs, and filesystem paths
  never enter `news_store` or public outputs.

## Persistence & Alerting

- Writes idempotently via `LU_NEWS_STORE_CLI` (`add --event-key ...`) or direct
  `news_store.add_news` (`0` duplicate rows on re-run; items become visible on
  `GET /api/news`).
- Existing `event_key`s are read before triage so LLM calls run only on unseen items.
- Sends **one** concise Fleet Comms message to `claude-cto` per run **only** when
  newly unseen `HIGH`-impact, KEV/active-exposure, or urgent-drift items exist;
  silent otherwise.

## Scheduling

The `05:30 UTC` systemd timer and host unit wiring land separately in `machinery-infra`.
