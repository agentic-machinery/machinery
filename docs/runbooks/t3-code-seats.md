# T3 Code seats

Use this opt-in launcher for a Claude coordinator in T3 Code v0.1.18 on Linux with cgroup v2. Assign one epic stream to one trusted T3 project and use the same local SQLite store as Monitor and the tmux launcher. The store must already exist and have current migrations. Use a dedicated Claude provider instance for that seat with an installed machinery runtime and Claude Code 2.1.358. The launcher assumes a trusted local provider, runtime, settings and store. Keep them outside the agent's writable project.

## Enable a seat

The host needs a slice for the user manager that all seats share. It must have a finite `MemoryMax`, otherwise every start is refused. Its name is `lu-t3-seats.slice`.

Point the dedicated T3 Claude provider's executable at an operator-owned executable wrapper. Replace the example absolute paths, the epic, the instance and the sign-in with the seat's values. Keep the final separator so all SDK flags reach Claude.

```sh
#!/bin/sh
exec /opt/machinery/bin/python -I -m lu_machinery.session_streams.t3_code \
  --stream epic:491 --database /srv/machinery/streams.sqlite3 \
  --project /srv/seat/project --t3 /opt/t3/t3 --instance seat-491 \
  --sign-in b --env SESSION_EPIC=example --env LU_PRODUCT_ROOT=/srv/product \
  --claude /opt/claude/claude -- "$@"
```

`--sign-in` names the Claude account, `a` or `b`. For `b` the provider instance also needs that account's folder as its home path. A start with another account, with a key in the environment or without a sign-in is refused before Claude runs.

`--env NAME=VALUE` may be repeated. The launcher hands on what T3 Code set for the conversation, except `PATH` and every `LU_` variable, because the T3 service has host values of its own. The seat gets those of our user manager, like a coordinator in tmux. Git's author is Claude, as in every other launch. `LU_PRODUCT_ROOT` is required: it names the product whose Sources tools the coordinator gets. State anything else the old launcher set with `--env`. Command lines are visible to other users, so no secrets.

Start the conversation with `t3 thread start` using that provider instance. Settled conversations and turns stopped by the owner keep their seat. Leave ordinary providers and tmux launchers on their existing paths.

After the first launch, run the keeper as a service outside T3's process tree. Give it `Restart=always`, a few seconds of `RestartSec` and `T3CODE_HOME` with the data folder of the running server. It ends whenever the conversation holds no claim, so it needs that restart. Repeat every `--env` value that our mail needs.

```sh
/opt/machinery/bin/python -I -m lu_machinery.session_streams.t3_code \
  --stream epic:491 --database /srv/machinery/streams.sqlite3 \
  --project /srv/seat/project --t3 /opt/t3/t3 --instance seat-491 \
  --keep "$MCP_THREAD"
```

## What runs where

Claude runs in the user service `lu-t3-seat-491.service`, joined to T3 Code by pipes. It has a memory limit of its own, 6 GB or the value of `--memory-mb` in its wrapper. A seat that exceeds it ends alone. It stands outside the walls of the T3 service on purpose: a coordinator works with the rights of our user, like one in tmux. The owner's ordinary conversations stay inside the walls. The limit and the walls protect against accidents. Every program of our user can ask the user manager for a service.

A folder `t3-seat-491` beside the store holds the seat's locks, the number of its latest start and its checks. It is private to our user. Each start reserves the next number, and only the starter with that number may become Claude. A request that arrives late is refused.

A seat has ended when no start is admitted, systemd calls the service inactive or failed with no pending job, and the kernel finds its process group empty or gone. Any other answer, or none, means not ended. The next start waits up to 100 seconds for that proof. A second conversation is refused at once while another one holds the seat. If the launcher dies, its Claude runs on until the keeper or the next start ends it. If T3 Code dies, the same holds, and T3 Code continues the turn after its restart.

## The coordinator's rights

A coordinator has the rights of an orchestrator turn of the dispatcher. The launcher takes them from the command that the dispatcher builds: the mode `dontAsk`, the allowed and the denied tools and the Sources server. What T3 Code asks for is dropped, so the choice of access on its page changes nothing. T3 Code's own tools are not in the set and are refused. For sign-in `b` the personal settings of that account do not count, as with the dispatcher.

