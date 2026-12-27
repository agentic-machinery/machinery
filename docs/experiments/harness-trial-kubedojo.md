# Harness trial plan: KubeDojo lane

Status: plan for approval, written 2026-12-08 for card #2339. Nothing here changes a rule, skill, brief
or setting. Each trial change below becomes its own card once this plan is approved.

## Summary

- **Recommendation.** Run two one-week stages on the KubeDojo lane. Stage A replaces the lifetime limit
  of 4 children per lead turn with a limit on children running at once, so the lead dispatches its own
  children. Stage B shrinks what every KubeDojo session loads and stops timed inbox polling. Leave
  re-review scope alone: KubeDojo review already converges, so that change has little to gain.
- **The relay is the biggest finding.** In the baseline week, 183 of 302 started KubeDojo children
  (61%) were dispatched by `claude-cto` for a lead. The cause is in the code: the cap counts every
  run a turn has started over its whole life (up to about 7 hours), not the children running now
  (`lu_machinery/orchestration/dispatch_admission.py:2941`, `lu_machinery/config.py:26`).
- **Where the tokens go.** Lane children use 66% of all KubeDojo tokens, about 61 M per child run,
  and almost all of that is cache reads. Each turn resends the whole context, so the cost grows with the
  number of turns times the size of the context. Every session loads about 68 KB of rules and a
  12–18 KB brief before it does any work.
- **Review rounds are already low.** Mean rounds to approval is 1.43 on KubeDojo and 1.38 on the
  other repositories. The vendor's figure after their diff-only re-review work was 1.32, and reviews
  use only 5% of KubeDojo tokens.
- **How each stage is judged.** Each stage is compared with this baseline using the same command and
  the same 7-day window length. The thresholds below are fixed now and are set against the baseline's
  day-to-day noise. A stage that breaks a counter-metric is reverted.
- **Vendor audit.** The vendor's prompt and harness audit procedures, applied read-only, gave 18
  findings (table in section 5).

## 1. Baseline (2026-12-01T19:30Z to 2026-12-08T19:30Z)

The output of `report` (appendix A) on the inputs frozen at collection, reproduced exactly:

