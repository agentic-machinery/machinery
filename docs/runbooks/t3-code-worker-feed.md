# Show dispatcher workers in T3 Code v0.1.18

Installation starts nothing. Enable this only through the infrastructure role on
a local Fleet authority. Dispatch works independently of the feed. A trial needs
a scratch authority, synthetic v2 tasks, an isolated T3 home and a **throwaway
Git repository**. T3 can change Git settings. Never register a working checkout.

## Read and reply

A title names the project and then the work: `Machinery: Alarms for disk and
memory`. The words come from the first `# ` heading of the order, cut at a word
to 40 characters. A running worker shows nothing else. `asks`, `waits`, `failed`
or `done` stands in front when it applies. Rows that ask are pinned. T3's own
completion badge describes the last composer turn.

Titles and notifications can leave the host. The dispatcher writes into each
new record what the app may show, `app_shows`: `text` or `state`. A run with
`state` reads `Private project: review`, with up to three approved work words
from the task ID, and shows no log. One function answers for titles and logs,
`answer` in [`shown.py`](../../lu_machinery/dispatcher/shown.py). It says `text`
only if all of this holds:

- The project is public in `lu_machinery/config/fleet_repos.yaml`, or it is
  `infra-private`. The same goes for every card: the one in the order, the one
  given with `--task-card`, and the card of the author's run for a review. A card
  that cannot be read makes the run `state`.
- The run has no private data class. A run without any class can show text. If the
  record holds two different classes, the run is `state`.
- Every staged result comes from a public run that may show text itself. A file
  from `--input`, or one laid into `.inputs` by hand, makes the run `state`.
- A continued run continues one that may show text.
- The starter did not ask for `state`. Use `--app-shows state` for work with
  private material in a project that would show text, also with `continue`. No
  flag asks for more. A repeat with this flag also closes the run that it joins
  or finds: a waiting or prepared start, or the worker that the same relayed
  request started before.

A private result that is staged during the run turns it to `state` for good. A
record without the field, or with an unknown value, is `state`. The field changes
nothing else about a run. When a listed run turns to `state`, the next pass takes
the words out of its title, also in T3's archive. The `text` heading of an order is also checked word by
word. It is dropped whole, leaving `Machinery: review`, if it holds any of these:

- a secret, a mail address, a link or domain, or a slash, backslash or tilde
- more than six digits, also grouped as in a phone number or a date
- the name of a private project, or a run user from the
  [private names file](../../lu_machinery/opsec/needles.py)
- anything the private publication rules refuse, on a server that has them

If a list cannot be read, no primary checkout is configured, or the order does
not match its record yet, the heading stays back and the feed tries again on
each pass. A finished run whose order is gone keeps the short form. Restart the feed after
changing the project list. Keep the T3 project and environment names neutral
too.

**Coordinators above their workers.** Pin each coordinator conversation once in
the app. The feed needs no setting for this. T3 lists pinned rows first and puts
a new pin on top, so a worker that asks stands above the coordinators and
running workers stand below. The feed does not place a worker under its own
coordinator. T3's experimental thread groups (Labs) might allow that. They are
untried here.

- A worker is listed once its record shows a process. A start that the dispatcher
  refused or put off is not listed, whatever the reason. If it begins later, it
  appears then. A run that began and failed is `failed`, also when it broke while
  its place was set up. A record without the field `pid` counts as begun. Rows of an
  older map that never began are archived in the first pass.
- No state word means the dispatcher reports a running worker. `waits` includes
  settlement, missing or damaged records and unknown states.
- `done` requires an explicit successful result and finish time. It settles
  after ten minutes. `failed` settles after the next recorded open.
- Everything live is always listed. Of the last 2 hours the list keeps the 20
  newest failed and the 30 newest finished workers. Section `t3_worker_feed` of
  `fleet_communications.yaml` holds these numbers. Restart the feed after a
  change. Cancelled workers are not listed, nor is a failure whose same task ID
  runs again or has since succeeded.
- The feed archives its own rows that fall out and deletes none. They stay out,
  also when a place becomes free. A worker whose record vanished without a
  result counts as live and shows `waits`.
