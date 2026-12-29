# Placed workers as conversations in T3 Code

A worker on the second server can be shown as its own conversation in T3 Code v0.1.18. The conversation shows what the
worker says and which tools it uses. Stop ends the worker. The setting is off by default. Card: machinery #4063.

## How it works

The dispatcher starts, watches and settles the worker exactly as without T3 Code. Three parts are new, all in
`lu_machinery/dispatcher/t3_backend.py`:

1. The worker's supervisor asks T3 Code for a conversation beside the running worker. It uses one key for each launch,
   so a repeated request finds the first conversation. It repeats a failed request every ten seconds.
2. T3 Code starts a small program, the connector, for that conversation. It reads the run's own output files and
   remembers how much it has shown.
3. If T3 Code has recorded a Stop, the connector leaves one file. The supervisor sees it within a second or two and
   ends the worker with all its commands. The dispatcher records `cancelled` with the error `stopped_in_app`.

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
   {"port": 3773, "token": "/path/to/token", "project": "<project id>", "tasks": ["trial-*"]}
   ```

`tasks` lists patterns of task IDs. Only matching orders get a conversation. `["*"]` means every order. Remove the file
to switch it off. Workers that already run keep their conversation.

T3 Code's service needs to run as the user of the workers, read `<state root>/runs` and write `<state root>/t3`. The
state root must not lie below `/tmp` or `/var/tmp` if the service has a private one.

## What happens when something fails

| Case | Result |
| --- | --- |
| No settings file, or the order matches no pattern | Direct start. Nothing changes. |
| Settings unreadable, or a provider other than Claude and Codex | Direct start. The worker's stderr names unreadable settings. |
| T3 Code is down | Direct start. The conversation appears once T3 Code answers. |
| The answer to the request is lost | The same request again. One conversation, one run. |
| Model or sign-in is not the ordered one | The launch is refused: `t3_model_mismatch` or `t3_account_mismatch`. |
| T3 Code stops or crashes | The worker runs on. After its restart T3 Code continues the conversation by itself. |
| T3 Code crashes more than three times in five minutes | T3 Code waits for a message. Any message continues the display. |
| The connector is killed between saying a message and noting it | That one message is shown twice. |
| Somebody types a message | The worker does not get it. The conversation says so and goes on. |
| The second server restarts | The unit is gone. The conversation says that the worker has ended. The dispatcher settles the run as before. |

A place is free again only when the dispatcher has proved the end: the unit is inactive, its control group is gone and
its seal is present. A Stop in T3 Code changes none of these steps.

A Stop is told apart from a typed message by T3 Code's own record. T3 Code cancels the turn in both cases, but it
records an interrupt request only for a Stop. If that record cannot be read, the worker runs on and the conversation
says to use the dispatcher.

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

**The model that ran.** Claude names it in its output. Codex names it only in its session file. The session record now
carries it to the task record for direct and placed runs, with the source `codex-rollout`. It is the model that the
Codex program used for its turns. It does not prove which model the vendor served. A session that names no model or
several leaves the fields out, as before.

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

## Conditions of the council

| Condition | State | Proof |
| --- | --- | --- |
| 1. Off changes nothing | met | Test `test_only_a_stop_changes_what_a_run_does_and_how_it_settles`, cases `off`, `other-order` and `damaged` |
| 2. One order, one run, also when an answer is lost | met | The trial with the dropped answer, and `test_a_lost_answer_repeats_the_same_request_and_no_other` |
| 3. The end is proved before a place is free | met | The timeline above. Placement's own proof is unchanged. |
| 4. T3 Code down: direct start | met | The trial, and the test case `down` |
| 5. First real orders on the second server, 8 beside 8 | not yet | Needs the second council vote and the owner's word to switch it on. |
| 6. A crash never ends or doubles a worker | met | The trial with eight live workers |
| 7. Cost named, at most 60 MB for each worker | met | About 24 MB, see below |
| 8. Nobody writes into a running review, Stop works | met | No message reaches any worker. `test_only_a_recorded_stop_reaches_the_worker`, and both trials with messages |

## Cost for each worker

Measured with six to eight workers at once. Memory is the proportional share (PSS).

| Part | Memory | Processor time |
| --- | --- | --- |
| Connector | 6.5 MB | about 0.1 s for each run |
| Supervisor, more than without a conversation | 3.5 MB | about 0.3 s for each run |
| T3 Code's server, more than idle | 11 to 14 MB | about 0.8 s for each worker and minute, at one message each second |
| Together | about 24 MB | about 1.2 s for a worker of one minute |

T3 Code itself takes about 260 MB, however many workers it shows. It ends a connector about two minutes after its worker.

## Not part of this yet

- Orders that run on the main server. Only placed workers have a conversation.
- Questions, messages to workers, pictures, other providers and laptops.
- A trial with a write order. The code for it is the same, but only read-only orders have run with a conversation.
- An allowance that runs out is still handled by the dispatcher alone. The conversation shows only the end.