| Metric | Value | Note |
|---|---|---|
| Lane dispatch records (lead/child/review/other) | 62/392/780/1603 | plus 437 other dispatches targeting a KubeDojo repository |
| Never-started share, all KubeDojo dispatches | 10.7% | 349 of 3274 refused or failed before the provider started |
| lead units, per day | 32, 4.6 |  |
| lead final status | no_deliverable 75%, done 25% | lead `handoff`/`blocked` settle no_deliverable by design |
| lead wall time when done (median, p90, h) | 1.50, 6.87 | n=8 |
| child units, per day | 306, 43.7 |  |
| child final status | done 90%, no_deliverable 4%, failed 2%, crashed 2%, rate_limited 1%, cancelled 0%, timeout 0%, running 0% |  |
| child wall time when done (median, p90, h) | 1.29, 2.86 | n=275 |
| PRs landed in KubeDojo repos, per day | 441, 63.0 | GitHub merged PRs by mergedAt |
| Review rounds to approve (mean, median) | 1.43, 1 | 443 approved PRs; 12 reviewed PRs not approved in window |
| PRs needing >=3 / >=5 rounds | 9.5% / 0.9% |  |
| Control: rounds to approve in other repos (mean) | 1.38 | 518 approved PRs; same window, no trial change |
| Review verdicts CHANGES_REQUESTED share | 32% | 795 rounds |
| Tokens, all KubeDojo dispatches (M: uncached in, cache write, cache read, out) | 381.5, 114.9, 26395.7, 159.8 | usage unknown for 53 of 2925 started records |
| Tokens per landed PR (M, all calls incl. leads, reviews, retries) | 61.3 | same repository scope as the landed PRs |
| Token share by model | claude-opus-5-5 42%, gpt-6.2-sol 41%, gemini-4-neon-high 13%, grok-4.7-high 3%, claude-sonnet-5-5 1% |  |
| Opus 5.5 list-price equivalent (USD total, per landed PR) | 3,991, 9.05 | Opus 5.5 records only; other models unpriced (unknown); list-price equivalent, not actual spend |
| Children relayed through claude-cto | 183 of 302 (61%) | started child without its lead as parent_task_id (the lead's own dispatches carry it) |
| Messages KubeDojo->CTO, CTO->KubeDojo (per started child) | 412, 425 (1.36, 1.41) | Fleet Comms metadata, no bodies; from any lane task, to lane write tasks |
| Owner questions from KubeDojo | 7 | owner_wait items matching KubeDojo text |
| Bug issues opened on kube-dojo | 0 | label bug, created in window |
| Reverts on kube-dojo main | 0 of 435 commits |  |

**Denominator.** The lane (the card's denominator) is every task-store record whose id starts with
`turn-kd-`, or whose `initiator` or `parent_task_id` does, requested in the window: 2,837 records.
Leads are `turn-kd-<n>`. Children are the other write tasks. Reviews are read-only records with a
review profile. "Other" is mostly source-verifier batches and editorial calls. Lead, child, relay and
message metrics use the lane. A further 437 dispatches in the window targeted a KubeDojo repository
outside the lane naming, mostly CTO-run fix and round work. The never-started share, the token rows
and the Opus price use the lane plus those 437 (3,274 records), because a refusal can lose its
lineage and because landed PRs are counted by repository (`kube-dojo`, `kubedojo-labs`). Review
and bug counts are also counted by repository.

**Unknown shares (unknown, never zero).**

- Token usage is missing on 53 of 2,925 started records (1.8%).
- The 58% of tokens on models other than Opus 5.5 have no price in this table. The in-repo rate
  table (`lu_machinery/telemetry/cost_rates.yaml`) lists none of the current models.
- Cache writes are not recorded for Gemini runs.
- The owner-wait table starts on 2026-12-03, so owner questions from 12-01 to 12-03 are unknown. The
  KubeDojo match is a text match on the question.
- The telemetry log reports `log_complete: false`, with 166 events dropped across all lanes.
- The `review_rounds` field of `/api/telemetry/v1/tasks` is 0 for every KubeDojo task, so rounds
  come from `review.round` events instead.
- Messages from the CTO are counted only to lane write tasks (leads and children), not to lane
  read-only calls.

**Day-to-day noise.** Daily tokens per landed PR ran from 47 M to 83 M (weekly 61.3 M). Daily child done
share ran from 75% to 100%. A weekly change smaller than about 20% in tokens per PR is not a result.

**Measurement traps found while building this.**

- A lead turn that ends with `handoff` or `blocked` settles `no_deliverable` by design
  (`agents_extensions/shared/skills/drive-epic/references/orchestrator-turn.md:57-59`), so lead
  no_deliverable is not a failure rate.
- A launch refused at provider setup records a positive duration with a `never_started_reason`, so
  "started" requires no `never_started_reason`. Landed PRs come from GitHub by `mergedAt`. The
  telemetry `pr.landed` event arrives at closeout, a median of 4 minutes but a p99 of about 30 hours
  after the merge, and it missed 30 of this window's 441 merges.
- Children relayed by the CTO often carry `initiator: turn-kd-<n>` but no `parent_task_id`. Counting
  only `initiator == claude-cto` finds 82, not 183. The rule used here, "no lead as
  `parent_task_id`", gives turn-kd-37 exactly the 12 relayed children the card reports.

## 2. What the evidence says

1. **The cap forces the relay.** Every lead from turn-kd-26 to turn-kd-37 dispatched 2 to 6 children
   itself and had 2 to 28 more relayed by `claude-cto`. That relay sent 412 messages into the CTO
   inbox in the week (12% of everything the CTO received), and each one costs a full-context model
   call. The CTO's own tokens are not counted in the table above. Host admission already limits live
   write workers, so the per-turn cap duplicates a better limit and measures the wrong thing.
2. **The context loaded each turn is the lever for tokens, not review.** Lane children used 66% of
   tokens, other lane read-only calls (mostly source verifiers and editorials) 12%, KubeDojo-repo
   dispatches outside the lane 10%, leads 7% and reviews 5%. Each KubeDojo session loads the
   rules core (`agents_extensions/shared/rules/core.md`, 38.8 KB), kube-dojo `CLAUDE.md` (6.8 KB) and
   five rule files deployed with no path scope (22.0 KB), plus a 12–18 KB brief. In this task's own
   brief, 9.7 KB of 11.8 KB are standing clauses that restate rules already loaded. A vendor cost post
   ties cost per task to turns and cache hits. The briefs also prescribe an inbox drain "at least every
   10 minutes while waiting" plus four drains per lead cycle, and each drain adds turns.
3. **Re-review scope has little headroom here.** Only 9.5% of approved KubeDojo PRs needed three or
   more rounds, and 0.9% needed five. Two review changes landed on main on 2026-12-08 (#2324, findings
   need a trigger and an origin, and the round budget spans the supersede chain; #2326, Grok formal
   review on). Either can move rounds in the next window on every lane, so KubeDojo rounds are read
   against the control repositories.

## 3. Trial changes (each a separate card; none made by this plan)

| Card | Change | Files | Approval |
|---|---|---|---|
| A1 | Replace the lifetime per-turn child count with a cap on live children (spawning or running). Keep host admission as the backstop and move the cap into settings, not a code constant. | `lu_machinery/config.py`, `lu_machinery/orchestration/dispatch_admission.py` (`count_turn_children`), `lu_machinery/dispatcher/host_admission.py` (`check_turn_child_cap`), `agents_extensions/shared/skills/drive-epic/references/orchestrator-turn.md:36-41`, their tests | Designated (eligibility and process change) |
| B1 | Add `paths:` scope to the four kube-dojo rule files that load in every session but apply to narrow tasks. Moves them; deletes nothing. | kube-dojo `agents_extensions/claude/rules/{durable-vendor-content,fresh-session-after-interview,github-actions-security,new-content-checklist}.md` | kube-dojo owner |
| B2 | Brief template: replace the restated standing clauses with one pointer line, drop the stale REVIEW-PARALLEL clause, drop "Lead additions" text that repeats the brief, and replace "drain at least every 10 minutes" with waiting on the reply or delivery wake-up. Keep safety controls (host-change ban, secret scan) word for word. | CTO brief template; `agents_extensions/shared/skills/drive-epic/references/routing-and-dispatch.md` brief guidance | Designated (process) |
| Later | Move rules core P5 and P9 (Ukrainian sources and mission, 4.9 KB) to `core-curriculum.md`; turn the 13-step drive-epic loop into goal, gates and done criteria; show turns the elapsed time and hard timeout. | `agents_extensions/shared/rules/core.md:91-114,137-145`; `agents_extensions/shared/skills/drive-epic/SKILL.md:65-113`; the dispatcher's prompt assembly | Designated; not in this trial |
| None | Diff-scoped re-review for KubeDojo. Observe only. | none | none |

## 4. Windows, metrics and the keep-or-revert rule (fixed before any change)

- **Windows.** Each stage runs for 7 days. The window starts at the first KubeDojo lead turn launched
  after the stage's changes are installed on the host (merged is not enough). Stage B starts after
  stage A is decided. A window needs at least 150 started children and 150 landed PRs. If it falls
  short, the stage is inconclusive and runs a fresh 7-day window, judged on its own; windows are
  never merged. Run `collect` within 24 hours of the window's end, because each telemetry scope keeps
  only about 9 days. `collect` refuses with `telemetry_window_incomplete` when either scope no
  longer reaches back to the window start, and a refused window makes the stage inconclusive.
- **Same metrics.** Run `report` on the new inputs and set the result beside section 1. Also run it on
  the frozen baseline inputs, which reproduces the table above.
- **Stage A is kept only if** relayed children are at most 10% (baseline 61%) and KubeDojo→CTO
  messages per started child are at most 0.68 (half of 1.36).
- **Stage B shows a measured gain if** tokens per landed PR are at most 49.0 M (20% below 61.3 M;
  daily values ran from 47 M to 83 M, so a smaller weekly change counts as noise). Stage B is kept when no counter-metric breaks. If it also
  misses 49.0 M, it is kept as cleanup and recorded as "no measured gain", because it only removes or
  scopes text.
- **Counter-metrics, both stages; any breach reverts that stage's PRs:**

  | Counter-metric | Breach |
  |---|---|
  | Child done share | below 84% |
  | Never-started share | above 15% (baseline 10.7%) |
  | Landed PRs per day | below 50 (80% of 63.0) |
  | Reverts on kube-dojo main | more than 1, or any traced to a trial change |
  | Bug issues opened on kube-dojo | any traced to a trial change |
  | Mean rounds to approve | up more than 0.15 beyond the control repositories' change |
  | CHANGES_REQUESTED share | up more than 5 points |
  | Owner questions | more than 10 |

- **No result.** Stage A is reverted if it misses either of its thresholds, even when no counter-metric
  breaks, because it adds code.
- **Who decides.** `claude-cto` reads the two tables and records keep or revert on #2339's parent
  epic. A disputed result goes to the operator.

## 5. Vendor audit findings

**Method.** The `Skill` tool was refused in this dispatch, so `/claude-api prompt-audit` and
`/doctor prompt-audit` could not be invoked. The procedure was instead read from the bundled
`prompt-audit.md` (sha256 `28955396…0bf3`) and `harness-audit.md` (sha256 `e624069d…0c74`) in Claude
Code 2.1.339, and applied by hand, read-only.

- **Target model:** claude-opus-5-5, the KubeDojo lead and child model.
- **Scope:** the rules core and the five rule files deployed into KubeDojo worktrees; kube-dojo
  `CLAUDE.md`; the drive-epic and cto skills with their references; three staged KubeDojo child
  briefs; and this task's brief as a sample of the CTO template.
- **Gaps:** git-blame provenance was not run. The staged briefs' sha256 differ from the prompts
  actually dispatched.
- **Not audited:** .env files, credential files, private keys, and a coding agent's settings and MCP
  files are outside this audit, so a prompt or model ID kept in one may not have been checked.

**Counts by kind:** fixed process and cadence 4, stale or unenforced facts 4, always-loaded off-task
scope 3, duplication 2, booster 1, delegation mandate 1, undersized limit 1, history narrative 1,
worth adding 1. Total: 18.

| # | Location | Evidence | Pattern | Action | Confidence |
|---|---|---|---|---|---|
| 1 | `lu_machinery/config.py:26`; `lu_machinery/orchestration/dispatch_admission.py:2941`; `agents_extensions/shared/skills/drive-epic/references/orchestrator-turn.md:41` | lifetime cap "At most 4 child tasks per turn" on 7-hour turns; 183 of 302 children relayed | Limit too small for the task (Undersized task budgets) | rewrite as a live-children cap (card A1) | High |
| 2 | this task's brief, line 38 (CTO template) | REVIEW-PARALLEL says tracked `core.md` and full-send still say CI-first; `core.md:78` and `full-send/SKILL.md:120,125` say review runs in parallel | Stale fact | remove | High |
| 3 | `.../drive-epic/references/orchestrator-turn.md:38-40` | "During the canary the CTO runs one live turn fleet-wide ... the code does not enforce it"; a KubeDojo admission record on 2026-12-08 shows 2 live turns | Unenforced, time-bound instruction | remove, or enforce with the existing live-turn limit | Medium |
| 4 | `.../orchestrator-turn.md:24` | "Use 7200"; turns 28 to 36 ran 24,409 to 26,780 s | Stale fact | state the real value and why | Medium |
| 5 | `agents_extensions/shared/rules/core.md:29`; `.../drive-epic/SKILL.md:73,91,104,108` | four mandatory inbox drains per cycle | Fixed process guidance | rewrite to drain when woken | Medium |
| 6 | KubeDojo briefs gdd7fix1:61, gdd8rounds1:39, gdd9prep:46 | "at least every 10 minutes while waiting" | Fixed process guidance (cadence) | rewrite to wait on reply or delivery (card B2) | Medium |
| 7 | `.../drive-epic/SKILL.md:65-113` | 13 numbered steps for judgment work | Fixed process guidance | rewrite to goal, gates, done criteria | Medium |
| 8 | `.../drive-epic/SKILL.md:112-113`; `.../references/lane-report.md:7,27` | hourly and 30-minute reports; "At most 8 lines" | Output choreography | report on change or request | Medium |
| 9 | this task's brief, lines 18-66 (CTO template) | 9,680 of 11,760 bytes restate loaded rules (THOROUGH-BRAVE repeats `core.md:16`) | Duplication (padding) | one pointer line; keep safety controls (card B2) | Medium |
| 10 | gdd8rounds1:39,56 and 41,55; gdd9prep:46,65 and 49,66 | inbox and `date -u` rules each stated twice in one brief | Duplication (padding) | drop the "Lead additions" copies | Medium |
| 11 | `agents_extensions/shared/rules/core.md:16` | "Be thorough in analysis and brave ... Do not stop at the first plausible answer" | Booster | flag: an operator order; propose stating the needed output instead | Medium |
| 12 | `agents_extensions/shared/rules/core.md:23` | "Implementation, design and review fixes, however small, go to the authoring lane" | Delegation mandate (Mis-calibrated sub-agents) | flag: say when delegation pays; turns already enforce no product change in code | Medium |
| 13 | kube-dojo `agents_extensions/claude/rules/` durable-vendor-content, fresh-session-after-interview, github-actions-security, new-content-checklist | 17.3 KB with no `paths:`, loaded in every session; each applies to a narrow task | Always-loaded off-task scope | add `paths:` (card B1) | Medium |
| 14 | `agents_extensions/shared/rules/core.md:91-114,137-145` | Ukrainian-source and mission rules loaded into English technical sessions | Always-loaded off-task scope | flag: move to `core-curriculum.md` (designated) | Medium |
| 15 | `agents_extensions/shared/rules/core.md:166` | "Any repo change or new issue: critical-rules.md §8, dispatch-must-use-worktree.md, workflow.md" | Read list that fires on nearly every task | map each document to the decision it serves | Low |
| 16 | gdd7fix1:65, gdd8rounds1:43, gdd9prep:51 | named clauses "bind you as in the installed rules"; no installed rule file defines them | Stale reference | flag: the dispatched prompt may append them | Low |
| 17 | `agents_extensions/shared/rules/core.md:48,53` | "(operator 2026-10-21)", "(OO-58)" | History narrative | state the rule; keep provenance in Git | Low |
| 18 | gdd7fix1:6, gdd8rounds1:6 | "Stop starting new work at hard timeout minus 30 minutes"; the turn is shown neither the elapsed time nor the timeout | Worth adding: elapsed time | show elapsed time and the hard timeout to the turn | Medium |

**Kept on purpose:**

- approval and operator-only gates (rules core P6);
- the host-change ban and secret scan (safety controls);
- the exact batch commands in the KubeDojo briefs (fragile operations);
- the verifier-independence rules;
- the "re-check every sentence your edit reopens" line, which names a specific check and the failure
  it catches.

This audit did not run your code or prompts, so it has not measured what any change does on your
project. Test each change before you rely on it.

## 6. Sources

Each number below was read in the original post on 2026-12-08:

- claude.dev "Unhobbling agent harnesses" (2026-12-08). Claude Code "removed over 80% of its system
  prompt ... with no measurable loss on coding evaluations" (Opus 5, Fable 5). A mandatory specialist
  raised cost ~55%, a per-tool-call reviewer ~89% and a double-check ritual ~23%. The audits cut a
  planted-pattern benchmark ~23%, which the post calls "illustrative".
- "How the Claude Code team does code review" (2026-10-15). Mean reviews to pass went from 2.08 to
  1.32, and PRs needing five or more rounds from 8.9% to 1.5%, using diff-only re-review after the
  first passes, a Pre-existing tag, class findings and no repeats.
- "How the Claude Code team thinks about verification" (2026-11-16). A rule needs two PRs, three
  disproof attempts and human approval. New gates start in observe mode.
- "What a task costs on Opus 5.5" (2026-09-25). Cost follows turns and cache hit rate. Opus 5.5 list
  prices are $4 input, $20 output and $0.20 cache read per million tokens.

## Appendix A: report command

The frozen baseline inputs are in this task's artifact archive
`harness-trial-baseline-2026-12-08.tar.gz` (sha256 `4e4561c0…a335`). The archive also holds this
script, the vendor audit files and a `MANIFEST.sha256`; `store.json` has sha256 `4ef29341…1be3`.

Save the script below as `harness_trial_report.py` outside any checkout. Run it with the project
interpreter, where the dispatch, Fleet Comms, `lu-driver-state` and `gh` commands work:

```bash
.venv/bin/python -I harness_trial_report.py collect --since 2026-12-01T19:30:00 --until 2026-12-08T19:30:00 --out <new dir>
.venv/bin/python -I harness_trial_report.py report <dir>
```

`collect` refuses an existing output directory and stops on any failed command. It also refuses when
either telemetry scope no longer covers the window start.

```python
"""KubeDojo harness-trial report: `collect` freezes one window's inputs, `report` prints the table."""
import argparse, json, os, re, statistics, subprocess, sys
from datetime import datetime, timedelta
from collections import Counter
from pathlib import Path

KD_REPOS = {"kube-dojo": "kube-dojo/kube-dojo.github.io", "kubedojo-labs": "kube-dojo/kubedojo-labs"}
LEAD = re.compile(r"^turn-kd-\d+$")
KD_TEXT = re.compile(r"kube-?dojo|\bKD\b|turn-kd-", re.I)
PY = sys.executable


def name(r): return r.get("requested_task_id") or r["task_id"]
def when(r): return r.get("requested_at") or r.get("started_at") or ""
def lane(r): return name(r).startswith("turn-kd-") or str(r.get("initiator") or r.get("parent_task_id") or "").startswith("turn-kd-")
def started(r): return not r.get("never_started_reason") and (bool(r.get("provider_started_at")) or (r.get("duration_s") or 0) > 0)
def run(*cmd): return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def collect(a):
    out = Path(a.out)
    if out.exists(): sys.exit(f"output_exists: {out}")
    inw = lambda ts: a.since <= ts[:19].replace(" ", "T") < a.until
    # The lane (card denominator) plus every other dispatch that targets a KubeDojo repository: refusals
    # can lose their lineage, and PRs are counted by repository.
    from lu_machinery.common.task_store_paths import tasks_dir
    from lu_machinery.telemetry import reader
    events = []
    for scope in ("public", "private"):  # each scope has its own retention, so each must cover the window start
        retained = list(reader.events(tasks_dir().parent, scope))
        oldest = min((e["ts"] for e in retained), default="")
        if not oldest or oldest[:19] > a.since:
            sys.exit(f"telemetry_window_incomplete: oldest retained {scope} event {oldest or 'none'} is after --since {a.since}")
        events += [e for e in retained if e.get("event_type") == "review.round" and inw(e["ts"])]
    listing = json.loads(run(PY, "-I", "-m", "lu_machinery.dispatch", "list", "--full", "--all"))
    names = {name(r) for r in listing if lane(r)}  # lane identities, whenever they were dispatched
    store = [r for r in listing if (lane(r) or r.get("repo") in KD_REPOS) and inw(when(r))]
    # GitHub ranges include both ends, so every GitHub row is filtered again with the half-open window.
    landed = [dict(pr, repo=key) for key, slug in KD_REPOS.items()  # GitHub merge time: no closeout lag, no retention
              for pr in json.loads(run("gh", "pr", "list", "-R", slug, "--state", "merged", "--limit", "1000",
                                       "--search", f"merged:{a.since}Z..{a.until}Z", "--json", "number,mergedAt"))
              if inw(pr["mergedAt"])]
    def inbox(recipient):
        rows = json.loads(run(PY, "-I", "-m", "lu_machinery.fleet_comms", "fleet", "exchange",
                              "--recipient", recipient, "--since", a.since + "Z"))["deliveries"]
        return [{"delivery_id": x["delivery_id"], **{k: x["message"][k] for k in ("sender", "recipient", "kind", "created_at")}}
                for x in rows if x.get("message") and inw(x["message"]["created_at"])]
    # A write task can receive messages for up to a day after it was requested (turn hard timeout <= 85,110 s).
    early = (datetime.fromisoformat(a.since) - timedelta(hours=24)).isoformat()
    writers = sorted({name(r) for r in listing if lane(r) and r.get("mode") == "workspace-write" and early <= when(r)[:19] < a.until})
    messages = [m for m in inbox("claude-cto") if m["sender"].startswith("turn-kd-") or m["sender"] in names]
    messages += [m for n in writers for m in inbox(n) if m["sender"] == "claude-cto"]
    asks = [i for i in json.loads(run(os.environ.get("LU_DRIVER_STATE_CLI", "lu-driver-state"), "list",
                                      "--kind", "owner_wait", "--all", "--json"))
            if inw(i["created_utc"]) and KD_TEXT.search(f"{i['statement']} {i.get('alias') or ''}")]
    commits = run("gh", "api", "-X", "GET", "--paginate", "repos/kube-dojo/kube-dojo.github.io/commits",
                  "-f", f"since={a.since}Z", "-f", f"until={a.until}Z", "-f", "sha=main",
                  "--jq", ".[] | [.commit.committer.date, (.commit.message | split(\"\\n\")[0])] | @tsv").splitlines()
    subjects = [line.split("\t", 1)[1] for line in commits if inw(line.split("\t", 1)[0])]
    bugs = [i for i in json.loads(run("gh", "issue", "list", "-R", "kube-dojo/kube-dojo.github.io", "--label", "bug", "--state", "all",
                                      "--search", f"created:{a.since}Z..{a.until}Z", "--limit", "1000", "--json", "number,createdAt"))
            if inw(i["createdAt"])]
    out.mkdir(parents=True, exist_ok=False)
    for f, data in {"store": store, "events": events, "landed": landed, "messages": messages, "owner_waits": asks, "bug_issues": bugs,
                    "main_subjects": subjects, "window": {"since": a.since, "until": a.until}}.items():
        (out / f"{f}.json").write_text(json.dumps(data, sort_keys=True))


def tokens(r):
    """(uncached input, cache write, cache read, output) or None when the record has no usage."""
    u = r.get("usage")
    if not u: return None
    g = lambda *ks: sum(int(u.get(k) or 0) for k in ks)
    if r["agent"] == "claude":
        return g("input_tokens"), g("cache_creation_input_tokens"), g("cache_read_input_tokens"), g("output_tokens")
    if r["agent"] == "codex":  # OpenAI input includes cached input
        return g("input_tokens") - g("cached_input_tokens"), g("cache_write_input_tokens"), g("cached_input_tokens"), g("output_tokens")
    if r["agent"] == "cursor":
        return g("inputTokens"), g("cacheWriteTokens"), g("cacheReadTokens"), g("outputTokens")
    return g("input_tokens"), 0, g("cache_read_tokens"), g("output_tokens", "thinking_tokens")


def opus_usd(r):  # Opus 5.5 API list price per M tokens: in 4, out 20, cache read 0.20; 1 h write 8, 5 min write 5
    u = r["usage"]; cc = u.get("cache_creation") or {}
    return (4 * u.get("input_tokens", 0) + 20 * u.get("output_tokens", 0) + 0.2 * u.get("cache_read_input_tokens", 0)
            + 8 * cc.get("ephemeral_1h_input_tokens", 0) + 5 * cc.get("ephemeral_5m_input_tokens", 0)) / 1e6


def report(a):
    d = {f: json.loads((Path(a.dir) / f"{f}.json").read_text())
         for f in ("store", "events", "landed", "messages", "owner_waits", "bug_issues", "main_subjects", "window")}
    S, E = d["store"], d["events"]
    days = (datetime.fromisoformat(d["window"]["until"]) - datetime.fromisoformat(d["window"]["since"])).total_seconds() / 86400
    L = [r for r in S if lane(r)]
    def cls(r):
        if LEAD.match(name(r)): return "lead"
        if r.get("mode") == "workspace-write": return "child"
        return "review" if (r.get("review_profile") or r.get("require_review_verdict")) else "other read-only"
    rows = []
    add = lambda k, v, u="": rows.append((k, v, u))
    by = Counter(cls(r) for r in L)
    add("Lane dispatch records (lead/child/review/other)", "/".join(str(by[k]) for k in ("lead", "child", "review", "other read-only")),
        f"plus {len(S) - len(L)} other dispatches targeting a KubeDojo repository")
    add("Never-started share, all KubeDojo dispatches", f"{sum(not started(r) for r in S) / len(S):.1%}",
        f"{sum(not started(r) for r in S)} of {len(S)} refused or failed before the provider started")
    for kind in ("lead", "child"):
        units = {}
        for r in sorted((r for r in L if cls(r) == kind), key=when): units[name(r)] = r  # last attempt wins
        fin = Counter(r["status"] for r in units.values())
        add(f"{kind} units, per day", f"{len(units)}, {len(units) / days:.1f}", "")
        add(f"{kind} final status", ", ".join(f"{k} {v / len(units):.0%}" for k, v in fin.most_common()),
            "lead `handoff`/`blocked` settle no_deliverable by design" if kind == "lead" else "")
        dur = sorted(r["duration_s"] for r in units.values() if r["status"] == "done" and r.get("duration_s"))
        if dur: add(f"{kind} wall time when done (median, p90, h)",
                    f"{statistics.median(dur) / 3600:.2f}, {dur[int(0.9 * (len(dur) - 1))] / 3600:.2f}", f"n={len(dur)}")
    landed = {(p["repo"], p["number"]) for p in d["landed"]}
    add("PRs landed in KubeDojo repos, per day", f"{len(landed)}, {len(landed) / days:.1f}", "GitHub merged PRs by mergedAt")
    def rounds_to_approve(kd):
        rounds = {}
        for e in E:
            if e["event_type"] == "review.round" and (e.get("repo") in KD_REPOS) == kd:
                rounds.setdefault((e["repo"], e["pr"]), []).append((e.get("review_round") or 0, e.get("verdict")))
        ok = sorted(min(n for n, v in rs if v == "APPROVED") for rs in rounds.values() if any(v == "APPROVED" for _, v in rs))
        return rounds, ok
    rounds, ok = rounds_to_approve(True)
    add("Review rounds to approve (mean, median)", f"{statistics.mean(ok):.2f}, {statistics.median(ok)}",
        f"{len(ok)} approved PRs; {len(rounds) - len(ok)} reviewed PRs not approved in window")
    add("PRs needing >=3 / >=5 rounds", f"{sum(n >= 3 for n in ok) / len(ok):.1%} / {sum(n >= 5 for n in ok) / len(ok):.1%}", "")
    _, ctl = rounds_to_approve(False)
    add("Control: rounds to approve in other repos (mean)", f"{statistics.mean(ctl):.2f}", f"{len(ctl)} approved PRs; same window, no trial change")
    verdicts = Counter(v for rs in rounds.values() for _, v in rs)
    add("Review verdicts CHANGES_REQUESTED share", f"{verdicts['CHANGES_REQUESTED'] / sum(verdicts.values()):.0%}", f"{sum(verdicts.values())} rounds")
    st = [r for r in S if started(r)]
    tk = [(r, tokens(r)) for r in st]
    known = [(r, t) for r, t in tk if t]
    tot = [sum(t[i] for _, t in known) for i in range(4)]
    add("Tokens, all KubeDojo dispatches (M: uncached in, cache write, cache read, out)", ", ".join(f"{x / 1e6:.1f}" for x in tot),
        f"usage unknown for {len(tk) - len(known)} of {len(tk)} started records")
    add("Tokens per landed PR (M, all calls incl. leads, reviews, retries)", f"{sum(tot) / max(len(landed), 1) / 1e6:.1f}",
        "same repository scope as the landed PRs")
    by_model = Counter()
    for r, t in known: by_model[r.get("model") or "unknown"] += sum(t)
    add("Token share by model", ", ".join(f"{m} {v / sum(by_model.values()):.0%}" for m, v in by_model.most_common(5)), "")
    opus = [r for r, _ in known if r["agent"] == "claude" and r.get("model") == "claude-opus-5-5"]
    usd = sum(opus_usd(r) for r in opus)
    add("Opus 5.5 list-price equivalent (USD total, per landed PR)", f"{usd:,.0f}, {usd / max(len(landed), 1):.2f}",
        "Opus 5.5 records only; other models unpriced (unknown); list-price equivalent, not actual spend")
    ran = {}
    for r in sorted((r for r in L if cls(r) == "child" and started(r)), key=when): ran[name(r)] = r
    relayed = [n for n, r in ran.items() if not LEAD.match(str(r.get("parent_task_id") or ""))]
    add("Children relayed through claude-cto", f"{len(relayed)} of {len(ran)} ({len(relayed) / len(ran):.0%})",
        "started child without its lead as parent_task_id (the lead's own dispatches carry it)")
    m = d["messages"]; up = sum(x["recipient"] == "claude-cto" for x in m)
    add("Messages KubeDojo->CTO, CTO->KubeDojo (per started child)", f"{up}, {len(m) - up} ({up / len(ran):.2f}, {(len(m) - up) / len(ran):.2f})",
        "Fleet Comms metadata, no bodies; from any lane task, to lane write tasks")
    add("Owner questions from KubeDojo", str(len(d["owner_waits"])), "owner_wait items matching KubeDojo text")
    add("Bug issues opened on kube-dojo", str(len(d["bug_issues"])), "label bug, created in window")
    reverts = sum(s.lower().startswith("revert") for s in d["main_subjects"])
    add("Reverts on kube-dojo main", f"{reverts} of {len(d['main_subjects'])} commits", "")
    print("| Metric | Value | Note |\n|---|---|---|")
    for k, v, u in rows: print(f"| {k} | {v} | {u} |")


p = argparse.ArgumentParser(description=__doc__); sub = p.add_subparsers(dest="cmd", required=True)
c = sub.add_parser("collect"); c.add_argument("--since", required=True); c.add_argument("--until", required=True); c.add_argument("--out", required=True)
sub.add_parser("report").add_argument("dir")
args = p.parse_args(); collect(args) if args.cmd == "collect" else report(args)
```
