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
