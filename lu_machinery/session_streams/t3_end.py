"""End a T3 Code seat, prove it, release its claim and print the old way to start it.

Asks neither T3 Code nor a model, so it works when both are away. The seat
stays closed for T3 Code, also after a reboot, until ``--open``. Repeating it
is safe.

Exit codes: 0 ended and released, or opened; 2 bad arguments, an unknown
lane or a store without this seat, nothing done; 3 not proved in
time. In that case the claim is kept, nothing may start, and claude-cto was told.
"""

from __future__ import annotations

import argparse
import contextlib
import shlex
import sys
import time
from pathlib import Path

from lu_machinery.common.repo_root import MachineryConfigError, product_root
from lu_machinery.ops import driver_lanes

from .db import SessionStreamDatabase, default_database_path
from .store import SessionStreamStore
from .t3_code import _FAILURES, Seat, T3Code, _alert, _pair, settle, timing
from .t3_unit import SeatUnit, UnitError, _pause, systemctl

UNPROVED = (
    "was to be ended by hand, but its end is not proved. The claim is kept and no other start is allowed. "
    "Look at its user service and the processes in it."
)


def end(seat: Seat, unit: SeatUnit, limit: float) -> None:
    """Close the seat, stop what runs and release the claim. Raises when that is not proved in time."""
    unit.bar()
    # When the user manager hangs, one try takes three stops and six short waits. The report needs one more.
    last = time.monotonic() + limit - 3 * unit.stop_seconds - 7 * unit.timeout
    while True:
        # A living launcher holds admission until its service has ended. The proof below decides.
        with contextlib.suppress(UnitError):
            systemctl(unit.stop_seconds + unit.timeout, "stop", unit.name)
        try:
            with unit.admission(unit.timeout):
                settle(seat, unit)
                seat.release()
                return
        except _FAILURES:
            if time.monotonic() >= last:
                raise
        _pause()


def old_start(session: str) -> str:
    """The tmux start of this lane, with its note, from the data that every relaunch uses."""
    lane = driver_lanes.load_registry().by_session(session)
    local = driver_lanes.load_local_config(driver_lanes.default_local_config_path())
    plan = driver_lanes.launch_plan(lane, repo_root=product_root(), local=local)
    command = shlex.join(["tmux", "new-session", "-d", "-s", plan.session, "-c", plan.cwd, *plan.argv])
    names = sorted({*plan.env, *lane.account_env})
    return command + (f"\nSet these as for every tmux start of it: {', '.join(names)}" if names else "")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("stream", metavar="epic:N")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--lane", help="End the seat. Print the tmux start of this session from driver_lanes.json")
    action.add_argument(
        "--way-back", metavar="TEXT", help="End the seat. Print this text, for a coordinator without a lane"
    )
    action.add_argument("--open", action="store_true", help="Let T3 Code start this seat again. Starts nothing")
    parser.add_argument("--database", type=Path, help="Default: the store of this host")
    parser.add_argument("--env", type=_pair, action="append", default=[], metavar="NAME=VALUE", help="Set for our mail")
    options = parser.parse_args()
    if options.way_back is not None and not options.way_back.strip():
        parser.error("--way-back needs the text that starts this coordinator again. Nothing was ended")
    policy = timing()
    database = options.database or default_database_path()
    if not database.is_file():
        parser.error(f"there is no store at {database}")
    store = SessionStreamStore(SessionStreamDatabase(database))
    with contextlib.suppress(*_FAILURES):  # A store that cannot be read must still not keep the seat running.
        if store.lease_projection(options.stream) is None:
            parser.error(f"{database} has never had a claim of {options.stream}. Nothing was ended")
    try:
        unit = SeatUnit.of(options.stream, database, policy["command_seconds"], policy["stop_seconds"])
    except UnitError as exc:
        parser.error(f"{exc}: {options.stream}")
    if options.open:
        unit.unbar()
        print(
            f"{options.stream} may start in T3 Code again. Begin with a fresh session: t3 thread send THREAD --fresh TEXT"
        )
        return 0
    try:
        start = old_start(options.lane) if options.way_back is None else options.way_back
    except KeyError:
        parser.error(f"no coordinator {options.lane!r} in driver_lanes.json. Nothing was ended")
    except (driver_lanes.LaneConfigError, MachineryConfigError) as exc:
        # The name can be right, and a seat must be endable without the text about its next start.
        start = f"(the lane data cannot be read: {exc})"
    # Only this command's own report is sent. Single tries are no news.
    seat = Seat(store, options.stream, T3Code(_never), lambda *_: None)
    begun = time.monotonic()
    try:
        end(seat, unit, policy["end_seconds"])
    except _FAILURES as exc:
        key = f"end-{options.stream}-unread"
        with contextlib.suppress(*_FAILURES):
            held = seat.store.lease_projection(options.stream)
            key = f"end-{held[0].lease_id if held else 'unclaimed'}"
        _alert(options.stream, dict(options.env), key, UNPROVED, beside=False)
        print(f"NOT ENDED: {exc}. Do not start this coordinator anywhere else.", file=sys.stderr)
        return 3
    print(f"{options.stream} ended and released after {time.monotonic() - begun:.1f} s. T3 Code cannot start it.")
    print(f"Start it the old way, from its note:\n{start}")
    return 0


def _never(*args: str) -> object:
    raise AssertionError("ending a seat never asks T3 Code")


if __name__ == "__main__":
    raise SystemExit(main())
