# Wake an external Fleet bot

The sender is **switched off by default**. There is no timer or service. With
`LU_FLEET_EXTERNAL_WAKE` unset, blank or `{}`, this command prints
`{"status": "switched off"}` and exits successfully before opening Fleet or starting a child.

```sh
.venv/bin/python -m lu_machinery.fleet_comms external-wake
```

## Enable one bot

1. Confirm the recipient appears in Fleet's `external_recipients` registry, its
   gateway supports `wake`, and the bot deduplicates by delivery ID. Registration
   alone never enables wakes.
2. In the sender's private environment, set `LU_SIGNALS_BOT_SCRIPT` and
   `LU_SIGNALS_BOT_CONFIG` to the gateway script and its configuration file, respectively. Both must be regular files.
   Keep credentials in the gateway configuration. The sender passes the files
   as inherited Linux file descriptors so the command line contains no private
   filenames. The gateway must accept these file references and use its config
   for authentication.
3. Set `LU_FLEET_EXTERNAL_WAKE` outside the repository to a JSON object mapping
   the exact bot name to its activation time in UTC. For example, replace both
   values in `{"example-bot":"2026-01-01T00:00:00Z"}`. Choose the actual switch-on
   second. Only deliveries created **strictly after** that second qualify.
4. Start the command above in the foreground using the installed release.
   One sender holds the plane's `external-wake.lock` for its lifetime. A second
   sender exits with code 3. Invalid settings, an unreadable roster or a missing
   or stale store also stop startup. Check settings and the active sender before
   restarting. Leave the lock file in place.

Stop the process before changing the map. Preserve each activation time on an
ordinary restart. To disable a bot, remove its entry. Use a fresh activation
time when switching it back on so messages from the disabled interval stay quiet.

## Delivery and recovery

The sender scans queued deliveries in creation order. Each bot gets up to
1,024 rows and one gateway call per turn. The next turn resumes the scan.
At the end of the queue the scan wraps, so a late insert behind the current
position gets a turn too. The sender waits one second between idle passes.

The sender skips notice digests, claimed or settled mail, past deadlines
(Fleet stop messages do not expire), and IDs with terminal wake records.
It reads no message text. The read connection closes before the gateway
runs, and Fleet holds no write lock during the call.

The call is `bot_gateway.py --config CONFIG wake --bot NAME --delivery-id ID`
with empty standard input. Only one result word with exit code zero counts.

| Result | Sender action |
| --- | --- |
| `accepted` | Record the delivery ID in the `external-wake` namespace of `authority_idempotency`. Never wake it again. |
| `retryable`, malformed reply, nonzero exit, launch failure or three-second timeout | Wait 5, 10, 20, 40, then 60 seconds between attempts for this bot. Other bots keep their turns. |
| `auth_failed` | Report the bot and delivery ID and pause that bot until restart. Check the gateway configuration. |
| `permanent_rejected` | Report and record the rejection for this ID only. The next delivery can proceed. |

Gateway diagnostics are discarded. Retry times and authentication pauses live
in memory. A crash after the gateway acts but before Fleet records its reply
can repeat the same ID. The bot must ignore that duplicate.

A wake never claims or acknowledges a message. The bot still has to receive
and acknowledge it through Fleet. **After acceptance, only the step 3 alert
watches for mail that remains unread.** This sender does not provide that alert.
