# Placed workers as conversations in T3 Code

A worker on the second server can be shown as its own conversation in T3 Code v0.1.18. The conversation shows what the
worker says and which tools it uses. The setting is off by default. Card: machinery #4063.

This is the first part: T3 Code only shows the worker. `dispatch cancel` ends it. Stop in the app does not reach the
worker yet, so do not switch this on for real orders before the second part.

## How it works

The dispatcher starts, watches and settles the worker exactly as without T3 Code. Two parts are new, all in
`lu_machinery/dispatcher/t3_backend.py`:

1. The worker's supervisor asks T3 Code for a conversation beside the running worker. It uses one key for each launch,
   so a repeated request finds the first conversation. It repeats a failed request every ten seconds.
2. T3 Code starts a small program, the connector, for that conversation. It reads the run's own output files and
   remembers how much it has shown.

Nothing travels from T3 Code to the worker. This differs from the first draft (#4101), where the first prompt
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
| Somebody types a message or presses Stop | The worker does not get it and runs on. The next message continues the display. |
| The second server restarts | The unit is gone. The conversation says that the worker has ended. The dispatcher settles the run as before. |

A place is free again only when the dispatcher has proved the end: the unit is inactive, its control group is gone and
its seal is present. T3 Code changes none of these steps.

## The task record

Two pairs of the same live order, one started directly and one with a conversation: Claude Haiku 5.5 and GPT-6.2 Sol,
on 29 December 2026 with T3 Code v0.1.18.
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

## Not part of this yet

- Stop in the app, the trial with eight workers and a crash of T3 Code, and the cost for each worker. They come with the
  second part.
- Orders that run on the main server. Only placed workers have a conversation.
- Questions, messages to workers, pictures, other providers and laptops.
- A trial with a write order. The code for it is the same, but only read-only orders have run with a conversation.
- An allowance that runs out is still handled by the dispatcher alone. The conversation shows only the end.