Nothing asks the owner for permission. What is not allowed is refused at once, and Claude sees the refusal. If the mode of a living session is changed, the gate refuses every further tool call with the reason.

The repository's own deny rules and hooks apply on top.

## The coordinator and its workers

The dispatcher treats a seat as the parent of the workers that it starts. No option is needed. Two things prove the seat at each command: its environment carries the exact current claim of its stream, and the kernel says that the command runs inside `lu-t3-seat-<number>.service`. A name or an environment alone proves nothing. A process inside that service is always this seat, whatever `--initiator` says.

One claim allows one holder, so a worker belongs to whoever holds its stream now. After a change from a dispatched turn to a seat, or back, the new holder has the workers that still run. A turn that still runs keeps its own and those that it took over.

| What | Dispatched turn | Seat | Test in `tests/dispatcher/test_t3_seat_parent.py` |
| --- | --- | --- | --- |
| Is named as the one who ordered | By its task | By its mailbox, also when the command says `claude-cto` | `test_a_seat_orders_reads_hands_on_and_hears_like_a_turn` |
| Hears of a worker's end | Yes | In its mailbox. After the seat has ended, `claude-cto` hears | `test_a_start_that_waited_keeps_its_seat` |
| Reads the text with `wait --reply --run-nonce` | Finished read-only workers and reviews | Every finished worker, also one that writes | the first test |
| Hands a result on with `stage-result` | To its own running workers and to itself | To its own running workers that may write. One that only reads gets it at its start, with `--input-from-task`. A seat has no task folder, so it reads for itself with `wait --reply` | the first test |
| Limit of live workers and of reviews | For each turn | The same numbers, counted for the whole stream | `test_a_seat_has_the_limits_of_a_turn_for_its_whole_stream` |
| A start that waited runs later for the same parent | Yes | Yes, also when the seat has ended meanwhile. Only the queue itself can use it | `test_a_start_that_waited_keeps_its_seat`, `test_only_the_queue_uses_a_waiting_start` |
| Takes over workers of the holder before it | From a turn with the proof in its order, from a seat right before it always | From a turn that ended and from earlier sessions of the seat | `test_a_turn_takes_over_from_a_seat`, `test_a_seat_takes_over_from_a_turn_that_ended` |
| Gives the owner's priority or starts a turn | No | No. Only the seat of the CTO's own stream does | `test_only_the_seat_of_the_ctos_stream_is_the_cto` |

A stranger, an ended seat and the seat of another stream are refused. Each refusal is in the first test. `seat_not_proved` means that the claim or the service does not fit. `caller_not_parent` means that the worker belongs to another stream.

The mailbox of a seat is `seat-<number>`. The seat of the CTO's stream keeps `claude-cto`. This command prints the name, and the seat role must use the same one for the waker:

```sh
/opt/machinery/bin/python -I -m lu_machinery.dispatcher.seat_parent epic:491
```

Mail to `seat-<number>` is accepted once that seat was started on this host, because its folder beside the store then exists. A mistyped number is refused. Mail stays when the seat ends and waits for its next start.

## The repository's checks

At each start the launcher reads the project's hooks, their scripts, permissions and environment from `refs/remotes/origin/main`, together with the hooks of the installed release. It gives them to Claude in the launch settings beside our gate. A coordinator works in the folder given as `--project`, and the launcher refuses every other one, for example a worktree that T3 Code made for the conversation. Hooks and rules protect the folder in which Claude stands, so from a worktree the project itself would be open. Start the conversation in the project folder: leave out `--worktree` in `t3 thread start`, and pick the current checkout on T3 Code's page. The project folder may be read-only for the T3 service. Project and local settings are ignored because the seat could rewrite them. A changed copy of the checks denies every further tool call of the session.

A hook that names a script outside Git stops the start and is named. Move that script into the project's `agents_extensions`. A project without `agents_extensions/deployment.v1.json`, such as machinery and machinery-infra, brings no checks of its own. Its seat gets the mandatory hooks of the installed release and one more that refuses `git commit` on main in the project folder. Do not add the file only for a seat: it also enrolls the repository in the agent deployment, which changes every write task there. Absence counts only when Git's objects prove it. A damaged or unreadable file, a missing commit, or a `.claude` folder in Git without the file still stops the start. The project's Git hooks work as before. They live in the main folder and are no part of this set. A seat that rewrites its local copy of `origin/main` could change what the next start reads. The next fetch puts that right.

