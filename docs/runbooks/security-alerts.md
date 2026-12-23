# Fleet Security Alerts (`lu_machinery.security`)

Registry-driven watching and fix-brief preparation for GitHub code-scanning,
Dependabot, and secret-scanning alerts across every repository registered in
`lu_machinery/config/fleet_repos.yaml`. Issue #1077.

## How it works

Adding a new repository to `lu_machinery/config/fleet_repos.yaml` automatically
includes it in `scan` and `brief` with no code changes. To opt a repository out
of security-alert watching and metrics, set `security_alerts: false` on its
entry in `lu_machinery/config/fleet_repos.yaml` (default: `true`; non-boolean
values fail closed with `FleetRepoError`).

All GitHub REST calls go through `lu_machinery.common.github_client.GitHubClient`
with full pagination (`Link: rel="next"`, capped at 100 pages; hitting the cap
reports an API error rather than silently truncating counts). Raw `gh`
subprocesses are never invoked.

## Commands

### 1. Scan all registered repositories and write Prometheus metrics

```bash
.venv/bin/python -m lu_machinery.security scan
.venv/bin/python -m lu_machinery.security scan --metrics-file /path/to/security_alerts.prom
```

- Prints a sorted JSON summary (`schema_version: "security-alerts-scan.v1"`) on
  stdout with per-repository `source_ok`, per-tool status (`ok`,
  `not_enabled`, or `error`), counts, severities (`critical`, `high`,
  `medium`, `low`, `unknown`), and a `fleet_security` object.
- When `--metrics-file` is passed, writes Prometheus text 0.0.4 metrics
  atomically via `prometheus_client.write_to_textfile` (refusing symlink or
  directory targets).
- Exit `0` when every scanned repository has `source_ok: true` (including
  repositories where a feature is `not_enabled`). Exit `1` when one or more
  alert API calls error — JSON is still printed and `--metrics-file` is still
  written with `source_ok` set to `0` so alerts fire. Exit `2` on invalid
  arguments, invalid registry, or unsafe output path.

### 2. Render a routed fix brief and dispatch command (never dispatches)

```bash
.venv/bin/python -m lu_machinery.security brief --repo <repo-key>
.venv/bin/python -m lu_machinery.security brief --repo <repo-key> --brief-out fix.prompt.md
.venv/bin/python -m lu_machinery.security brief --repo <repo-key> --json
```

- Resolves `--repo` through `fleet_repos.yaml` (refusing unknown keys, and
  refusing opted-out repositories unless `--include-opted-out` is passed).
- Fails closed (exit `1`) if any of the three alert APIs returns an error so an
  incomplete brief is never produced.
- Chooses the security-qualified worker through `lu_machinery.review.role_resolution.resolve_role`
  on the `code_review_critical` catalog role (active models holding coding roles,
  skipping unhealthy routes); no model IDs or repository slugs are hardcoded in
  `lu_machinery/security/`.
- Renders alert numbers, rules/advisories, `path:line` locations, suggested
  `--owned-path` flags, root-cause-fix rules, the four-column triage-row format
  enforced by `lu_machinery.publish code-scanning-dismiss`
  (`docs/runbooks/secret-scanning.md`), and the shell-quoted dispatch command.
  Never dispatches a worker.
- OPSEC: secret-scanning requests pass `hide_secret=true` (enforced across
  pagination) so raw secret values are neither cached by `github_client` nor
  rendered; real credentials are escalated to the operator through the private
  channel.

### 3. Watch main for new high advisories

```bash
.venv/bin/python -I -m lu_machinery.security.advisory_watch --dry-run
```

