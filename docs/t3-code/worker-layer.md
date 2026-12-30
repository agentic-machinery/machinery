# Placed workers as conversations in T3 Code

A worker on the second server can be shown as its own conversation in T3 Code v0.1.18. For a run with a public data
class in a project that the settings name, the conversation shows what the worker says and which tools it uses. For
every other run it shows only the state. Stop ends the worker. The setting is off by default. Card: machinery #4063.

## How it works

The dispatcher starts, watches and settles the worker exactly as without T3 Code. Three parts are new, all in
`lu_machinery/dispatcher/t3_backend.py`:

1. The worker's supervisor asks T3 Code for a conversation beside the running worker. It uses one key for each launch,
   so a repeated request finds the first conversation. After each answer it asks T3 Code for the conversations of that
   key. It repeats the request every ten seconds until there is exactly one, and that one is ours. Then it notes which
   conversation that is.
2. T3 Code starts a small program, the connector, for that conversation. It waits for the supervisor's note, so no other
   conversation can show or stop the worker, even if somebody types the same order there. Then it reads the run's own
   output files and remembers how much it has shown.
3. If T3 Code has recorded a Stop, the connector leaves one file. The supervisor sees it within a second or two and
   ends the worker with all its commands. The seal, which the peer writes after the worker's last process, then names
   the Stop. The dispatcher believes only the seal, never the worker's output, and records `cancelled` with the error
   `stopped_in_app`. A read-only run that was stopped before its boundary wrote a receipt is cancelled as well.

