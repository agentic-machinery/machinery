"""CLI for storage topology, SQLite permission holds and Sources store generations.

What it does: reports topology; holds/lifts database and companion permissions;
runs a writer under the Sources store writer lock; bootstraps the generation
layout; reports, pins and prunes generations.
When to use: onboarding, path debugging, quiesced SQLite maintenance, and any
write to the live Sources store by a script that does not take the lock itself.
When NOT to use: do not use this to copy, delete, or evict corpus files. The
only deletion it performs is ``prune --apply``, which removes Sources
generations under the approved keep rule and only with the plan hash an
operator authorized; no automation runs it.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import signal
import subprocess
import sys
from pathlib import Path

from lu_machinery.storage import generations
from lu_machinery.storage.topology import resolve_topology
from lu_machinery.storage.wal_permissions import StorePermissionRefused, hold_database, lift_database


def _machinery_top() -> str:
    # Unresolved package directory (design-v1 amendment 1). Never __package__.
    return Path(os.path.abspath(__file__)).parents[1].name


def _mod(*parts: str) -> str:
    return ".".join((_machinery_top(), *parts))


# A writer run through ``write`` is killed after this long unless --timeout says otherwise.
WRITER_TIMEOUT_SECONDS = 24 * 60 * 60


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"python -m {_mod('storage')}",
        description=(
            "Report storage topology or hold/lift SQLite database permissions.\n"
            "Use status for debugging and hold/lift for quiesced maintenance; "
            "never use this to evict/delete bulk sources.\n"
            "prune removes Sources generations only under the approved keep rule and only\n"
            "as an operator-authorized prune --apply --expect-plan <plan_sha256>; no\n"
            "automation runs it."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            f"  .venv/bin/python -m {_mod('storage')} status\n"
            f"  .venv/bin/python -m {_mod('storage')} status --json\n"
            f"  .venv/bin/python -m {_mod('storage')} hold example.db --json\n"
            f"  .venv/bin/python -m {_mod('storage')} generations --json\n"
            f"  .venv/bin/python -m {_mod('storage')} verify-selection --json\n"
            f"  .venv/bin/python -m {_mod('storage')} prune --json\n"
            f"  .venv/bin/python -m {_mod('storage')} pin <generation-name> --reason '<who needs it and why>'\n"
            f"  .venv/bin/python -m {_mod('storage')} write -- .venv/bin/python scripts/ingest/x.py --db data/sources.db\n"
            "\n"
            "From a dispatch worktree, use the primary checkout interpreter:\n"
            f"  <primary-checkout>/.venv/bin/python -m {_mod('storage')} status\n"
            "Never create or use a worktree-local .venv for project commands.\n"
            "\n"
            "Outputs:\n"
            "  Human text or JSON on stdout. Status is read-only. Hold/lift change\n"
            "  db and existing companion modes to 0444/0644. No cloud materialization.\n"
            "\n"
            "Exit codes:\n"
            "  0 — status emitted, selection verified, or permissions changed\n"
            "  1 — permission change failed (see stderr for rollback failures), a\n"
            "      prune --apply left a remove row in place (see its results), or\n"
            "      verify-selection detected a mismatch or unhealthy selection\n"
            "  2 — invalid arguments\n"
            "  3 — a Sources store operation was refused (reason on stderr)\n"
            "  4 — the selector moved, but the switch could not be confirmed durable\n"
            "  write — the writer's own exit code once the lock was held; 124 if it timed out\n"
            "\n"
            "Related:\n"
            "  docs/runbooks/storage-topology.md\n"
            "  agents_extensions/shared/rules/storage-topology.md\n"
            "  issue #6375 (Phase 3 recovery storage dependency)\n"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser(
        "status",
        help="Print read-only topology status (active DB + bulk root + Mac cache).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    status.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON (default: human text). Default: false.",
    )
    status.add_argument(
        "--repo",
        type=Path,
        default=None,
        help="Repository root to inspect (default: discover from cwd).",
    )
    for command, mode in (("hold", "0444"), ("lift", "0644")):
        permissions = sub.add_parser(
            command,
            help=f"Set database and existing companion permissions to {mode}.",
            description=(
                f"Set database and existing -wal/-shm/-journal permissions to {mode}.\n"
                "Quiesce clients first and reopen connections afterwards. This is\n"
                "not crash-atomic; original modes are restored on chmod failure."
            ),
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog=(
                f"Example: .venv/bin/python -m {_mod('storage')} {command} example.db --json\n"
                "Outputs: changed path/mode pairs on stdout; file modes changed.\n"
                "Exit codes: 0 success; 1 filesystem/rollback failure; 2 invalid arguments.\n"
                "Related: docs/runbooks/storage-topology.md; issue #11284."
            ),
        )
        permissions.add_argument("db_path", type=Path, help="SQLite database path, e.g. example.db.")
        permissions.add_argument(
            "--json", action="store_true", help="Emit affected paths and octal modes as JSON (default: human text)."
        )

    store_help = "Sources store path, the selector or pre-bootstrap file (default: the primary checkout's)."
    status_parser = sub.add_parser(
        "generations",
        help="Print the Sources selector, the selected generation and retained generations (read-only).",
    )
    status_parser.add_argument("--json", action="store_true", help="Emit JSON (default: human text).")
    status_parser.add_argument("--store", type=Path, default=None, help=store_help)

    verify_parser = sub.add_parser(
        "verify-selection",
        help="Verify the selected Sources generation's SHA-256 against its published receipt (read-only).",
        description=(
            "Read-only integrity check: validates the active selector, mode 0444, DELETE\n"
            "header, absence of sidecars, published receipt, and full-file SHA-256 digest.\n"
            "Emits a path-free, alert-ready result on stdout and exits 1 on mismatch."
        ),
        epilog=(
            f"Example: .venv/bin/python -m {_mod('storage')} verify-selection --json\n"
            "Outputs: human summary or JSON (schema sources-generation.selection-verify.v1) on stdout.\n"
            "Exit codes: 0 verified; 1 mismatch or unhealthy selection (alert=true); 2 invalid arguments.\n"
            "Related: docs/runbooks/storage-topology.md; issue #2023."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    verify_parser.add_argument("--json", action="store_true", help="Emit JSON (default: human text).")
    verify_parser.add_argument("--store", type=Path, default=None, help=store_help)

    prune = sub.add_parser(
        "prune",
        help="Plan (default) or apply removal of Sources generations under the keep rule.",
        description=(
            "Dry run by default (read-only apart from momentary write-lease probes):\n"
            "prints one row for every generation and every .<name>.pruning quarantine,\n"
            "keep or remove, each with reason codes, the bytes the remove rows free, and\n"
            "the plan_sha256 of the whole plan. A generation is kept when it is selected,\n"
            "among the --keep-newest newest (at least 2), displaced by the last recorded\n"
            "selector switch, pinned, open by any process (open_reader), not provably\n"
            "idle (lease_unprovable), without a receipt its bytes match\n"
            "(receipt_unverified), hard-linked (other_links), not a regular file, with a\n"
            "non-regular sidecar, or beside a quarantine that stays (quarantine_present).\n"
            "A quarantine is removable only as a verified byte-identical duplicate of the\n"
            "generation at its name (verified_quarantine_duplicate); beside a vacant name\n"
            "it is kept as quarantine_recovery_pending and the next writer lock renames\n"
            "it back. The full reason table is in storage-topology.md.\n"
            "Refused (exit 3) when no switch record names the live selector link\n"
            "(last_switch_unresolved): the next publish or restore records it.\n"
            "Before the first prune of a store, pin every generation that tracked code,\n"
            "a receipt or a running build names by path (machinery cannot see those\n"
            "names): storage pin <generation> --reason '<who needs it and why>'.\n"
            "--apply is an operator-authorized step only; no automation runs it. It\n"
            "takes the writer lock (which may first rename a pending quarantine back,\n"
            "so the plan changes and needs a fresh dry run), re-derives the plan,\n"
            "refuses prune_plan_changed unless it hashes to --expect-plan, then removes\n"
            "only the remove rows, a quarantine before the generation at its name."
        ),
        epilog=(
            f"Example: .venv/bin/python -m {_mod('storage')} prune --json\n"
            f"         .venv/bin/python -m {_mod('storage')} prune --apply --expect-plan <plan_sha256> --json\n"
            "Outputs: the plan (dry run) or per-row results with unlinked bytes and free\n"
            "bytes before and after (--apply) on stdout.\n"
            "Exit codes: 0 planned, or every remove row removed; 1 a remove row was kept,\n"
            "skipped or failed (partial; run a fresh dry run); 2 invalid arguments;\n"
            "3 refused (reason on stderr)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    prune.add_argument("--store", type=Path, default=None, help=store_help)
    prune.add_argument(
        "--keep-newest",
        type=int,
        default=generations.DEFAULT_KEEP_NEWEST,
        help=(
            f"Keep this many newest generations, at least {generations.DEFAULT_KEEP_NEWEST} "
            f"(default: {generations.DEFAULT_KEEP_NEWEST})."
        ),
    )
    prune.add_argument("--apply", action="store_true", help="Remove the planned generations (operator only).")
    prune.add_argument(
        "--expect-plan",
        default=None,
        help="The plan_sha256 of the dry run the operator authorized; required with --apply.",
    )
    prune.add_argument("--json", action="store_true", help="Emit JSON (default: human text).")

    for command, text in (
        ("pin", "Keep a generation through every prune by writing <name>.pin.json under the writer lock."),
        ("unpin", "Remove a generation's <name>.pin.json under the writer lock."),
    ):
        pin = sub.add_parser(
            command,
            help=text,
            description=(
                text + "\nPin any generation that tracked code, a receipt or a running build names by path,"
                "\nand do it before the first prune of a store: prune cannot see those names."
            ),
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )
        pin.add_argument("generation", help="Bare generation name, sources.<utc>-<sha12>.db.")
        pin.add_argument("--store", type=Path, default=None, help=store_help)
        if command == "pin":
            pin.add_argument("--reason", required=True, help="Who needs the generation and why.")

    write = sub.add_parser(
        "write",
        help="Run one writer command against a private staged copy under the Sources store writer lock.",
        description=(
            "Take the store writer lock (refused if busy), copy the verified DELETE\n"
            "generation to a private stage, run COMMAND in its own session with the\n"
            "locked descriptor and stage bound in the environment, then kill and reap\n"
            "the process group. Exit 0 seals and publishes a new generation (skipping\n"
            "no-op writes); non-zero or timeout discards the stage."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    write.add_argument("--store", type=Path, default=None, help=store_help)
    write.add_argument(
        "--timeout",
        type=float,
        default=WRITER_TIMEOUT_SECONDS,
        help=(
            "Seconds the writer may run before its process group is killed and the stage discarded "
            f"(default: {WRITER_TIMEOUT_SECONDS:.0f})."
        ),
    )
    write.add_argument("writer", nargs=argparse.REMAINDER, help="-- followed by the writer command and its arguments.")

    bootstrap = sub.add_parser(
        "bootstrap",
        help="Turn the regular data/sources.db into the first generation (maintenance window only).",
        description=(
            "Maintenance window only: every Sources reader and writer is stopped and a\n"
            "backup exists. Folds the WAL, refuses if any connection is still active,\n"
            "links the file into data/sources-generations/ and replaces data/sources.db\n"
            "with the selector. See docs/runbooks/storage-topology.md."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    bootstrap.add_argument("--store", type=Path, default=None, help=store_help)
    bootstrap.add_argument(
        "--maintenance-window",
        action="store_true",
        help="Confirm that all Sources readers and writers are stopped and a backup was taken.",
    )

    rebaseline = sub.add_parser(
        "rebaseline",
        help="Convert a verified WAL or drifted source into a new DELETE generation (maintenance window only).",
        description=(
            "Maintenance window only: verifies the source digest against --expect-sha256,\n"
            "copies and seals a private stage to DELETE, runs PRAGMA integrity_check,\n"
            "runs --gate-command with LU_SOURCES_CANDIDATE pointing at the held stage,\n"
            "and publishes only when the gate exits 0."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    rebaseline.add_argument("--store", type=Path, default=None, help=store_help)
    rebaseline.add_argument(
        "--maintenance-window",
        action="store_true",
        help="Confirm that all Sources writers are frozen and a verified backup exists.",
    )
    rebaseline.add_argument(
        "--expect-sha256",
        required=True,
        help="Expected 64-hex SHA-256 digest of the source file.",
    )
    rebaseline.add_argument(
        "--source",
        type=Path,
        default=None,
        help="Explicit source SQLite file to convert (default: the currently selected generation).",
    )
    rebaseline.add_argument(
        "--gate-command",
        required=True,
        help="Gate command run with LU_SOURCES_CANDIDATE pointing at the held stage; must exit 0 to publish.",
    )
    rebaseline.add_argument(
        "--gate-timeout",
        type=float,
        default=WRITER_TIMEOUT_SECONDS,
        help=f"Seconds the gate command may run before it is killed (default: {WRITER_TIMEOUT_SECONDS:.0f}).",
    )

    restore = sub.add_parser(
        "restore-generation",
        help="Select a generation restored under its own name in data/sources-generations/.",
        description=(
            "Used by restore: GENERATION must already sit in the store's generation\n"
            "directory under its own name. Takes the writer lock, validates SQLite\n"
            "read state and receipt, holds the file read-only and switches the\n"
            "selector through the publisher. Leaves a verified published receipt\n"
            "byte-identical; pass --expect-sha256 to re-attest a mismatched receipt.\n"
            "Works with no selector yet (a fresh restore) or an existing one."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    restore.add_argument("generation", type=Path, help="Restored generation file.")
    restore.add_argument("--store", type=Path, default=None, help=store_help)
    restore.add_argument(
        "--expect-sha256",
        default=None,
        help="Expected 64-hex SHA-256 digest of the generation; required to re-attest a mismatched receipt.",
    )
    return parser


def _restore_generation(
    selector: Path,
    generation: Path,
    *,
    expect_sha256: str | None = None,
) -> generations.Publication:
    with generations.writer_lock(selector, allow_missing=True, allow_selected_receipt_mismatch=True) as held:
        return generations.publish_generation(generation, held, mode="restore", expect_sha256=expect_sha256)


def _selector(argument: Path | None) -> Path:
    return argument if argument is not None else generations.live_store_path()


class _AbortWriteSession(Exception):
    """Internal control flow to discard the stage and return the child's exit code."""

    def __init__(self, returncode: int) -> None:
        self.returncode = returncode


