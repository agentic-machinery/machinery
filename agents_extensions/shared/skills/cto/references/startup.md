# Startup

Run in order before any dispatch, from the CTO workspace (or, before the workspace cutover,
the read-only primary checkout); scratch goes in the session scratchpad (`<scratch>`).
Commands below never rely on the working directory: `$LEARN_UKRAINIAN_PYTHON` is the
project interpreter the launcher exported, and the task store is `LU_TASKS_DIR`, else
`<state root>/batch_state/tasks`, where the state root is `LU_STATE_ROOT`, else the primary
checkout (`LEARN_UKRAINIAN_PRIMARY_REPO_ROOT`).

## 0. This skill is the entry point

The `cto` agent loads this skill at start; it replaces the lane-driver entry point. Before
the first dispatch load the rules: `/api/rules?scope=core&format=markdown`,
`/api/rules?scope=task:driver&format=markdown` (offline: `_load-via-api.md`) and
`model-assignment.md`, both in the installed release's `agents_extensions/shared/rules/`
beside the `lu_machinery` package.

## 1. Confirm the launch

Confirm this session used the host CTO launcher `lu-start-cto [a|b] [--here]`, naming the account.
Never print or suggest the repository launcher script in a handoff or message; it skips account choice.
If not launched this way, do not drive: write the handoff, record a
[ledger](learning.md) entry, and ask for or perform a relaunch through that launcher.

## 2. Read the handoff and the mistakes ledger

FIRST run `lu-driver-state render --lane cto` for open items and
`lu-driver-state check --lane cto`. The database is the CTO state.
Then read `.claude/epics-epic/DRIVER-STATE.md`, which holds only pinned provider facts.
Treat `UNOWNED`, `STALE` and `OVERDUE` findings as a worklist. Read the program and plan
first: the `operator_order` item and its child `goal` items. Use `lu-driver-state show <id>`
for their full history and links, then read standing orders, the latest `handoff_note`,
in-flight work, blockers and the mistakes ledger (every open entry and the last ten closed
ones, [learning](learning.md)). The database is the seat's handoff; the markdown file is
only a pointer ([handoff](handoff.md)).
Before restarting a lane or ordering an item, read its last state and linked PR or issue.
Honor shutdown orders; send stale-open items whose PRs merged to the tracker owner.
Owner replies come through the Jean channel and Fleet Comms.

## 2a. Read the journal, firing alerts and owner promises

SessionStart (on `startup` and `compact`) puts the Monitor steering snapshot in context; a
`MONITOR SNAPSHOT: unknown(reason=...)` line there, or a gate stop line, is read and acted on
first. The snapshot only points: the reads below are the evidence.

Before any dispatch, read what happened and what is owed. A read that fails, returns
`availability` other than `available` or `status` other than `ok`, or shows `heartbeat: false`
is unknown, never empty or "nothing firing".

1. Journal, all projects, last 24 hours:
   `curl -sS "http://127.0.0.1:8765/api/journal?since=24h&limit=100"`. While `next_offset` is not
   `null`, repeat with `&offset=<next_offset>`.
2. Firing alerts: `curl -sS http://127.0.0.1:8765/api/ops/v1/alerts`. An `UnrecognizedAlert`
   row still needs an owner.
3. Owed to the owner: `lu-driver-state owner-wait list --json`, and the last seven days of
   decisions and notes, `curl -sS "http://127.0.0.1:8765/api/journal?type=decision&since=7d&limit=100"`
   and the same with `type=note` (paged the same way). A line that promises the owner something
   ("next:", "for owner review", "decisions I need from you") needs its delivery found, or an
   owner and a date.
   Before asking the owner, find every tracker item on the subject and read its history with
   `lu-driver-state show <ID>`. Read related journal entries and owner replies in Jean and Fleet
   Comms. If the owner already answered, record that answer on the ask with
   `lu-driver-state owner-wait answer <ID> --answer '<paraphrase>'`.
   Check for actions you can take without the owner. Take any authorized action that resolves
   the wait, and put the options that need no owner action first if a decision is still needed.
   Before listing owner waits, verify each live and close any satisfied wait. List all
   candidates in the relevant source before claiming an item is missing.
   When filing a new ask, use `owner-wait add --subject` with the same stable key any lane
   would use for that decision, such as `machinery#12/merge-grant`. If it reports an open ask,
   read and use that item.

