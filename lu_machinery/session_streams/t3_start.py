"""The first program in a seat's service. It enters with a valid number, checks the sign-in and becomes Claude.

The private account list is hidden from the T3 Code service, and only here is
the environment the real one. Prints nothing on success and never a value.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path

from lu_machinery.agent_runtime.attempt_boundary import (
    _CLAUDE_AMBIENT_AUTH_ENV,
    CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS,
    DEFAULT_CLAUDE_ACCOUNT,
    ClaudeAccountRefused,
    _claude_config_account_uuid,
    load_claude_account_binding,
)

from .t3_unit import SeatUnit, UnitError

LOCK_SECONDS = 10  # not-a-parameter: the record is only ever locked for one read and one write


class WrongSignIn(ValueError):
    pass


def check(label: str, env: Mapping[str, str]) -> None:
    if label not in CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS:
        raise WrongSignIn("unknown sign-in")
    if any(env.get(key) for key in _CLAUDE_AMBIENT_AUTH_ENV):
        raise WrongSignIn("a key in the environment would replace the sign-in")
    home = Path.home()
    chosen = env.get("CLAUDE_CONFIG_DIR")
    folder = Path(chosen) if chosen else home / ".claude"
    account = _claude_config_account_uuid((folder if chosen else home) / ".claude.json")
    if account is None or not (folder / ".credentials.json").stat().st_size:
        raise WrongSignIn("not signed in")
    others = {}
    for other in CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS:
        if other != DEFAULT_CLAUDE_ACCOUNT:
            try:
                others[other] = load_claude_account_binding(other)
            except ClaudeAccountRefused as exc:
                # The default sign-in works on a host with no second account. Any other fault is unknown.
                if label != DEFAULT_CLAUDE_ACCOUNT or exc.code != "claude_account_binding_missing":
                    raise
    if label == DEFAULT_CLAUDE_ACCOUNT:
        right = folder.samefile(home / ".claude") and account not in {item.account_uuid for item in others.values()}
    else:
        right = folder.samefile(others[label].config_dir) and account == others[label].account_uuid
    if not right:
        raise WrongSignIn("another sign-in")


def main() -> int:
    try:
        folder, number, sign_in, claude, *args = sys.argv[1:]
        # The name, timeouts and slice of the service are the launcher's business. Only the record counts here.
        SeatUnit(Path(folder).name.removeprefix("t3-seat-"), Path(folder), LOCK_SECONDS, 0).enter(int(number))
        check(sign_in, os.environ)
        # The operator's wrapper names this program. The arguments go to it unread and without a shell.
        os.execv(claude, ["claude", *args])  # nosemgrep: python.lang.security.audit.dangerous-os-exec-audit
    except (WrongSignIn, ClaudeAccountRefused, UnitError, KeyError, OSError, TypeError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, (WrongSignIn, ClaudeAccountRefused, UnitError)) else "unreadable"
        print(f"This seat did not start Claude: {reason}.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