def _run_writer(selector: Path, command: list[str], timeout: float) -> int:
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        raise generations.GenerationError("writer_command_missing")
    if not math.isfinite(timeout) or timeout <= 0:
        raise generations.GenerationError("invalid_timeout")
    try:
        with generations._stage_session(selector) as held:
            assert held.stage is not None and held.stage_id is not None
            env = {
                **os.environ,
                generations.ENV_WRITER_FD: str(held.fd),
                generations.ENV_WRITER_SELECTOR: str(held.selector),
                generations.ENV_WRITER_STAGING: str(held.stage),
                generations.ENV_WRITER_STAGING_ID: f"{held.stage_id[0]}:{held.stage_id[1]}",
            }
            try:
                # Operator-supplied writer argv (no shell), isolated in its own session and killed via killpg on exit/timeout.
                proc = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                    command,
                    env=env,
                    pass_fds=(held.fd,),
                    start_new_session=True,
                )
            except OSError as error:
                raise generations.GenerationError("writer_launch_failed", error.strerror or "") from error
            timed_out = False
            returncode = 0
            try:
                returncode = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
                returncode = 124
            finally:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                if proc.poll() is None:
                    proc.wait()
            if timed_out:
                print(f"write: writer killed after {timeout:g} s; the stage is discarded", file=sys.stderr)
                raise _AbortWriteSession(124)
            if returncode != 0:
                raise _AbortWriteSession(returncode)
    except _AbortWriteSession as aborted:
        return aborted.returncode
    return 0