Each `incident` entry kind, daily error digest (whatever its entry `type`, `incident` or `note`;
all parts of one day are one kind), firing alert and undelivered owner promise that no open
tracker item, issue or live task names becomes a task or issue in this session: search open
issues for the root cause and add to a match, else `lu-driver-state add --lane cto` with an owner
and a done condition, and an issue for code work.
The first cycle report states the three reads.

## 3. Resume exactly the named rollover

Resume only the lineage and rollover the launch prompt or newest handoff names, never one
chosen by title, with the `thread-rollover` skill (`references/resume.md`). A failed
confirmation means stop and reread the handoff; never guess answers. Leave every other
rollover candidate alone; archive one only through the `thread-rollover` skill.

## 4. Identity and inbox

`claude-cto` is the one durable CTO recipient: every worker, keeper and tool addresses it,
and the authority service refuses any publication to `claude-cto-<anything>`. Your session
identity `claude-cto-<session id>` is only the consumer identity: pass it as `--worker-id`
when you claim and acknowledge, never as a recipient and never to workers as an address.
The default drain covers `cto`, `epics` and `claude-cto`.
`claude-epics` (`lu_machinery/config/area_assignments.yaml` `epics.slots`) is the epics lane's
slot. Inspect it first with `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.fleet_comms backlog`.
While no epics lane driver other than this CTO session holds the epics stream lease
(`/api/session-streams/v1/status/{stream_id}`, `docs/runbooks/session-streams-monitor-api.md`),
the CTO is that slot's ordinary consumer: drain `claude-epics` exactly like `claude-cto`, with
your session identity as `--worker-id`. Such a claim or receive replay never returns a launcher
supervisory request: the authority filters legacy supervisory mail out of claims and replay on
every recipient except `supervisor:epic:<number>` (`lu_machinery/fleet_comms/authority.py:1603-1626`)
and refuses new supervisory mail to ordinary recipients (`authority.py:2330-2332`). When another
epics lane driver holds the lease again, stop draining `claude-epics` and hand its ordinary drain
back to that driver.
The Fleet authority service admits every exact recipient, even where a convenience CLI
lists fewer. For each message run the authority-delivery procedure in
`docs/runbooks/driver-seat-cli-move.md` § 5: claim, read the body, reconcile prior effects,
apply or refuse, record the outcome, then ack with the returned fence. Never ack or consume
a supervisory request: it belongs to the launcher and its watcher
(`docs/runbooks/session-supervisor.md`).

Deliveries queued before this rule sit at old `claude-cto-<id>` names and stay claimable.
Once per session, list them with `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.fleet_comms backlog` and drain
each such name the same way (claim with `--recipient <old name>`, your own `--worker-id`).
Do not publish to an old name and do not tell a worker to.

## 5. Re-arm and cycle

Before re-arming, and before the first dispatch of the session, list every task
record whose id starts with the predecessor session's prefix (for example
`ls "<task store>" | grep '^cto-<prefix>-'`, then
`"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.dispatch status <id>` for each). Reconcile that
list against the handoff note, and read the latest notes on the top operator order. The
handoff list is a snapshot; the task records in the task store are the source of truth.

Re-arm in the background `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.dispatch wait <task-id>
--run-nonce <nonce>` for every live worker and any PR watcher the handoff names, then run the
first [cycle](cycle.md).

## Orders to lanes

Through Fleet Comms, never chat: publish an ordinary message to the lane's registered slot
(`docs/runbooks/driver-seat-cli-move.md` § 5).