`lu_machinery.security.advisory_watch` gives a new advisory an owner before every worker finds it alone (#3321).
`learn-ukrainian-reconcile.service` runs it every five minutes. Every 30 minutes it reads `uv.lock`,
`requirements.lock` and `package-lock.json` on `main` of each repository in
`lu_machinery/config/advisory_watch.yaml` and matches them against OSV. Then it does this for new high and
critical findings:

1. It opens one issue in that repository. The issue names no package. Once the fix pull request is open, the
   issue says which one to wait for.
2. It starts one fix task, `advisory-fix-<repo>-<issue>-<n>`, with a three-hour limit. The task's brief and a private
   message to `claude-cto` carry the package, installed version, fixed version and advisory ID.
3. It sets the commit status `security-fix` on every open pull request: the issue, and the pull request to wait for.
   The status is always `success`, so it never blocks a merge. When the finding is gone from `main`, the status says so.

What to expect:

- **Red security check with a `security-fix` status:** do not analyse it. Wait for the pull request it names.
- **Public CI still prints counts only** (#1428). The names are in the message to `claude-cto`. `--dry-run` prints
  them too, so do not paste its output into a public place.
- **A finding gets one task while it stays on `main`.** When the task ends, the watch reads `main` again
  at once. If the finding is still there, `claude-cto` gets one message and decides. When a finding appears while a
  task runs, `claude-cto` gets the details and the task is told to ask for them. If the task ends without fixing it,
  the finding gets its own task. An ID that OSV adds later does not make a finding new.
- **A finding that left `main` and comes back** counts as new.
- **The watch runs only after the reconcile sweep of the same service succeeded.** If the sweep fails, fix it first.
- **Accepted advisories** in `.trivyignore`, `pip-audit-ignore.yaml` or `npm-audit-ignore.yaml` on `main` open nothing.
- **A refused start** (no capacity) is retried every tick under the same task ID. `claude-cto` gets the first reason.
- **A fix pull request that closes without a merge** is no longer named on the issue and the waiting pull requests.
- **An unreadable repository or feed** is an error in the journal, never a clean result. After an hour `claude-cto`
  gets a message.

State is in `batch_state/advisory-watch/state.json` under the state root. To stop watching a repository, remove its
row from the configuration.

## Prometheus metrics

| Metric | Labels | Meaning |
| --- | --- | --- |
| `lu_security_alerts_open` | `repo`, `tool`, `severity` | Open alert count for enabled tools (`status="ok"`). Omitted when a tool is `not_enabled` or `error` so neither is ever read as `0`. |
| `lu_security_alerts_feature_enabled` | `repo`, `tool` | `1` when the feature is enabled (`status="ok"`), `0` when GitHub reports it disabled (`status="not_enabled"`). Omitted on API error. |
| `lu_security_alerts_source_ok` | `repo` | `1` when every tool query for the repository succeeded or positively reported `not_enabled`; `0` when any tool errored. |
| `lu_security_alerts_scan_timestamp_seconds` | — | Unix epoch timestamp when the scan completed. |
| `lu_security_alerts_fleet_security_state` | `repo`, `state` | `1` for the one observed fleet-security state. The state label is `missing_enrollment`, `inaccessible_evidence`, `zero_findings`, or `findings`. The other states are omitted, so a missing series is not a zero. |
| `lu_security_alerts_fleet_security_findings` | `repo`, `scanner`, `severity` | OSS finding count. Emitted only when `state="findings"`. |

`source_ok` and the process exit code still describe the three GitHub alert APIs. A missing caller or an unreadable fleet-security run does not by itself set `source_ok` to `0`. Alert on the fleet-security state series.

## Fleet-security enrollment

For every repository the scan already watches, the same GitHub client reads the default branch and the latest completed Actions run. No separate credential is used. A private registry row is read as `repos/<owner>/<name>` from `fleet_repos.yaml`; if that request is not readable, the state is `inaccessible_evidence`.

Enrolled means a workflow file on the default branch calls `learn-ukrainian/machinery/.github/workflows/fleet-security.yml` at a full 40-character lowercase SHA. A branch, tag, or short SHA is `missing_enrollment`.

| State | When it is recorded |
| --- | --- |
| `missing_enrollment` | The repository was readable and no workflow on the default branch calls the reusable workflow at a full SHA. An absent `.github/workflows` directory is this state. |
| `inaccessible_evidence` | The repository, a listed workflow file, or the CI evidence could not be read, or the Fleet security gate did not succeed with a readable annotation list. A scanner job that failed without a finding annotation, succeeded with one, or was cancelled or timed out is this state too, even when another job reported findings. So is a run with findings whose gate was not `failure` or did not name each failed scanner job with a `Job <name> finished with result failure, expected success` line. A 404 on the repository itself is this state, including a private repository the token cannot see. |
| `zero_findings` | A full-SHA caller exists, the latest completed run on the default branch belongs to that repository (`push`, `schedule`, or `workflow_dispatch`), and every caller in that run has exactly one Fleet security gate, that gate succeeded, and its fleet-security jobs produced no OSS finding annotations. GitHub names a caller's jobs `<caller> / <job>`, and a workflow file may call fleet-security more than once. The other states' rules apply to each caller on its own. One caller that fails them makes the whole repository `inaccessible_evidence`. So does a set of scanner-named jobs without its own gate, because names alone cannot tell another workflow's job from a caller whose gate name changed. Two callers whose names read the same once sanitized also give that state (`caller_names_ambiguous`). Each finding names its caller and that caller's gate job id. Warning and notice annotations are not findings. |
| `findings` | Those jobs produced redacted finding annotations (ShellCheck, actionlint, zizmor, TruffleHog, Trivy). `brief` adds a fix table and any safe repo-relative path to the dispatch command. Image targets and a missing-file marker are shown and are not owned paths. The runner's `Process completed with exit code N.` line, the gate's `Job <name> finished with result failure, expected success` line and the TruffleHog count header are not findings. A line number of `0` means the scanner gave no line. It still does not dispatch. |

`brief` keeps the existing code-scanning, Dependabot, and secret-scanning sections and adds a Fleet Security section that names the state above.

Host timers and Prometheus alert rules are wired separately in `infra-private`.
