# Account Watch Runbook

`lu_machinery.fleet.account_watch` monitors every subscription pool in the routing budget and
starts prepared readers and writers throughout the week. It runs every ten minutes from
`learn-ukrainian-account-watch.timer`, after the sample that `learn-ukrainian-quota-history.timer`
collects in the same minute, using cached Monitor readings and local history only.

The same unit then runs `lu_machinery.dispatcher.prepared_work sweep`, which releases work handed in
with `dispatch --when expiring`. If either command fails, the unit fails. The alerts for failed units watch
system units only, so check a user unit with `systemctl --user status`.

## Install

The unit starts workers, so it has neither `NoNewPrivileges` nor `RestrictAddressFamilies`. The
quota-history unit keeps both, which is why the watch is not a step of it. Remove an
`ExecStartPost` line with `account_watch tick` from an installed quota-history unit first: two ticks
in one minute would wait for each other's lock.

```bash
for unit in service timer; do
  sed "s#@REPO_ROOT@#<deployed-checkout>#g" packaging/systemd/learn-ukrainian-account-watch.$unit \
    > ~/.config/systemd/user/learn-ukrainian-account-watch.$unit
done
systemctl --user daemon-reload
systemctl --user enable --now learn-ukrainian-account-watch.timer
systemctl --user list-timers learn-ukrainian-account-watch.timer
```