- Send `state` to see the exact state. The answer leaves the server, so the task
  number and up to 12 lines and 2,000 characters of stdout follow only for a run
  that may show `text`. While the project list cannot be read, no run may. The
  provider reads a bounded tail, drops a partial first
  line and uses the machinery secret redactor before shortening. Treat the
  result as private.
- Other composer text goes to Fleet as information from **owner's app, not
  verified**. It grants no approval. `delivered` means Fleet accepted the mail.
  The worker reads it on its next drain. `this worker has ended` means this
  run can no longer receive mail. For `unavailable`, check the local stores
  and provider. An immediate identical retry after a failed, interrupted or
  cancelled turn reuses the first message's delivery key. A new send after a
  successful turn is a new message.

## Configure one server

Use a private directory outside the project for the durable JSON map and its
lock. Give both processes the same absolute map path (`MAP`), T3 database
(`DB`, the server's `userdata/statev2.sqlite`) and local Fleet directory
(`FLEET`, containing `comms.sqlite3`). Both must resolve the same configured
dispatcher task store. The provider needs read access to existing task locks
and stdout logs. It publishes only through Fleet's authority service.

Register `acpRegistry_worker` under T3's `providerInstances`. The driver is
`acpRegistry`, display name `Worker`, source `local`, custom model `watch`.
Set `config.commandPath` to the installed machinery Python executable and
`config.commandArgs` to the following arguments, substituting the absolute
paths before registration.

```text
-I -m lu_machinery.fleet_comms.t3_worker_feed acp --state "$MAP" --database "$DB" --root "$FLEET"
```

Use a dedicated disposable project ID (`ID`), the local T3 port (`PORT`) and
a private file (`TOKEN`) containing an already authorized
[local MCP client token](https://github.com/pingdotgg/t3code/blob/v0.1.18/docs/user/outside-agents.md)
with permission to create and organize Worker threads. Only the polling process
needs this file. Supervise one instance per server.

```bash
"$LU_PYTHON" -I -m lu_machinery.fleet_comms.t3_worker_feed run \
  --state "$MAP" --database "$DB" --root "$FLEET" \
  --project "$ID" --port "$PORT" --token-file "$TOKEN"
```

The loop polls the hot task directory at the Fleet seat wait interval
(`seat_wait.poll_interval_seconds`, also the MCP timeout). It opens only records
that are recent, unfinished in its own map, or missing from the dispatcher's
index of settled records. If that index is missing or old, or the directory
cannot be listed, the loop finds no new workers and prints `worker feed
incomplete, retrying`. The rows that it has are kept. The next start of a worker
renews the index. The loop checks the archive for missing tracked runs and looks
for unexpired queued or claimed questions without consuming them. T3 launches
are idle. Each composer turn starts a short
ACP handler. The provider uses the active run's original web or mobile message,
ignoring ACP prompt instructions. No model is needed.

## Recover or switch off

The first pass after an upgrade renames older rows once and keeps their
conversations. Preserve the map, project, T3 home and authorization across restarts. The map
records each launch intent before the request. An unanswered request is repeated
until T3 answers, also for a run that has ended, and its row is then archived.
T3 v0.1.18 returns the same thread for a repeated ID, also when it is archived.
It scopes retry IDs to the client session. Resolve outstanding launches before rotating that session.
If the map is lost, stop the feed and restore it from backup before restarting.
A wrong reply, missing database or failed call yields an incomplete cycle.
Check local permissions, the token, the project and T3 availability. Never
repair a row by matching a title.

The feed reads v0.1.18's thread, message and run projections in read-only mode.
It uses the recorded open time because the read watermark can change on rename.
All T3 changes use MCP. Before an upgrade, repeat the isolated trial including
an open after failure, a lost reply, a repeated launch of an archived thread and a
restart.

To switch off, stop supervision, wait for the polling process to exit and run
the same command with `off` in place of `run`. It disables replies in the map,
unpins and settles the tracked rows. Exit 3 means cleanup is incomplete.
Restore local access and retry. After exit 0 disable the Worker provider.
Keep the map for re-enabling.