Nothing else travels from T3 Code to the worker. This differs from the first draft (#4101), where the first prompt
released the worker and a lost connection meant Stop. There, a crash of T3 Code would have ended every worker.

## Switch it on

The peer's state root is the `state_root` in the placement settings of the second server.

1. Create the folder `<state root>/t3` with mode 0700.
2. In T3 Code, add a project for the workers with an empty folder that is not a Git repository. T3 Code then makes no
   checkpoints there.
3. Connect a local MCP client to T3 Code with full access and store its access token in a file with mode 0600. A token
   from `t3 auth session issue` does not work here. The access lasts 30 days.
4. In T3 Code's settings, add the provider instance `acpRegistry_dispatch` with the driver `acpRegistry`, the source
   `local`, the release's Python as the command and `-I -m lu_machinery.dispatcher.t3_backend <state root>` as its
   arguments. List the ordered models as custom models.
5. Write `<state root>/t3/settings.json`:

   ```json
   {"port": 3773, "token": "/path/to/token", "project": "<project id>", "tasks": ["trial-*"],
    "words": ["https://github.com/<owner>/<repository>.git"]}
   ```

`tasks` lists patterns of task IDs. Only matching orders get a conversation. `["*"]` means every order. Remove the file
to switch it off. Workers that already run keep their conversation.

`words` is the one list of projects whose text may stand in the app, by the origin URL that the dispatcher records for a
run. Without it no text is shown. The [next section](#which-text-may-stand-in-the-app) has the rule.

T3 Code's service needs to run as the user of the workers, read `<state root>/runs` and write `<state root>/t3`. The
state root must not lie below `/tmp` or `/var/tmp` if the service has a private one.

## Which text may stand in the app

Decided by claude-cto on 30 December 2026: text of workers in the owner's own projects may stand in the owner's app, only
on our server and only in that app. Titles are neutral and secrets are cut out. A run whose class is not known shows its
state only. Stop works the same way for all of them.

| Run | In the app |
| --- | --- |
| It states a data class that begins with `public-`, and its project is in `words` | text |
| It states no data class, or another one | state only |
| Its project is not in `words`, or there is no list | state only |
| It carries a staged input, or continues an earlier session | state only |
| Its record cannot be read | state only |

Today the dispatcher takes `--data-class` only for the Savant test route, so no Claude or Codex order states one and
every run shows its state only. A separate change has to come first.

A provider can cut a secret into pieces and send them one after the other. The connector therefore looks at each message
together with the last messages before it, up to 4096 characters, starting at each of them. If they look like a secret
together, the last one is not shown. The connector keeps these words beside the saved position, so another connector
goes on with them after a restart. Pieces with other words between them are not recognised.

The supervisor decides once, before the worker starts. A project changes its place through the list alone. The names of
private projects stand in the settings of the server and never in this repository. Test:
`test_only_words_that_are_known_to_be_allowed_reach_the_app`, one case for each row.

## Who can reach the access and the Stop files

Decided by claude-cto on 30 December 2026: the same user is accepted, as it is today. T3 Code, its access token, the
Stop files and the workers belong to one user. A write worker has no sandbox, so it could read the token, use T3 Code or
write a Stop for another run. It can already do as much to other runs through the dispatcher's own files. No file gets
wider rights than the folder's 0700 and the files' 0600. A read-only worker runs in its boundary and reaches none of
them. A stronger separation is on the list for the security work after 4 January 2027.

## What happens when something fails

| Case | Result |
| --- | --- |
| No settings file, or the order matches no pattern | Direct start. Nothing changes. |
| Settings unreadable, or a provider other than Claude and Codex | Direct start. The worker's stderr names unreadable settings. |
| T3 Code is down | Direct start. The conversation appears once T3 Code answers. |
| The answer to the request is lost | The same request again. One conversation, one run. |
| T3 Code's access cannot be read in the way of v0.1.18 | Direct start without a conversation. The worker's stderr says so. |
| An answer of T3 Code names another conversation | It is not believed. The supervisor asks again, and the connector finds its worker without that answer. |
| T3 Code does not prove which turn is running | The worker is shown. A Stop is not believed, and the conversation says to use the dispatcher. |
| Somebody types a worker's order into another conversation | That one says that no running worker belongs to it. |
| Model or sign-in is not the ordered one | The launch is refused: `t3_model_mismatch` or `t3_account_mismatch`. An alias and its catalog name are the same model. An order without an account name has to use the host's own login. |
| T3 Code stops or crashes | The worker runs on. After its restart T3 Code continues the conversation by itself. |
| T3 Code crashes more than three times in five minutes | T3 Code waits for a message. Any message continues the display. |
| The connector is killed between saying a message and noting it | That one message is shown twice. |
| Somebody types a message | The worker does not get it. The conversation says so and goes on. |
| The second server restarts | The unit is gone. The conversation says that the worker has ended. The dispatcher settles the run as before. |

A place is free again only when the dispatcher has proved the end: the unit is inactive, its control group is gone and
its seal is present. A Stop in T3 Code changes none of these steps.

A Stop is told apart from a typed message by T3 Code's own record. T3 Code cancels the turn in both cases, but it
records an interrupt request only for a Stop. It takes only an interrupt request of this conversation and this turn,
looks for it back to the beginning of the conversation, and ignores one that a retry took back.

A prompt does not name its turn, and an answer of T3 Code can be late. So the connector believes a turn only if its
newest message stands in the prompt and comes after the last message that was proved in this way. It asks until T3 Code
shows that, but not after the turn was cancelled. If the turn is not proved or the record cannot be read, the worker
runs on and the conversation says to use the dispatcher.

After a Stop the dispatcher settles the run as after `dispatch cancel`. It takes the end and the memory from the seal,
fetches the unfinished work of a write order, and reads none of the worker's other output. So neither a missing receipt
nor a very large output nor a full disk turns a Stop into a failure.

## The task record

Two pairs of the same live order, one started directly and one with a conversation: Claude Haiku 5.5 and GPT-6.2 Sol.
Each record has 102 fields at most. No field is missing with a conversation, and one is new.

| Fields | Direct and with a conversation | Why they differ |
| --- | --- | --- |
| `account_choice`, `agent`, `allowance`, `change_audit`, `change_audit_alert`, `claude_account`, `claude_account_source`, `codex_account`, `commits_ahead`, `deputy`, `effort`, `error`, `first_output_at`, `hard_timeout`, `head_sha`, `initial_response_timeout`, `initiator`, `job_shadow`, `launch_fallback_reason`, `launch_mode`, `launch_user_bus`, `log_compression`, `mode`, `model`, `never_started_reason`, `owned_path_grants`, `owned_paths`, `pace_override`, `placement_settings_file`, `placement_staged_digest`, `prompt_sha256`, `provider`, `provider_pgid`, `push_state`, `push_state_reason`, `remote_head_sha`, `repo`, `repository`, `repository_id`, `research_owned_paths`, `research_role`, `research_task_family`, `research_track`, `resolved_model`, `resolved_model_known`, `resolved_model_source`, `result_sha256`, `returncode`, `rules_seat`, `runtime_input_sha256`, `schema_version`, `server`, `silence_timeout`, `sources_mcp_call_count`, `status`, `task_cache_residue`, `task_scratch_bytes`, `task_scratch_disposition`, `task_scratch_disposition_reason`, `ticket`, `worker_memory_cap_bytes`, `worktree_base_ref`, `worktree_base_sha`, `worktree_dirty_on_exit`, `worktree_disposition`, `worktree_disposition_reason`, `worktree_remote_url`, `worktree_reserved_at`, `worktree_start_sha`, `worktree_untracked_only_on_exit` | same value | |
| `task_id`, `run_nonce`, `owner`, `pid`, `process_start`, `trace_id`, `span_id`, `worktree_branch`, `log_paths`, `prompt_file`, `result_file`, `placement_prepare`, `options` | differ | They name the run. In `options` only the task, trace and span IDs differ, in `placement_prepare` only the branch. |
| `requested_at`, `admitted_at`, `started_at`, `running_at`, `provider_started_at`, `last_output_at`, `provider_exited_at`, `settling_at`, `finished_at`, `duration_s`, `pool_shadow` | differ | Clock times. |
| `admission`, `placement`, `worker_memory_peak_bytes`, `worker_tasks` | differ | Load, memory and process counts at that moment. |
| `usage`, `session`, `write_boundary` | differ | Token counts by a few tokens, the ID, size and place of the provider's session, and the hash of a command line with the task's own paths. |
| `t3_conversation` | only with a conversation | `true` once T3 Code shows the run. The worker view (#4088) then leaves the run out. |

## Trials

Tried on 29 December 2026 on the second server with T3 Code v0.1.18 on a loopback port of its own. The dispatcher, the
user units, the sandbox and settlement were the real ones. The dispatcher's main side ran in a sandbox with a throw-away
repository. 14 live calls.

**Eight live workers, T3 Code killed.** Six Claude Haiku 5.5 and two GPT-6.2 Sol, each with one waiting command.

| Time | Event | Units | Conversations connected |
| --- | --- | --- | --- |
| 0.0 s | `SIGKILL` to T3 Code's server | 8 | 8 |
| 0.4 s | All connectors ended by themselves | 8 | 0 |
| 5.4 s | T3 Code runs again, started after a pause of 3 s | 8 | 0 |
| 9.6 s | Every conversation found its run | 8 | 8 |
| about 60 s | All eight done with the right answer, 84 to 88 s after their start | 0 | |

Each run had exactly one launch. A rehearsal with eight stand-in programs that print a counted line each second showed no
line twice and none missing.

**The end.** Both workers were in the middle of a shell command.

| Seconds after the action | Stop in T3 Code, Claude | `dispatch cancel`, Codex |
| --- | --- | --- |
| Command gone | 0.6 | 0.9 |
| Seal written | 1.7 | 1.5 |
| Control group gone | 1.8 | 1.6 |
| Record final | 3.1, `cancelled`, `stopped_in_app` | 1.7, `cancelled` |

**With stand-in programs on real units:**

- T3 Code was down at the start. The worker started after 3.4 s, no later than others. Its conversation appeared after
  T3 Code came back.
- An orderly restart of T3 Code. The worker ran on and the conversation continued.
- The first answer to the launch request was dropped. The second request found the same conversation.
- A message was typed while the worker ran, once queued and once as an interruption. The worker ran on. A Stop after that
  ended it.
- After the second round of the review: the ID that the supervisor derives is the one T3 Code gave. The turn was proved
  for the first prompt, for two typed messages with the same words and after a `SIGKILL` of T3 Code. A Stop after each of
  the two runs reached the worker.

### Write orders

Tried on 30 December 2026 on the second server with the repaired code, T3 Code v0.1.18 on a loopback port of its own and
a scratch repository. The peer, its user units, the providers, the settlement and the landing were the real ones. Main's
admission and mail were stand-ins. 8 live calls, at a load of 10 to 20 on 16 processors. The Stop was tried again after
the review's repairs, and its times are from that trial.

| Order | Direct | With a conversation |
| --- | --- | --- |
| Haiku with an Opus adviser writes and commits a file | done after 15 s, landed | done after 14 s, landed, one conversation |
| The same adviser order in the middle of an edit, six lines written | `dispatch cancel` | Stop in T3 Code |
| - seal written | 1.4 s | 1.3 s |
| - control group gone | 1.5 s | 1.4 s |
| - record final | 1.8 s, `cancelled` | 2.0 s, `cancelled`, `stopped_in_app` |
| - the peer's checkout gone | 4.7 s | 6.5 s in the first trial, see below |
| - saved for the coordinator | its commit and the six uncommitted lines | its commit and the six uncommitted lines |
| Codex (GPT-6 Luna) writes 14 lines, `SIGKILL` to T3 Code after the fourth | not run | worker ran on, one launch, done after 74 s, 14 lines landed, one conversation that went on by itself |

The records of the two finished adviser orders have the same fields but one, `t3_conversation`. The values that differ
name the run, its times or its load. After a Stop the record also holds memory and process counts, which the dispatcher
takes from the seal.

In the second Stop trial the checkout was collected only after a repair by hand. The worker had counted `..` wrongly and
made an empty folder beside its own run. The peer's list of runs is invalid while such a folder is there, so main
collected nothing from that server. This is older than the conversations and happens without them too. After the folder
was removed, the next pass saved the commit and the six uncommitted lines.

## The second vote

The council's second vote on 29 December 2026 was no. This is what became of each point.

| Point | State | Proof or source |
| --- | --- | --- |
| Blocker 1: write workers share the user of T3 Code's access and the Stop files | decided otherwise by claude-cto | [Who can reach them](#who-can-reach-the-access-and-the-stop-files) |
| Blocker 2: an order with an adviser is refused | repaired | `test_what_the_dispatcher_really_starts_passes`, and the live adviser orders |
| Blocker 3: text of private projects | repaired as claude-cto decided, read strictly by turn-t3-lead3: no stated class, no text | [Which text](#which-text-may-stand-in-the-app), `test_only_words_that_are_known_to_be_allowed_reach_the_app` |
| Names, e-mail addresses and paths in the text of a listed project | decided otherwise by claude-cto | Secrets are cut out, other words of a listed project are shown |
| The start is not read back after a lost answer | repaired | `test_a_start_is_repeated_until_one_conversation_is_read_back` |
| T3 Code might open two conversations for one key | not true | T3 Code v0.1.18 makes the conversation's ID from the client and the key: `launchCommandId` in `apps/server/src/mcp/threadAccess.ts` |
| A second launch after a failed Claude sign-in has a second conversation | accepted by turn-t3-lead3 | Two launches are two runs. The first conversation shows its end. |
| Stop is taken from the last 20 items without the conversation's number | repaired | `test_a_stop_is_found_wherever_it_stands_and_only_this_one` |
| A file that vanishes during the search | repaired | `test_files_that_go_while_it_searches_do_not_hide_the_worker` |
| A read-only run stopped before its receipt is invalid | repaired | `test_only_a_stop_changes_what_a_run_does_and_how_it_settles`, case `stopped-early` |
| A Stop is believed from stderr | repaired | The same test, case `lookalike`, and `test_the_seal_names_a_stop_only_if_there_was_one` |
| The default Claude order is not checked for its account | repaired | `test_the_default_claude_order_runs_on_the_hosts_own_login` |
| Found by us: a stopped write worker could go on editing for up to 30 seconds | repaired | `test_a_stopped_write_worker_does_not_go_on_editing` |
| Found by the review: a conversation could claim another's worker, also because two wrong answers agree, or call a running worker ended | repaired | `test_only_the_workers_own_conversation_shows_and_stops_it`, `test_a_start_is_repeated_until_one_conversation_is_read_back`, case `foreign` |
| Found by the review: a Stop could be lost beside its prompt, or one of an earlier turn be believed | repaired | `test_a_stop_that_comes_together_with_its_prompt_is_kept`, `test_a_stop_of_an_earlier_turn_never_ends_the_worker`, `test_a_stop_is_found_wherever_it_stands_and_only_this_one` |
| Found by the review: a secret in pieces | repaired | `test_a_secret_in_pieces_is_not_shown_whole` |
| Found by the review: a stopped run with a large output or on a full disk | repaired | `test_only_a_stop_changes_what_a_run_does_and_how_it_settles`, cases `stopped-large` and `stopped-full-disk` |
| Found by us: the drafts wrote Codex's model into every task record, also with the setting off | taken out | Switched off, no record may change. It needs a change of its own. |
| No trial with write orders | done | [Write orders](#write-orders) |
| #4105 changed the same line | done | Both parts are on main's current state |
| Main server, other providers, renewal of the 30-day access, messages to workers | open | [Not part of this yet](#not-part-of-this-yet) |

## Conditions of the council

| Condition | State | Proof |
| --- | --- | --- |
| 1. Off changes nothing | met | Test `test_only_a_stop_changes_what_a_run_does_and_how_it_settles`, cases `off`, `other-order` and `damaged` |
| 2. One order, one run, also when an answer is lost | met | The trial with the dropped answer, and `test_a_start_is_repeated_until_one_conversation_is_read_back` |
| 3. The end is proved before a place is free | met | The timeline above. Placement's own proof is unchanged. |
| 4. T3 Code down: direct start | met | The trial, and the test case `down` |
| 5. First real orders on the second server, 8 beside 8 | not yet | Needs the second council vote and the owner's word to switch it on. |
| 6. A crash never ends or doubles a worker | met | The trial with eight live workers |
| 7. Cost named, at most 60 MB for each worker | met | At most about 36 MB, see below |
| 8. Nobody writes into a running review, Stop works | met | No message reaches any worker. `test_only_a_recorded_stop_reaches_the_worker`, and both trials with messages |

## Cost for each worker

Measured with six to eight workers at once. Memory is the proportional share (PSS).

| Part | Memory | Processor time |
| --- | --- | --- |
| Connector | 6.5 MB, since the review's repairs 18 MB for one alone, because it asks T3 Code for the turn | about 0.1 s for each run |
| Supervisor, more than without a conversation | 3.5 MB | about 0.3 s for each run |
| T3 Code's server, more than idle | 11 to 14 MB | about 0.8 s for each worker and minute, at one message each second |
| Together | at most about 36 MB | about 1.2 s for a worker of one minute |

T3 Code itself takes about 260 MB, however many workers it shows. It ends a connector about two minutes after its worker.

## Not part of this yet

- Orders that run on the main server. Only placed workers have a conversation.
- Questions, messages to workers, pictures, other providers and laptops.
- Renewal of T3 Code's access. It ends after 30 days, and then no conversation appears while the workers run on.
- An allowance that runs out is still handled by the dispatcher alone. The conversation shows only the end.
