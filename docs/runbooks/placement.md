# Dispatch placement settings

With `LU_PLACEMENT_SETTINGS` unset, the dispatcher reads `placement.json` from the state
root in the host binding. Without a host binding, it uses the state root configured by
`LU_STATE_ROOT`. Set `LU_PLACEMENT_SETTINGS` to an absolute path to select another file.
An explicitly empty variable keeps placement off.

The settings file must be a regular file owned by the dispatcher user or root, with
group and world write permissions disabled. When the default file is absent, ordinary
dispatch stays on main and an explicit peer request fails with `placement_disabled`
and the path checked. An invalid settings file or an override pointing to a missing
file fails with `placement_settings_invalid`.

With `settings.enabled` set to `true`, add `--server <peer> --dry-run` to a dispatch command
to verify that the peer is eligible.
A successful plan shows the peer in `placement.server`. The dry run creates no task or
worker reservation.

Each placed task records the absolute settings path selected during admission. The
supervisor and recovery commands use the recorded path even if the override is unset
in the shell running them. Keep that file available while any task that uses it can
still need recovery.

## Fleet Comms from a peer

The Fleet Comms authority store lives on main. A write worker placed on a peer reaches it
through `lu_machinery.fleet_comms.peer_relay`, an SSH forced command on main. The peer's key
is authorized on main with one `authorized_keys` line:

```text
restrict,from="<peer address>",command="<main python> -I -m lu_machinery.fleet_comms.peer_relay --server <peer name>" <peer public key>
```

`<peer name>` is the peer's name in `placement.json`. On the peer, set `LU_FLEET_COMMS_RELAY`
to the ssh host alias that reaches main with that key, in the environment the peer's units and
workers start with. The alias's ssh configuration holds the key, `IdentitiesOnly` and main's
pinned host key. With the variable set, these Fleet Comms commands on the peer go to main
instead of the peer's own store:

- `channel publish`, with at least one `--recipient` and no `--deadline-at`;
- `deliveries receive`, with `--recipient` and `--worker-id` both the task id and the default
  lease and attempts;
- `deliveries ack`, without `--acknowledgment-artifact-id`.

`--root` keeps a command on the store it names. Main accepts a request only for a task that is
live (`spawning` or `running`) in its task store and placed on that peer. The task id is the
sender of a publish and the recipient and worker id of a receive or ack. A publish body is at
most 64 KiB. A refusal prints `{"error": <code>, "content_included": false}` and exits 3:
`relay_task_not_placed_here`, `relay_task_unreadable`, `relay_request_invalid`,
`relay_body_too_large` or `relay_body_invalid`. A failed ssh connection is `relay_unreachable`, with ssh's own message on
standard error. Every other answer is the ordinary command's output and exit status.
