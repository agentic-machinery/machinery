#!/usr/bin/env python3
"""Shell-call audit — detect and attribute primary-checkout dirt (#11253).

``guard-primary-checkout-write.py`` refuses writes it can read in the command
text. A launched script can still write into the primary checkout unseen, for
example by ``cd``-ing there and redirecting to a relative path. This hook
closes that observation gap for every shell call. The payload's
``hook_event_name`` selects the phase:

* PreToolUse snapshots ``git status`` of each protected primary checkout that
  owns the payload cwd or project directory. A standalone CTO workspace
  also covers the registered primaries, with or without a project directory.
* PostToolUse (and Claude's PostToolUseFailure, where Claude routes a non-zero
  exit) compares again. Paths dirty now but not before are recorded with the
  command, session and tool-use ids and the writing dispatch task outside the
  repository, and the hook exits 2 so the agent sees the paths, the command and
  the cleanup command for exactly those files (``scripts.hygiene.primary_dirt_cleanup``).
  A checkout on a protected branch that is not a configured primary checkout
  (a worker's scratch clone, for example) is reported under its own heading.

With a resolved product root, the hook refuses nothing: the call already ran when the post phase fires, and
a failing snapshot must not stall a session, so both phases fail open. An
internal error in the post phase exits 1, which the harness shows as a hook
error. A look that is late on a busy host is not lost: the next call at the
same checkout names the paths, without a cleanup command.
Dispatch v2 does not refuse a dirty primary. This hook attributes dirt for
targeted cleanup.
Threat model and cost: ``scripts/guardrails/primary_dirt_audit.py``.
"""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

# Don't write __pycache__ next to deployed hooks (#9108).
sys.dont_write_bytecode = True
try:
    from agents_extensions.shared.hooks.tool_names import is_shell_tool
    from lu_machinery.common import json_depth
except ImportError:
    print("audit-primary-checkout-dirt: installed machinery unavailable; audit skipped.", file=sys.stderr)
    raise SystemExit(0) from None

MAX_LISTED = 20
# Hook payloads carry free-form tool input; deeper JSON is refused, not parsed (json_depth).
_PAYLOAD_MAX_DEPTH = 512
_CLEANUP_MODULE = "lu_machinery.hygiene.primary_dirt_cleanup"
# The phase comes from the payload, so the wired command stays a plain hook path.
PHASES = {"PreToolUse": "pre", "PostToolUse": "post", "PostToolUseFailure": "post"}


def _audit_roots(cwd: str, project_dir: str):
    """Validate the binding now, but discover candidates only if the audit needs them."""
    from lu_machinery.host_context import hook_environment, load_hook_context

    invocation = Path.cwd()
    context, checkout = load_hook_context(invocation)
    os.environ.update(hook_environment(context))
    standalone = checkout is None and invocation.is_relative_to(context.cto.workspace)
    return _candidate_roots(cwd, project_dir, context, standalone), context


def _candidate_roots(cwd: str, project_dir: str, context, standalone: bool):
    from lu_machinery.guardrails.worktree_containment import NotAGitRepositoryError, resolve_main_root

    primary = context.repos["machinery"]
    product = context.repos[context.products[context.default_product].repo]
    candidates: list[Path] = []
    for directory in dict.fromkeys((cwd, project_dir or product)):
        try:
            candidates.append(resolve_main_root(directory))
        except NotAGitRepositoryError:
            if directory == project_dir:
                candidates.extend((primary, product))
        except (OSError, RuntimeError, ValueError):
            # A bad tool directory must not suppress the other candidates.
            continue

    # Only the standalone workspace fans out. Ordinary checkout and worktree
    # calls retain their cwd/project scope, including unrelated clones.
    if standalone:
        candidates.extend(context.repos.values())

    yield from dict.fromkeys(candidates)


def _load_audit():
    from lu_machinery.guardrails import primary_dirt_audit

    return primary_dirt_audit


def _tool_input(payload: dict) -> dict:
    for key in ("tool_input", "arguments", "input", "params"):
        value = payload.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _payload_cwd(payload: dict) -> str:
    # Same precedence as guard-primary-checkout-write: the tool's own working
    # directory outranks the session cwd of the hook envelope.
    tool_input = _tool_input(payload)
    cwd = (
        tool_input.get("cwd")
        or tool_input.get("workdir")
        or tool_input.get("working_directory")
        or payload.get("cwd")
        or payload.get("working_directory")
    )
    return str(cwd) if cwd else os.getcwd()