The gate runs on UserPromptSubmit and PreToolUse with a three-second timeout. Claude's [hook failure policy](https://code.claude.com/docs/en/hooks#block-the-action-when-a-hook-fails) covers missing commands, crashes and timeouts. The gate checks the current store row, the full launch identity and the remaining lease. A store read failure or a mismatched holder exits 2. T3 Code's own tools are outside a coordinator's rights. Should they come back, the gate still blocks `delegate_task` because stopping a coordinator would also stop its delegated tasks. It also blocks `t3_thread_organize` with `archive` for any conversation holding a seat. Settling stays available.

## What holds the seat

The launcher checks the exact `mcp:<uuid>` in both `t3 thread show` and the project's `t3 thread list`. It binds the UUID to the store's app-thread task and the Claude session ID to its instance. It checks the turn, provider instance and timestamps. Each read pair must finish within ten seconds. A message that waits behind a running turn is no fault. A new launch needs a recent running turn. Claude may start again later in a turn of the conversation that already holds the seat.

The keeper reads T3 every minute and renews the exact 900-second lease. The timing settings and the limits live in `lu_machinery/config/t3_seats.yaml`. The keeper follows fresh provider sessions in that conversation. A missing or contradictory answer cannot renew the lease. An archived conversation stops renewal and closes after its end is proved. A turn that shows no new sign for 30 minutes and has no open question is reported once to claude-cto. Nobody stops it, because a long test looks the same. A last turn that failed and was followed by none for five minutes is reported to claude-cto with its kind, for example a usage limit, and the reset if T3 Code names it. The seat stays held. The same limit is reported once a day, however many messages fail.

The store records `open` before Claude starts and `rolling` after the proved end. A resume returns the same holder to `open`. When its lease has expired, the old claim is closed with that proof and a new one is taken. A fresh turn with a new Claude session ID advances the generation and fence together.

## Hand-over and recovery

Use `t3 thread send <thread> --fresh <message>` for a hand-over in the same conversation. The claim never lapses in between.

When a start fails, T3 Code shows only that Claude ended. The launcher prints the reason to its standard error, also when the seat ran out of memory. If the end of the last Claude cannot be proved, the start is refused and claude-cto gets one message. Find the reason first:

```sh
systemctl --user status lu-t3-seat-491.service
python -I -m lu_machinery.session_streams --db /srv/machinery/streams.sqlite3 handoff-status --stream epic:491
```

A killed keeper lets the lease expire. Expiry alone supplies no evidence that the commands ended.

## End a seat and go back to the old way

One command ends the seat, proves it, releases its claim and prints how to start the coordinator the old way from its note. Run it as the seat's user on the server. For a coordinator in `driver_lanes.json` give `--lane` with its tmux session. For any other give `--way-back` with the text that starts it again. The command prints that text word for word after a proved end and never runs it.

```sh
python -I -m lu_machinery.session_streams.t3_end epic:491 --lane kube-dojo
python -I -m lu_machinery.session_streams.t3_end epic:491 --way-back 'the start of this coordinator'
```

It asks neither T3 Code nor a model, so it works when both are away. It closes the seat first, so T3 Code cannot start Claude there again, also after a reboot. It then stops the service and repeats the proof. It gives up early enough to report within ten minutes (`end_seconds`), also when the user manager hangs. A repeat after success is harmless.

| Exit code | Meaning |
| --- | --- |
| 0 | Ended and released. Stop the keeper and the waker, then use the printed start |
| 2 | Wrong arguments, an empty text, a lane that `driver_lanes.json` does not name, or a store that never had a claim of this seat. Nothing done |
| 3 | Not proved in time. The claim is kept and claude-cto got one message. Start this coordinator nowhere else |

Any other code is a failure of the command itself, for example unreadable settings. It proves nothing. Repeat the command after the repair. Give it the wrapper's `--database` and `--env` options if the wrapper has them. If the user manager does not answer, the command ends with 3.

To use the seat in T3 Code again, first end the coordinator that runs the old way. Then run the command with `--open` in place of `--lane` or `--way-back`, start the keeper, send a message with `--fresh` and start the waker last. A session from before the end is refused, because it does not know what happened since. After a crash of T3 Code a new message can wait some minutes, until T3 Code has given up its own attempts to continue the interrupted turn.