To stop it, disable the timer. The kill switch below stops new starts without touching the unit.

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
oversized jobs. For each job it tries compatible accounts in the order of
[the account rule](claude-account-routing.md#reading-the-routing-view): earliest reset first, but an
account that is `too_fast` comes after a sibling that can take the job. Dispatch checks the open issue and dependencies
again with `--worklist-start`. It chooses the server, honors earlier admission tickets and applies
the load limit. With `--no-queue`, a refusal leaves the job on this list alone. A proven refusal
leaves room for later jobs on the same tick.

A refusal that names the job itself is permanent: a bad brief, option or owned path, a closed or
unusable card, a model the catalog does not allow, or a missing safety boundary. The watch sends
`claude-cto` one notice with the reason and passes the job over on that account until its allowance
resets. Later jobs can still start. `status --json` lists these jobs under `permanent_refusals` with
the account, reason and reset time. To try one sooner, repair the cause, then remove the job and
enqueue it again. The next tick after a reset or a removal drops the old record.

Every other refusal is tried again on the next tick: capacity, load, pace, placement, an account
fault, a live writer on the same paths, an open dependency, a Git or GitHub failure, or an unknown
cause. Exit 2 alone does not make a refusal permanent, because a Git failure exits 2 as well.

The watch reserves each attempt before invoking dispatch. A writer reserves its paths and generated
companions. Another writer in the same repository must avoid those paths, their parents and their
descendants. Dispatch also checks other live writers at admission.

## Recover an interrupted start

Use `status --json` to inspect `dispatches`. Each tick checks the dispatcher record by task ID
and run nonce when known, even after a restart or allowance reset. A `launching` entry reserves
the account for the two-minute dispatch timeout. If the next check still cannot confirm or rule
out a start after that limit, the watch sends one notice to `claude-cto` and the job's coordinator.
It retries any missed recipient while the attempt remains unresolved. For older readers without
a saved owner it uses the matching original queue entry if available.

An overdue request appears under its task ID with the original account in `pool`. The account
can take unrelated work. The original item ID and overlapping writer paths stay reserved across
all accounts, even if the entry expires or is removed. A separate `timeout_uncertain` receipt
from an explicit dispatcher timeout still holds the pool as well.

Check the task ID in the notice against the dispatcher record. Only a provider start counts. The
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
  two minutes per dispatch attempt. The packaged unit allows each of its two commands eight minutes.
- Ordinary jobs must fit above the protected balance. In the last 24h before a reset, jobs must
  leave more than 5% of the window after projected burn. Only in that final day does the watch
  skip an account whose current workers could use all its spendable balance before reset.
  In the last 2h only a job of at most 20 minutes may start, while more than 3% would be left. Nothing starts in
  the last 20 minutes. A job is passed over unless its own estimated use (1.5 points per hour, Codex 2) leaves
  more than that 5% or 3%. A reserve larger than 1% raises both limits by the difference.
- A confirmed start holds the pool for the job's maximum duration plus 20 minutes. If proof
  arrives late, the hold runs from the provider's recorded start, alongside any newer reservation.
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

The Grok account serves the Grok bot and, once the catalog has the observed name of [Grok 5](grok-5.md), the fleet.
Until then no work runs on it and it is only watched (`subscriptions.watch_only_pools`): none of the notices above, but
one message to `claude-cto` per weekly window when the forecast on the pages says that its allowance ends more than a day
before the reset. An unreadable reading sends nothing. After that it is a pool like the others.

pp/h is percentage points of the weekly allowance per hour. The thresholds are constants in
`lu_machinery/fleet/account_watch.py`.

## Claude sign-ins

The same ten-minute timer and command cover both Claude subscription accounts, even while idle. Each
server needs the Claude CLI in the timer's search path, write access to its own account directories
and enough time to finish the exchanges. Allow at least eight minutes for a stop. Never run a manual
renewal or test against an owner's login. Use the synthetic timer and worker fixtures.

- A new login lasts eight hours. Renewal starts with one hour left, allowing six scheduled ticks.
  A failed start with an unambiguous expired session gets one fresh admission on the same account
  and server. An attempt that has done work is never replayed automatically.
- Reading and writing tasks see only the current access record and its plan. The timer alone renews
  the login. It takes a Linux write lease on a new, empty file before the exchange, so a CLI retry
  waits for verification. A rejected exchange leaves no usable replacement. A missing or unreadable
  view needs investigation. Check filesystem lease support and account directory permissions.
  Never populate the view by hand.
- When upgrading from fixed access, drain old tasks before resuming the timer. If a consumer account
  is blocked by policy files, keep it idle. Verify the owner, organisation, subscription and incident
  inventory first. Privately quarantine only the five confirmed incident cache files for account b.
  Stop on unexpected entries or a managed plan. Leave the login, settings, journal and recovery
  state intact. Confirm two consecutive writes and a read, checking for new policy state after each.
- The timer locks the account directory, checks the account and plan, and uses Claude Code's
  [noninteractive login exchange](https://code.claude.com/docs/en/env-vars) in a private recovery
  directory. It saves only a newer login with the same owner, plan and scopes. A later tick can finish
  saving an interrupted exchange. An uncertain key is never sent twice.
- The Monitor lists the peer's Claude accounts alongside Codex. The end it shows is that of the sign-in, which the Claude
  CLI names, and not that of the eight-hour access. Both use the same incident tracker
  and notification delivery. An expired, missing or rejected login needs a new sign-in. For
  `claude_account_renewal_unknown`, let the next tick recover the result. If it persists, arrange a
  new sign-in before the displayed end. Leave the journal and recovery directory intact.
  For `claude_account_renewal_late` or `claude_account_renewal_failed`, check the timer, CLI availability
  and account directory permissions. For `claude_account_renewal_refused`, check the account binding
  and plan. Never copy a replacement over the login by hand.

## AGY and Grok sign-ins

AGY is Google's app. Each server has its own sign-in for account a (`AGY` on the page) and, where the
[binding](agy-accounts.md) names one, for account b (`AGY b`). Grok is asked on main only, where its sign-in is.

- **Check.** About every ten minutes each account is asked for its usage on its own home (`agy usage --json`), and Grok for
  its models. That uses no model. Neither tells when a sign-in ends, so the page shows no end.
- **Never there.** A server without the account has no row and raises no alarm. For account a that means that AGY never
  kept anything in the home of the user, for account b that there is no binding. An account that the Monitor has seen on a
  server and that is gone is a fault.
- **Alarm and page.** As for Codex, below. A lost Grok sign-in is told too. It is on the Monitor's first line only
  while the catalog opens a Grok model. Grok is then asked once an hour and its answer is kept until the next check, so
  a check without an answer is an alarm after 90 minutes, not 30: one failed check alone rings none.

| Code | Meaning | What to do |
| --- | --- | --- |
| `agy_account_not_logged_in` | There is no login file | Sign in: start `agy` on that server, for account b with `HOME` set to its home |
| `agy_account_login_rejected` | AGY itself says that it needs a new sign-in | The same |
| `agy_account_unbound`, `agy_account_binding_missing` | The server had this account, and its home or binding is gone | Restore the binding file, or sign in |
| other `agy_account_*` codes | The binding, the home or the login file is not as [the rules for account b](agy-accounts.md) want it | Correct what the code names |
| `grok_not_logged_in` | Grok says that nobody is signed in | Sign in: `grok login` |
| `probe_failed`, `probe_timeout`, `unreadable_status`, `*_cli_not_found` | No answer, so nothing is known about the sign-in | Run the check above by hand and fix the cause |

## Codex sign-ins

The provider accepts a Codex renewal key once. If a run uses it and the renewed login is not saved, the account is
signed out. So dispatched runs cannot renew (`codex_accounts.NO_RENEWAL_ENV`), and one command per server does it.
A timer runs it every ten minutes as the user who owns the logins, on every server that has one:

```bash
.venv/bin/python -m lu_machinery.agent_runtime.codex_accounts renew
```

It must be a system unit with `User=`: the alerts for failed units (`SystemdUnitFailed`, on other servers
`RemoteHostSystemdUnitFailed`) watch system units only. The unit needs access to the provider and to the account's Codex
home. A renewal that is cut off can lose the login. So a stop must wait for it: set `KillSignal=SIGCONT`, which ends
nothing, and a stop timeout of at least eight minutes.

- **Renewal.** A login lasts ten days and is renewed when seven are left. Codex renews a copy in a new private folder
  `.login-renewal-*` in the account's Codex home, and the result replaces `auth.json` only when it is the same login with
  newer tokens. The key is sent only right after the provider answered a check, so an outage just means another try in ten
  minutes. `.login-renewal.json` names the key by a checksum, the folder and the process, so the next run saves what a
  killed one left.
- **Unknown outcome.** If the key was sent and no new login came back, the key may be spent. It is not sent again until
  the last day of the login, because a second use could end the login that still works.
- **Exit code.** The command ends with 1, and so the unit fails, only for a fault that the alarm below cannot see: a
  renewal that could not start. The output names each account with its end, the state of the login (`code`) and of the
  renewal (`renewal`).
- **One round.** About every ten minutes main's Monitor checks its own logins and then asks each placement server for the
  state of its logins (`logins`: labels, dates and codes of Codex, Claude and AGY). These answers feed the alarm, the page
  and the first line. A server of an older release is asked `codex_logins`, which knows Codex and Claude only. A reading
  that is older than 20 minutes is shown as unknown (`reading_too_old`), also when nothing collects new ones any more.
- **Alarm.** `claude-cto` gets one message per account, server and problem, with the time it began: at once, or after 30
  minutes when a check or a whole server gives no answer. No answer does not end a problem: only an answer about that
  login does. A login that breaks again is a new message, and a message that could not be sent is sent later. When
  nothing tells since when (a missing login, a silent server, a full disk), a restart of the Monitor can repeat the message.
  Only the collector of the installed Monitor sends messages: a test, or a Monitor that runs from a checkout or in legacy
  mode, sends none. In legacy mode, which is for tests, the Monitor asks only when `/api/runtime/logins` is read.
- **Before the end.** `claude-cto` also gets one message when a known end is 24 hours away and one at 2 hours, for each
  account and server. A renewal in between names another end, so then nothing more comes. A login that the timer renews
  gets there only when the renewal did not happen. The eight-hour access of Claude is announced only at 2 hours, only
  when its renewal has a problem, and by that name: the timer needs a look, and nobody has to sign in for it alone.
  AGY and Grok tell no end, so for them only the alarm exists.
- **Operator email.** The installed collector also uses the standalone Signals email for the seat listed under
  `owner_sign_in_seats` in `health_round.yaml`. The CTO service's saved provider and account select the login on
  main, even when the seat has stopped. If the selection is unreadable, the collector covers both Claude accounts
  on main. A failed or missing sign-in, a failed or late renewal and each due reminder get their own message.
  An unanswered probe alone leaves the previous incident open. Other accounts and dispatched turns use the inbox.
  The email gives the page label, server, UTC time and next step. For a missing login the time is the first
  observation. For a reminder it is when the end came within the stated window.
- **Delivery.** The collector keeps the current incident and reminder receipts in its shared Monitor state.
  A restart preserves them. Recovery clears the problem and a new end starts a new pair of reminders.
  The Subscriptions page shows when owner email is unconfigured or refused. Check the collector's private Signals
  SMTP settings and the provider's acceptance. The collector retries a definite failure on the next reading
  while the warning is due. If the page says “unconfirmed”, check the operator inbox and mail provider first.
  The collector reserved the attempt but could have lost the reply, so it avoids a duplicate. “Unavailable”
  means the collector could not safely read or record delivery state. Check the Monitor state directory and
  its permissions. Use the sign-in instructions below whenever the login itself needs repair.
- **Placement.** A server offers a Codex subscription only while its login has not ended and the provider accepted it
  when it last answered. It reads the kept answer and never waits for the provider. An outage takes no account out. A new
  sign-in is offered after the next check, so within ten minutes. An updated server needs its first check too: until then
  it offers no Codex subscription.
- **Check.** Codex asks the provider for the account's usage with the login. That uses no model and cannot renew. Main's
  Monitor and the command above do it about every ten minutes. Checks and
  renewals of one login take turns. The answer is kept in `.login-proof.json` beside the login and counts only for exactly
  that file. Codex runs on a copy of the login in a new private folder `.login-check-*`, also there, without the settings
  of that home. The folder is removed right after the check.
- **Folders that stay.** Only a folder that this code made is ever removed. A killed check, or a renewal that was killed
  before it wrote its record, leaves its folder. It can be deleted by hand while the login works.
- **Page.** A login is signed in only when the provider accepted it. An ended one, a missing one and one that the
  provider refused (401 or 403) are signed out. A check without an answer (network, time limit) is "unknown". Every
  login shows the end that it names itself, also after that end. When there are other servers, each has its own line, and
  an account that only they have gets a row at the end of the table. A
  login that only a person can repair also leads the Monitor's brief.

| Code | Meaning | What to do |
| --- | --- | --- |
| `codex_account_login_expired` | The login ended, and no renewal was saved | Check the timer, run the command once. If that fails, sign in again |
| `codex_account_login_rejected` | The provider refuses the login | Sign in again |
| `codex_account_not_logged_in` | There is no login file | Sign in |
| `codex_account_login_unreadable` | The login file is damaged, or not private | Compare its owner and mode (`0600`), then sign in again |
| `codex_account_login_unverified` | No answer: Codex, its Node or the network is missing. Or the disk is full, and an acceptance could not be kept | Fix the cause |
| `codex_account_renewal_failed` | The renewal could not start, or its record or folder cannot be read | Check the disk and the rights of `.login-renewal.json` and the folder it names, then run the command again. If the record is damaged, sign in again and delete it |
| `codex_account_renewal_unknown` | The key was sent and no new login came back | Sign in again before the login ends. Until then it still works |
| `codex_account_renewal_refused` | The new login does not have the shape of the old one | It stays in the folder that `.login-renewal.json` names. Compare the field names, then sign in again |
| `codex_account_renewal_late` | The login has less than six days left and was not renewed | Check the timer, run the command once |
| `codex_account_unbound` | The server had this account, and its binding is gone | Restore the binding file |
| `codex_account_server_silent` | Main gets no answer about the logins of that server | Check that the server is up and has the same release as main |
| `codex_account_renewal_busy` | The Codex of a killed renewal still runs | Nothing: the next run goes on |

A new sign-in clears the state. Sign in under the login's lock, so that no renewal overlaps, and run the command above
right after it. For account a:

```bash
flock ~/.codex codex login
```

For account b, put its Codex home in place of `~/.codex` and set `CODEX_HOME` to it.