def _report(records: list[dict], session_id: str) -> str:
    lines: list[str] = []
    for record in records:
        entries = record["entries"]
        # Only a checkout known not to be a configured primary gets the other heading; an
        # unreadable configuration keeps the primary one.
        configured = record.get("configured_primary") is not False
        if configured:
            lines.append(
                f"PRIMARY CHECKOUT DIRTIED during this shell call (audit-primary-checkout-dirt, #11253): "
                f"{len(entries)} path(s) became dirty in the protected primary checkout {record['primary_root']} "
                "between the snapshots before and after it."
            )
        else:
            lines.append(
                f"MAIN-BRANCH CHECKOUT DIRTIED during this shell call (audit-primary-checkout-dirt, #11253): "
                f"{len(entries)} path(s) became dirty in {record['primary_root']}, a checkout on a protected "
                "branch that is not a configured primary checkout, between the snapshots before and after it."
            )
        if record.get("task_id"):
            lines.append(f"  writer: dispatch task {record['task_id']} (agent {record.get('agent') or 'unknown'})")
        lines.append(f"  command: {record['command']}{' [truncated]' if record['command_truncated'] else ''}")
        lines.append(f"  cwd: {record['cwd']}")
        for entry in entries[:MAX_LISTED]:
            lines.append(f"    {entry['xy']} {entry['path']}")
        if len(entries) > MAX_LISTED:
            lines.append(f"    ... and {len(entries) - MAX_LISTED} more (see the record)")
        lines.append(f"  attribution record: {record['record_id']}")
        lines.append(
            "  The tool output above this message is unchanged; the call already ran. Remove the untracked "
            "files this call created (only those; dry run first, then --apply):"
        )
        lines.append(
            f"    {shlex.quote(sys.executable)} -m {_CLEANUP_MODULE} "
            f"--session {shlex.quote(session_id)} --record {shlex.quote(record['record_id'])} [--apply]"
        )
        if any(entry["kind"] == "tracked" for entry in entries):
            lines.append(
                "  Tracked changes are not removed by that command; restore them deliberately "
                "(for example `git -C <primary> checkout -- <path>`) after checking nobody else made them."
            )
        if configured:
            lines.append(
                "  Fix the cause: write scratch output to absolute paths outside the primary checkout or "
                "inside your dispatch worktree; never cd into the primary before a relative write."
            )
    return "\n".join(lines) + "\n"


def _report_late(named: list[dict], session_id: str) -> str:
    lines: list[str] = []
    for item in named:
        entries = item["entries"]
        lines.append(
            f"PRIMARY CHECKOUT DIRTY after a late look (audit-primary-checkout-dirt, #11253): {len(entries)} "
            f"path(s) are dirty in the protected checkout {item['primary_root']}."
        )
        whose = "" if item["session_id"] == session_id else f" (session {item['session_id']})"
        lines.append(f"  call without a comparison of its own{whose}: {item['command'] or 'command not recorded'}")
        if item["since"]:
            lines.append(f"  They became dirty after {item['since']}, during that call or later.")
        else:
            lines.append("  pre-call snapshot missing or late: they may have been dirty before that call.")
        lines.extend(f"    {entry['xy']} {entry['path']}" for entry in entries[:MAX_LISTED])
        if len(entries) > MAX_LISTED:
            lines.append(f"    ... and {len(entries) - MAX_LISTED} more")
        lines.append(
            "  No attribution record was written, so the cleanup command does not apply. Remove a file only "
            "after checking that your own call wrote it."
        )
    return "\n".join(lines) + "\n" if lines else ""


def main() -> int:
    try:
        payload = json_depth.loads(sys.stdin.read() or "{}", max_depth=_PAYLOAD_MAX_DEPTH)
    except (ValueError, RecursionError):
        return 0
    if not isinstance(payload, dict):
        return 0
    phase = PHASES.get(str(payload.get("hook_event_name") or ""))
    if phase is None:
        return 0
    tool_name = str(payload.get("tool_name") or "")
    if not is_shell_tool(tool_name):
        return 0
    session_id = payload.get("session_id")
    tool_use_id = payload.get("tool_use_id")
    if not isinstance(session_id, str) or not session_id or not isinstance(tool_use_id, str) or not tool_use_id:
        return 0

    cwd = _payload_cwd(payload)
    try:
        candidates, context = _audit_roots(cwd, os.environ.get("CLAUDE_PROJECT_DIR", ""))
        # finish_call consumes candidates only when it cannot load this call's snapshot.
        if phase == "pre":
            candidates = list(candidates)
    except Exception as exc:
        sys.stderr.write(f"BLOCKED: audit product root unavailable: {exc}\n")
        return 2

    if phase == "pre":
        try:
            audit = _load_audit()
            state = audit.state_dir()
            audit.collect_stale_snapshots(state)
            snapshot = audit.take_snapshot(state, session_id, tool_use_id, candidates, context=context)
            for reason in snapshot["errors"].values():
                sys.stderr.write(f"audit-primary-checkout-dirt: checkout not audited: {reason}\n")
            for root in snapshot["late"]:
                sys.stderr.write(f"audit-primary-checkout-dirt: late look at {root}; compared after the call\n")
        except Exception:
            return 0
        return 0

    try:
        audit = _load_audit()
        command = _tool_input(payload).get("command")
        result = audit.finish_call(
            audit.state_dir(),
            session_id=session_id,
            tool_use_id=tool_use_id,
            command=command if isinstance(command, str) else "",
            cwd=cwd,
            hook_event=str(payload.get("hook_event_name") or ""),
            tool_name=tool_name,
            candidates=candidates,
            context=context,
        )
    except Exception as exc:
        sys.stderr.write(f"audit-primary-checkout-dirt: this call was not audited: {type(exc).__name__}: {exc}\n")
        return 1

    if result["records"] or result["late"]:
        message = _report(result["records"], session_id) if result["records"] else ""
        message += _report_late(result["late"], session_id)
        for root, reason in result["unaudited"].items():
            message += f"  also not audited: {root}: {reason}\n"
        sys.stderr.write(message)
        return 2
    if result["unaudited"]:
        for root, reason in result["unaudited"].items():
            sys.stderr.write(f"audit-primary-checkout-dirt: primary checkout {root} not audited: {reason}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