def _prune(selector: Path, *, apply: bool, expect_plan: str | None, keep_newest: int) -> dict:
    if not apply:
        if expect_plan is not None:
            raise generations.GenerationError("expect_plan_requires_apply")
        return generations.plan_prune(selector, keep_newest=keep_newest)
    if expect_plan is None:
        # Refuse before taking the lock: an apply always quotes an authorized plan.
        raise generations.GenerationError("expect_plan_required")
    with generations.writer_lock(selector) as held:
        return generations.apply_prune(held, expect_plan=expect_plan, keep_newest=keep_newest)


def _format_prune(payload: dict) -> str:
    lines: list[str] = []
    if payload["schema"] == generations.PRUNE_PLAN_SCHEMA:
        lines.append(f"selected: {payload['selected']} keep_newest={payload['keep_newest']}")
        lines.append(f"last switch displaced: {payload['last_switch']['displaced']}")
        for action in ("keep", "remove"):
            for row in payload[action]:
                size = row["size_bytes"] + row["sidecar_bytes"] if action == "remove" else row["size_bytes"]
                lines.append(f"  {action:<6} {row['name']} {size} bytes: {','.join(row['reasons'])}")
        lines.append(f"remove_bytes: {payload['remove_bytes']}")
        lines.append(f"plan_sha256: {payload['plan_sha256']}")
    else:
        for row in payload["results"]:
            lines.append(f"  {row['result']} {row['name']} {row['unlinked_bytes']} bytes")
        lines.append(f"complete: {str(payload['complete']).lower()}")
        lines.append(f"unlinked_bytes: {payload['unlinked_bytes']}")
        lines.append(f"free_bytes: {payload['free_bytes_before']} -> {payload['free_bytes_after']}")
    return "\n".join(lines) + "\n"


