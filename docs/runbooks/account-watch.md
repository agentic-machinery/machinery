# Account Watch Runbook

`lu_machinery.fleet.account_watch` monitors every subscription pool in the routing budget and
starts prepared readers and writers throughout the week. It runs every ten minutes from
`learn-ukrainian-quota-history.timer` right after `quota_history collect`, using cached Monitor
readings and local history only.

## Kill switch

Set `account_watch.enabled: false` in `pool_pace.yaml` (or its runtime override) to stop all
automatic starts on the next timer tick with no restart.

## Add future work

Enqueue briefs in the order you want them considered. Each successful command appends one job to
the same list. Use an open issue with a `## Dependencies` section. Give each dependency as `#N` or
`owner/repo#N` on its own line, or write `None.` if there are none. All dependencies must be closed.

Choose a job and mode from `lu_machinery/config/job_routing.yaml` and a track from `machinery`,
`A1`, `history`, `biography` or `KubeDojo`. The job label keeps your explicit agent and model.
Leave account selection to dispatch. For example, with an absolute path in `$BRIEF`, an open
issue reference in `$CARD` and a future ISO timestamp with offset in `$EXPIRES`:

```bash
.venv/bin/python -m lu_machinery.fleet.account_watch enqueue \
  --item-id guide-01 --repo machinery --agent codex --model gpt-6.2-sol \
  --mode workspace-write --job-kind everyday_code --track machinery \
  --owned-path docs/runbooks/account-watch.md --brief-path "$BRIEF" \
  --owner-coordinator claude-cto --issue-ref "$CARD" --max-duration-s 3600 \
  --expires-at "$EXPIRES"
.venv/bin/python -m lu_machinery.fleet.account_watch list --json
.venv/bin/python -m lu_machinery.fleet.account_watch remove --item-id guide-01
.venv/bin/python -m lu_machinery.fleet.account_watch status --json
```

Writers need a delivery instruction in the brief and one literal repository-relative
`--owned-path` per file or directory. For a read-only audit use
`--mode read-only --job-kind fact_gathering` without owned paths. Older entries remain read-only.

Intake runs dispatch with `--dry-run --worklist-intake` before appending. A busy host can defer
capacity checks until launch. A failed check or missing digest receipt leaves the list unchanged.
Keep the brief file unchanged. Supply `--brief-sha256` to require a known digest, or let enqueue
compute it. Dispatch checks the submitted bytes again at launch. Remove and enqueue a revised job
to validate it again.

## What a tick does

The watch walks the list in coordinator order. It passes over expired, changed, blocked or
oversized jobs. For each job it tries compatible accounts in pace order, giving priority to
windows in their last day, earliest reset first. Dispatch checks the open issue and dependencies
again with `--worklist-start`. It chooses the server, honors earlier admission tickets and applies
the load limit. With `--no-queue`, a refusal leaves the job on this list alone. A proven refusal
leaves room for later jobs on the same tick.

The watch reserves each attempt before invoking dispatch. A writer reserves its paths and generated
companions. Another writer in the same repository must avoid those paths, their parents and their
descendants. Dispatch also checks other live writers at admission.

Use `status --json` to inspect the last attempt per pool. A `launching` or `timeout_uncertain`
entry still holds the job, pool and paths across restarts and resets. A later tick checks the
dispatcher record by task ID and run nonce when known. Only a provider start counts. The
`dispatched` receipt includes the server, measured load per CPU and its limit. A pending queue
removal is replayed against the exact entry without counting it again. A proven refusal releases
the reservation and keeps the entry. If evidence is missing, reconcile the exact task with the
coordinator before resubmitting any work. Use
`"$LU_PYTHON" -I -m lu_machinery.dispatch wait TASK --run-nonce NONCE --timeout 30`
when the receipt has a nonce. The next tick reconciles recovered records, including older readers.
A local cancellation with an explicit no-child record can release a hold. A missing record,
elapsed time or a peer's lack of a local process cannot prove that a provider never started.
Removing a queued job does not cancel a running task or release an uncertain reservation.

## Limits

- Warns `claude-cto` once at 48h (>=5% projected left).
- At most two confirmed or uncertain starts per tick. The watch budgets five minutes, allowing
  two minutes per dispatch attempt. The packaged unit allows eight minutes including collection.
- Ordinary jobs must fit above the protected balance. In the last 24h before a reset, jobs must
  leave more than 5% of the window after projected burn. Only in that final day does the watch
  skip an account whose current workers could use all its spendable balance before reset.
  In the last 2h only a job of at most 20 minutes may start, while more than 3% would be left. Nothing starts in
  the last 20 minutes. A job is passed over unless its own estimated use (1.5 points per hour, Codex 2) leaves
  more than that 5% or 3%. A reserve larger than 1% raises both limits by the difference.
- Each pool has at most one automatic job at a time. A confirmed start holds the pool for the
  job's maximum duration plus 20 minutes.