def _pin(selector: Path, command: str, name: str, reason: str | None) -> str:
    with generations.writer_lock(selector) as held:
        if command == "pin":
            assert reason is not None
            generations.pin_generation(held, name, reason=reason)
            return f"pinned {name}"
        generations.unpin_generation(held, name)
        return f"unpinned {name}"


def _bootstrap(selector: Path) -> generations.Publication:
    with generations.writer_lock(selector) as held:
        generations.checkpoint_legacy_store(held)
        return generations.publish_generation(held.selector, held, mode="bootstrap")


def _rebaseline(
    selector: Path,
    *,
    expect_sha256: str,
    gate_command: str,
    source: Path | None = None,
    gate_timeout: float = WRITER_TIMEOUT_SECONDS,
) -> generations.Publication:
    with generations.writer_lock(
        selector,
        allow_missing=source is not None,
        allow_selected_receipt_mismatch=True,
    ) as held:
        return generations.rebaseline_generation(
            held,
            expect_sha256=expect_sha256,
            gate_command=gate_command,
            source=source,
            gate_timeout=gate_timeout,
        )


def _format_human(payload: dict) -> str:
    lines: list[str] = []
    lines.append(f"schema: {payload['schema']}")
    lines.append(f"repository_root: {payload['repository_root']}")
    adb = payload["active_database"]
    lines.append("active_database:")
    lines.append(f"  path: {adb['path']}")
    lines.append(f"  exists: {adb['exists']}")
    lines.append(f"  is_local: {adb['is_local']}")
    lines.append(f"  refused_network: {adb['refused_network']}")
    lines.append(f"  reason: {adb['reason']}")
    lines.append(f"  size_bytes: {adb.get('size_bytes')}")
    lines.append(f"  journal_mode: {adb.get('journal_mode')}")
    lines.append(f"  wal_bytes: {adb.get('wal_bytes')}")
    bulk = payload["bulk_root"]
    lines.append("bulk_root:")
    lines.append(f"  available: {bulk['available']}")
    lines.append(f"  path: {bulk['path']}")
    lines.append(f"  source: {bulk['source']}")
    lines.append(f"  reason: {bulk['reason']}")
    if bulk.get("candidates"):
        lines.append("  candidates:")
        for cand in bulk["candidates"]:
            lines.append(
                f"    - kind={cand['kind']} present={cand['present']} "
                f"marker_valid={cand['marker_valid']} path={cand['path']} "
                f"reason={cand['reason']}"
            )
    cache = payload["mac_cache"]
    lines.append("mac_cache:")
    lines.append(f"  applicable: {cache['applicable']}")
    lines.append(f"  bulk_source: {cache['bulk_source']}")
    lines.append(f"  sampled_entries: {cache['sampled_entries']}")
    lines.append(f"  local_or_unknown: {cache['local_or_unknown']}")
    lines.append(f"  dataless_or_cloud_only: {cache['dataless_or_cloud_only']}")
    lines.append(f"  reason: {cache['reason']}")
    lines.append(f"  remove_download: {cache['remove_download_instruction']}")
    if payload.get("notes"):
        lines.append("notes:")
        for note in payload["notes"]:
            lines.append(f"  - {note}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in {"generations", "write", "bootstrap", "restore-generation", "rebaseline", "prune", "pin", "unpin"}:
        selector = _selector(args.store)
        try:
            if args.command == "prune":
                result = _prune(
                    selector, apply=args.apply, expect_plan=args.expect_plan, keep_newest=args.keep_newest
                )
                if args.json:
                    print(json.dumps(result, indent=2, sort_keys=True))
                else:
                    sys.stdout.write(_format_prune(result))
                return 0 if result["schema"] == generations.PRUNE_PLAN_SCHEMA or result["complete"] else 1
            if args.command in {"pin", "unpin"}:
                print(_pin(selector, args.command, args.generation, getattr(args, "reason", None)))
                return 0
            if args.command == "write":
                return _run_writer(selector, args.writer, args.timeout)
            if args.command == "bootstrap":
                if not args.maintenance_window:
                    parser.error("bootstrap requires --maintenance-window (see docs/runbooks/storage-topology.md)")
                publication = _bootstrap(selector)
                print(f"selector now selects {publication.generation.name}")
                return 0
            if args.command == "rebaseline":
                if not args.maintenance_window:
                    parser.error("rebaseline requires --maintenance-window (see docs/runbooks/storage-topology.md)")
                publication = _rebaseline(
                    selector,
                    expect_sha256=args.expect_sha256,
                    gate_command=args.gate_command,
                    source=args.source,
                    gate_timeout=args.gate_timeout,
                )
                print(f"selector now selects {publication.generation.name}")
                return 0
            if args.command == "restore-generation":
                publication = _restore_generation(selector, args.generation, expect_sha256=args.expect_sha256)
                print(f"selector now selects {publication.generation.name}")
                return 0
        except generations.SelectorSwitchNotDurable as error:
            print(f"{args.command}: {error.reason}", file=sys.stderr)
            return 4
        except generations.GenerationError as error:
            # prune's refusal details are path-free guidance (rerun the dry run, what records a switch).
            print(f"{args.command} refused: {error if args.command == 'prune' else error.reason}", file=sys.stderr)
            return 3
        payload = generations.generation_status(selector)
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"layout: {payload['layout']} ({payload['reason']})")
            print(f"selected: {payload['selected']} held={payload['held']}")
            for row in payload["generations"]:
                marker = "*" if row["selected"] else " "
                flags = ("" if row["present"] else " absent") + (" pinned" if row["pinned"] else "")
                print(f" {marker} {row['name']} {row['size_bytes']} bytes receipt={row['receipt_state']}{flags}")
        return 0
    if args.command == "verify-selection":
        verification = generations.verify_selection_hash(args.store)
        if args.json:
            print(json.dumps(verification.to_dict(), indent=2, sort_keys=True))
        else:
            status_label = "ok" if verification.ok else "ALERT"
            print(f"status: {status_label} ({verification.reason})")
            print(f"generation: {verification.generation}")
            print(f"hash_checked: {str(verification.hash_checked).lower()}")
            if verification.expected_sha256 is not None:
                print(f"expected_sha256: {verification.expected_sha256}")
            if verification.actual_sha256 is not None:
                print(f"actual_sha256: {verification.actual_sha256}")
            if verification.expected_size_bytes is not None or verification.actual_size_bytes is not None:
                print(f"size_bytes: actual={verification.actual_size_bytes} expected={verification.expected_size_bytes}")
            print(f"checked_at: {verification.checked_at}")
        return 0 if verification.ok else 1
    if args.command in {"hold", "lift"}:
        mode = 0o444 if args.command == "hold" else 0o644
        operation = hold_database if args.command == "hold" else lift_database
        try:
            affected = operation(args.db_path)
        except StorePermissionRefused as error:
            print(f"{args.command} refused: {error.reason}", file=sys.stderr)
            return 3
        except (OSError, ExceptionGroup) as error:
            print(f"{args.command} failed: {error}", file=sys.stderr)
            if isinstance(error, ExceptionGroup):
                for failure in error.exceptions:
                    print(f"  {failure}", file=sys.stderr)
            return 1
        payload = {str(path): f"{mode:04o}" for path in affected}
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            for path, new_mode in payload.items():
                print(f"{path}: {new_mode}")
        return 0
    if args.command != "status":
        parser.error(f"unsupported command: {args.command}")
        return 2

    status = resolve_topology(repository_root=args.repo)
    payload = status.to_dict()
    if args.json:
        json.dump(payload, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(_format_human(payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