- Stops on `owner_reserve_pct`, `cto_reserve_pct`, `conserve: true`, stale/unknown/corrupt state,
  5h session >=85%, and the 1% floor. Paid credits stay refused unless `credit_auto_drain` sets
  `enabled: true`, `daily_usd_cap > 0`, and `owner_approval_ref`.

## Burn alerts

Both go only to `claude-cto` and name up to five tasks with the largest share of the pool's measured tokens in
the last hour. A private task appears as "private task". The numbers come from `measured_burn` in the pool's
routing-budget row, the same ones the Subscriptions page shows. A stale or unknown reading raises no alert.
The routing budget gives task names and lanes only to the trusted loopback; other callers, a phone included, see the
role, model and share.

| Alert | Fires when | Repeats |
| --- | --- | --- |
| Overspend | The last hour burned at least 2 pp/h and at least 1.5 times what the pool can sustain to its refill | Once per pool per UTC day while it lasts |
| Waste | The last hour burned nothing, no task is running on the pool, no limit above holds it, and using the rest before the refill needs at least 1 pp/h | Once per pool per refill; the 48h warning replaces it when both apply |

pp/h is percentage points of the weekly allowance per hour. The thresholds are constants in
`lu_machinery/fleet/account_watch.py`.

## Codex sign-ins

The provider accepts a Codex renewal key once. If a run uses it and the renewed login is not saved, the account is
signed out. So dispatched runs cannot renew (`codex_accounts.NO_RENEWAL_ENV`), and one command per server does it.
A timer runs it every ten minutes as the user who owns the logins, on every server that has one:

```bash
.venv/bin/python -m lu_machinery.agent_runtime.codex_accounts renew
```

The unit needs access to the provider and to the account's Codex home. A renewal that is cut off can lose the login.
So a stop must wait for it: set `KillSignal=SIGCONT`, which ends nothing, and a stop timeout of at least four minutes.

- **Renewal.** A login lasts ten days and is renewed when seven are left. Codex renews a copy in `.login-renewal` below
  the account's Codex home, and the result replaces `auth.json` only when it is the same login with newer tokens. The
  key is sent only right after the provider answered a check, so an outage just means another try in ten minutes. A
  renewal that a killed run left there is saved by the next run.
- **Unknown outcome.** If the key was sent and no new login came back, the key may be spent. It is not sent again until
  the last day of the login, because a second use could end the login that still works. The alert comes at once.
- **Check.** Each run asks the provider for the account's usage with the login. That uses no model and cannot renew.
  `/api/runtime/logins` and the accounts a peer reports use the same check and keep its answer for five minutes.
- **Placement.** A peer stops reporting an account when its login has ended, is missing, or is rejected (401 or 403). A
  check without an answer (network, time limit) keeps the provider's last answer for that login, and the page shows
  "unknown". A new sign-in is reported after its first accepted check.
- **Alert.** Main's Monitor checks its own logins and asks each placement server for its logins (`codex_logins`) about
  every ten minutes. It needs no timer on any server. `claude-cto` gets one message per account, server, login and
  reason: at once for an ended, rejected or missing login and for an unknown outcome, after 30 minutes when the check
  gets no answer, and when a renewal is a day late, which leaves six days. A login that breaks again is a new alert. A
  missing login has no file to tell one loss from the next, so a restart of the Monitor repeats its alert. A server that
  gives no answer for 30 minutes is an alert of its own. The Monitor's collector starts this check in snapshot mode,
  the production default. In legacy mode, which is for tests, it starts only when `/api/runtime/logins` is read.

| Code | Meaning | What to do |
| --- | --- | --- |
| `codex_account_login_expired` | The login ended, and no renewal was saved | Check the timer. Run the command once. If that fails, sign in again |
| `codex_account_login_rejected` | The provider refuses the login | Sign in again on that server |
| `codex_account_not_logged_in` | There is no login file | Sign in on that server |
| `codex_account_login_unverified` | No answer: Codex, its Node or the network is missing, or the disk is full | Fix the cause. Work still goes there if the provider's last answer accepted the login |
| `codex_account_renewal_failed` | A renewal is a day late, or could not start | Check the timer and the disk, and run the command once. The login still works until it ends. If a file in `.login-renewal` is damaged, sign in again and empty that folder |
| `codex_account_renewal_unknown` | The key was sent and no new login came back | Sign in again before the login ends. Until then it still works |
| `codex_account_unbound` | The server had this account, and its binding is gone | Restore the binding file |
| `codex_account_renewal_refused` | The new login does not have the shape of the old one | It stays in `.login-renewal/auth.json`. Compare the field names, then sign in again |
| `codex_account_server_silent` | Main gets no answer about the logins of that server | Check that the server is up and has the same release as main |
| `codex_account_login_changed` | Someone signed in during the renewal | Nothing: the new sign-in is used |

A new sign-in is checked at once and clears the state. Sign in under the renewal's lock, so that the two cannot overlap.
For account a:

```bash
mkdir -p -m 700 ~/.codex/.login-renewal && flock ~/.codex/.login-renewal codex login
```

For account b, put its Codex home in place of `~/.codex` and set `CODEX_HOME` to it.
