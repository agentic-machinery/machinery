"""One-process SessionStart gate.

session-setup.sh historically spawned ~16 short-lived python interpreters in
series (session-record update, venv version probe, primary-on-main assert,
thread-lease claim, rollover detect, plus one `python -c` per JSON field it
needed back). Interpreter + import cost dominated the measured ~950 ms
cold-start (2026-08-06 review, PR #6413). This gate runs every one of those
phases inside a single interpreter and returns one JSON document.

Verdict honesty contract (issue #6411): a phase that CRASHES reports
``status: "crashed"`` — the shell maps that to "could not determine", never to
a business verdict such as a lease conflict. Only a phase that actually ran to
a decision may return a decision.

Phase statuses:
  ok       – ran, no problem
  issue    – ran, produced an ISSUES line (``verdict``)
  stop     – ran, produced a session-stopping HANDOFF context (``context``)
  crashed  – the helper itself failed (``error``); state is UNKNOWN
  skipped  – not applicable for this session (``reason``)

The gate always exits 0 when it produced JSON; a non-zero exit means the gate
itself could not run and the caller must treat every phase as UNKNOWN.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import platform
import runpy
import sys
import traceback
from pathlib import Path
from typing import Any

# The machinery package's directory name, which is also its import name and the first component
# of its files' checkout paths. Taken from this file's unresolved location, so neither a short
# import spelling nor a symlinked directory changes it.

# File-path and isolated callers use this release's helper, never an installed copy.
_json_loads = runpy.run_path(str(Path(__file__).resolve().parents[1] / "common" / "json_depth.py"))["loads"]

_MACHINERY = Path(os.path.abspath(__file__)).parents[1].name


def _parse_protocol_payload(out: str, err: str) -> dict[str, Any] | None:
    """Parse a JSON protocol payload from stdout, falling back to stderr.

    The old shell hook merged stdout+stderr (``2>&1``) before scanning for
    lease/rollover protocol JSON. This gate captures the two streams
    separately; if a helper's structured payload (e.g. a real conflict or
    ambiguity verdict) lands on stderr instead of stdout, it must still be
    found here — otherwise it silently degrades to crashed/unknown (CF
    review round 2 on #6414, retained finding 3).
    """
    for candidate in (out, err):
        if not candidate or not candidate.strip():
            continue
        try:
            payload = _json_loads(candidate, max_depth=512)
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _crash(exc: BaseException) -> dict[str, Any]:
    return {
        "status": "crashed",
        "error": f"{type(exc).__name__}: {exc}",
        "trace_tail": traceback.format_exc(limit=3).splitlines()[-3:],
    }


def _run_cli_inprocess(main_fn: Any, argv: list[str]) -> tuple[int, str, str]:
    """Run an argparse-style ``main(argv)`` in-process, capturing output.

    SystemExit (argparse errors, sys.exit paths) is converted to a return code
    so one phase's exit can never terminate the gate.
    """
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = main_fn(argv)
            code = int(rc) if rc is not None else 0
        except SystemExit as exc:  # argparse error paths
            code = int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    return code, out.getvalue(), err.getvalue()


# --- phases -------------------------------------------------------------------


def phase_session_record(args: argparse.Namespace) -> dict[str, Any]:
    # The official session record is keyed by the hook-supplied session id
    # (context-monitor.sh reads it back by that same id, not by the durable
    # thread-lease/rollover identity, which may differ — CF review on #6414
    # finding 1). Fall back to --session-id only when the caller did not
    # supply a distinct --record-session-id (e.g. direct/test invocations).
    record_session_id = args.record_session_id or args.session_id
    if not record_session_id:
        return {"status": "skipped", "reason": "no session id"}
    try:
        from lu_machinery.lib import session_record
    except Exception as exc:
        return _crash(exc)
    argv = [
        "session_record.py",
        "--state-root",
        args.repo_root,
        "update",
        "--session-id",
        record_session_id,
        "--provenance",
        "SessionStart",
        "--append-env",
    ]
    for flag, value in (
        ("--transcript-path", args.transcript_path),
        ("--source", args.source),
        ("--observed-model", args.observed_model),
        ("--agent-type", args.agent_type),
        ("--profile-id", args.profile_id),
    ):
        if value:
            argv += [flag, value]
    try:
        old_argv = sys.argv
        sys.argv = argv
        try:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    rc = session_record.main()
                except SystemExit as exc:
                    rc = int(exc.code) if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        finally:
            sys.argv = old_argv
    except Exception as exc:
        return _crash(exc)
    if rc != 0:
        return {
            "status": "issue",
            "verdict": "SESSION RECORD FAILED: official SessionStart identity could not be persisted.",
        }
    return {"status": "ok"}


def phase_python_version(args: argparse.Namespace) -> dict[str, Any]:
    """The gate runs ON the canonical venv python — compare in-process."""
    pin_file = Path(args.primary_checkout or args.repo_root) / ".python-version"
    try:
        if not pin_file.is_file():
            return {
                "status": "issue",
                "verdict": f"PYTHON VERSION PIN MISSING: expected .python-version at {pin_file}",
            }
        expected = pin_file.read_text(encoding="utf-8").splitlines()[0].strip()
        actual = platform.python_version()
    except Exception as exc:
        return _crash(exc)
    if not expected or actual != expected:
        return {
            "status": "issue",
            "verdict": f"VENV WRONG PYTHON: Expected Python {expected or '<missing pin>'}, got Python {actual}",
        }
    return {"status": "ok"}


def phase_primary_main(args: argparse.Namespace) -> dict[str, Any]:
    try:
        from lu_machinery.guardrails import assert_primary_on_main
    except Exception as exc:
        return _crash(exc)
    try:
        rc, _out, _err = _run_cli_inprocess(
            assert_primary_on_main.main, ["--cwd", args.primary_checkout or args.project_dir, "--quiet"]
        )
    except Exception as exc:
        return _crash(exc)
    if rc != 0:
        return {
            "status": "issue",
            "verdict": (
                "PRIMARY HEAD is detached or not on main (#4857). Inspect it, then run the "
                "explicit doctor if appropriate: .venv/bin/python "
                f"{_MACHINERY}/guardrails/assert_primary_on_main.py --heal."
            ),
        }
    return {"status": "ok"}


def _import_thread_handoff() -> Any:
    from lu_machinery.orchestration import thread_handoff

    return thread_handoff


def _dispatch_worker_identity(args: argparse.Namespace) -> tuple[str, str] | None:
    """Return ``(agent, task_id)`` when this session is a dispatch
    worker, else ``None``.

    Deterministic, two signals (either suffices): the legacy environment
    marker ``LEARN_UKRAINIAN_DISPATCH_TASK_ID``, or the session checkout
    under the primary's ``.worktrees/dispatch/<agent>/<task>/``
    (layout A is binding, so that path shape is unambiguous).
    """
    task_id = os.environ.get("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "").strip()
    if task_id:
        agent = os.environ.get("LEARN_UKRAINIAN_DISPATCH_AGENT", "").strip()
        return agent or args.agent, task_id
    try:
        dispatch_root = Path(args.primary_checkout or args.repo_root).resolve() / ".worktrees" / "dispatch"
        relative = Path(args.project_dir).resolve().relative_to(dispatch_root)
    except (OSError, ValueError):
        return None
    parts = relative.parts
    if len(parts) >= 2 and parts[0] and parts[1]:
        return parts[0], parts[1]
    return None


def _recorded_lease_owner(args: argparse.Namespace) -> tuple[str, str]:
    """Best-effort read of the recorded lease owner for the informational line.

    Never raises and never evaluates liveness or claims anything: a dispatch
    worker does not participate in lease semantics at all (#7827).
    """
    try:
        thread_handoff = _import_thread_handoff()
        lease_path = thread_handoff.repo_local_path(
            Path(args.repo_root), thread_handoff.default_thread_lease_path(args.agent)
        )
        raw, _corrupt = thread_handoff._read_lease_json(lease_path)
    except Exception:
        return "unknown", "unknown"
    if not isinstance(raw, dict):
        return "none", "n/a"
    owner = raw.get("owner_thread_id")
    generation = raw.get("generation")
    owner_text = owner.strip() if isinstance(owner, str) and owner.strip() else "none"
    generation_text = str(generation) if isinstance(generation, int) and generation >= 1 else "n/a"
    return owner_text, generation_text


def phase_thread_lease(args: argparse.Namespace) -> dict[str, Any]:
    if not args.claim_lease:
        return {"status": "skipped", "reason": "not a claude lane"}
    # #7827: a headless dispatch worker shares the agent
    # family's checkout state with the orchestrator that legitimately holds
    # the per-agent thread lease. Evaluating the lease here would conflict
    # with that live owner on every dispatch, so the worker neither claims
    # nor evaluates it; orchestrator sessions (no dispatch context) keep
    # today's behavior exactly.
    dispatch_identity = _dispatch_worker_identity(args)
    if dispatch_identity is not None:
        worker_agent, worker_task = dispatch_identity
        owner, generation = _recorded_lease_owner(args)
        return {
            "status": "ok",
            "generation": "",
            # The shell hook surfaces takeover_banner as an INFO line when the
            # lease phase reports "ok"; reusing that channel keeps the hook
            # unchanged.
            "takeover_banner": (
                f"dispatch worker ({worker_agent}/{worker_task}): thread lease not evaluated; "
                f"owner {owner} generation {generation}"
            ),
            "dispatch_worker": {"agent": worker_agent, "task_id": worker_task},
        }
    if not args.session_id:
        return {
            "status": "stop",
            "context": (
                "ERROR: Cannot acquire durable thread lease: SessionStart did not provide a "
                "current thread id. Stop; do not drive this queue."
            ),
        }
    try:
        thread_handoff = _import_thread_handoff()
        rc, out, err = _run_cli_inprocess(
            thread_handoff.main,
            [
                "--repo-root",
                args.repo_root,
                "claim-thread-lease",
                "--agent",
                args.agent,
                "--current-thread-id",
                args.session_id,
            ],
        )
    except Exception as exc:
        crash = _crash(exc)
        crash["context"] = (
            "ERROR: LEASE CLAIM HELPER CRASHED — stop; lease state UNKNOWN; do NOT "
            f"force-release.\nError: {crash['error']}"
        )
        return crash
    if rc != 0:
        # The claim ran to a real refusal. Distinguish the exact structured
        # conflict status from every other outcome — a malformed/empty payload
        # OR a structured-but-non-conflict status such as {"status": "error"}
        # is a HELPER FAILURE, not a business conflict (issue #6411 / CF review
        # on #6414 findings 2-3): only status == "conflict" may be labeled
        # DURABLE THREAD LEASE CONFLICT.
        payload = _parse_protocol_payload(out, err)
        if isinstance(payload, dict) and payload.get("status") == "conflict":
            return {
                "status": "stop",
                "context": (
                    "ERROR: DURABLE THREAD LEASE CONFLICT — stop; do not cold-start or drive "
                    f"this queue.\nOutput:\n{out.strip() or err.strip()}"
                ),
            }
        status_note = f"status={payload.get('status')!r}" if isinstance(payload, dict) else "unstructured output"
        return {
            "status": "crashed",
            "error": f"claim-thread-lease rc={rc} with {status_note}",
            "context": (
                "ERROR: LEASE CLAIM FAILED WITHOUT A STRUCTURED CONFLICT VERDICT — stop; lease "
                f"state UNKNOWN; do NOT force-release.\nOutput:\n{(out or err).strip()}"
            ),
        }
    # rc == 0 requires PROOF, not just a clean exit: valid JSON with an
    # explicit success status. A malformed/empty payload — or any status
    # other than "acquired" (fresh claim) or "refreshed" (legitimate
    # same-thread/process resume of the unchanged lease helper, still
    # exit 0) — must not fall through to an unconditional ok (CF review on
    # #6414 finding 2; round-3 finding: "refreshed" was wrongly rejected).
    payload = _parse_protocol_payload(out, err)
    if not isinstance(payload, dict) or payload.get("status") not in ("acquired", "refreshed"):
        status_note = f"status={payload.get('status')!r}" if isinstance(payload, dict) else "unstructured output"
        return {
            "status": "crashed",
            "error": f"claim-thread-lease rc=0 without an acquired/refreshed verdict ({status_note})",
            "context": (
                "ERROR: LEASE CLAIM RETURNED SUCCESS WITHOUT A STRUCTURED ACQUIRED/REFRESHED "
                f"VERDICT — stop; lease state UNKNOWN; do NOT force-release.\nOutput:\n{(out or err).strip()}"
            ),
        }
    generation = str(payload.get("generation") or "")
    banner_parts: list[str] = []
    replaced = payload.get("replaced_owner_thread_id")
    if replaced:
        banner_parts.append(
            f"THREAD LEASE TAKEOVER: this session (generation {payload.get('generation')}) "
            f"replaced owner {replaced} -- reason: {payload.get('takeover_reason', 'unknown')}."
        )
    corrupt = payload.get("recovered_from_corrupt_lease")
    if corrupt:
        banner_parts.append(f"THREAD LEASE HEALED: on-disk lease was corrupt and was reset -- {corrupt}.")
    return {"status": "ok", "generation": generation, "takeover_banner": "\n".join(banner_parts)}


def phase_rollover_detect(args: argparse.Namespace) -> dict[str, Any]:
    if not args.detect:
        return {"status": "skipped", "reason": "native task continuity"}
    family_args: list[str] = []
    if args.task_family:
        family_args = ["--task-family", args.task_family]
    stream_args: list[str] = []
    if getattr(args, "stream", ""):
        stream_args = ["--stream", args.stream]
    cto_target = getattr(args, "cto_target", None)
    if cto_target:
        if not args.stream or not args.session_id:
            return {
                "status": "stop", "detect_status": "blocked",
                "context": "ERROR: CTO_ROLLOVER_DESTINATION_UNVERIFIED. Stop.",
            }
        try:
            from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused, codex_account_home
            from lu_machinery.session_supervisor import (
                CtoDesignationRefused,
                _env_positive_int,
                resolve_cto_designation,
            )

            project_dir = getattr(args, "project_dir", "") or ""
            observed_model = getattr(args, "observed_model", "") or ""
            resolved = resolve_cto_designation(
                provider=cto_target,
                claude_config_dir=os.environ.get("CLAUDE_CONFIG_DIR") if cto_target == "claude" and os.environ.get("CLAUDE_CONFIG_DIR") else None,
                model=observed_model or None,
                workspace=Path(project_dir) if project_dir else None,
                expected_revision=_env_positive_int(os.environ, "CTO_DESIGNATION_REVISION"),
                expected_digest=os.environ.get("CTO_DESIGNATION_DIGEST") or None,
                expected_role_sha256=os.environ.get("CTO_DESIGNATION_ROLE_SHA256") or None,
            )
            if (
                cto_target == "codex"
                and os.environ.get("CODEX_HOME")
                and Path(os.environ["CODEX_HOME"]).resolve(strict=True)
                != codex_account_home(resolved["account"]).resolve(strict=True)
            ):
                raise CtoDesignationRefused("CTO_DESIGNATION_ACCOUNT_MISMATCH")
        except CtoDesignationRefused as exc:
            return {"status": "stop", "detect_status": "blocked", "context": f"ERROR: {exc.code}. Stop."}
        except (CodexAccountRefused, OSError, RuntimeError, ValueError):
            return {
                "status": "stop", "detect_status": "blocked",
                "context": "ERROR: CTO_DESIGNATION_ACCOUNT_MISMATCH. Stop.",
            }
        stream_args += [
            "--cto-target", cto_target,
            "--cto-designation-revision", str(resolved["revision"]),
            "--cto-designation-digest", str(resolved["designation_digest"]),
        ]
        receipt = os.environ.get("CTO_LAUNCHER_ROLLOVER_RECEIPT", "")
        if receipt:
            stream_args += ["--cto-receipt", receipt]
    base = [
        "--repo-root",
        args.repo_root,
        "detect",
        "--agent",
        args.agent,
        "--current-thread-id",
        args.session_id or "",
        *family_args,
        *stream_args,
    ]
    try:
        thread_handoff = _import_thread_handoff()
        rc, out, err = _run_cli_inprocess(thread_handoff.main, [*base, "--format", "json"])
    except Exception as exc:
        return _crash(exc)

    def _formatted() -> tuple[int, str, str]:
        return _run_cli_inprocess(thread_handoff.main, [*base, "--format", "session-start"])

    if rc != 0:
        payload = _parse_protocol_payload(out, err)
        error_code = str(payload.get("error_code") or "") if isinstance(payload, dict) else ""
        if cto_target and error_code.startswith(("CTO_ROLLOVER_", "CTO_DESIGNATION_", "CTO_CODEX_")):
            return {"status": "stop", "detect_status": "blocked", "context": f"ERROR: {error_code}. Stop."}
        if error_code == "MULTIPLE_LIVE_PENDING_ROLLOVERS":
            try:
                frc, fout, _ferr = _formatted()
            except Exception as exc:
                return _crash(exc)
            # detect exits 2 for the ambiguous case in every format; the
            # session-start rendering is the deliverable, not a failure.
            if frc in {0, 2} and fout.startswith(thread_handoff.MULTIPLE_PENDING_SESSION_START_HEADER):
                return {"status": "stop", "context": fout, "detect_status": "ambiguous"}
            return {
                "status": "stop",
                "context": (
                    "ERROR: MULTIPLE live pending rollovers — do not cold-start; bind one exact "
                    f"candidate.\nFormatting lookup failed:\n{fout or 'no output'}\n"
                    f"Detection output:\n{out}"
                ),
            }
        return {
            "status": "crashed",
            "error": f"detect rc={rc}",
            "context": f"ERROR: thread_handoff.py detect failed. Stop.\nOutput:\n{(out or err).strip()}",
        }
    payload = _parse_protocol_payload(out, err)
    if payload is None:
        return {
            "status": "crashed",
            "error": "detect output was not valid JSON",
            "context": (f"ERROR: thread_handoff.py detect output could not be parsed. Stop.\nOutput:\n{(out or err)}"),
        }
    detect_status = str(payload.get("status") or "")
    if detect_status == "directed" and cto_target:
        try:
            context = thread_handoff.render_cto_session_start(payload, args.session_id)
        except Exception as exc:
            return _crash(exc)
        return {"status": "ok", "context": context, "detect_status": "directed"}
    if detect_status in {"ambiguous", "pending_start", "resumed"}:
        try:
            frc, fout, ferr = _formatted()
        except Exception as exc:
            return _crash(exc)
        if frc != 0:
            return {
                "status": "crashed",
                "error": f"detect --format session-start rc={frc}",
                "context": (f"ERROR: thread_handoff.py detect failed. Stop.\nOutput:\n{(fout or ferr).strip()}"),
            }
        return {"status": "stop", "context": fout, "detect_status": detect_status}
    if detect_status == "none":
        if payload.get("skipped_foreign") or payload.get("skipped_stale"):
            try:
                frc, fout, ferr = _formatted()
            except Exception as exc:
                return _crash(exc)
            if frc != 0:
                return {
                    "status": "crashed",
                    "error": f"detect --format session-start rc={frc}",
                    "context": fout or ferr,
                }
            return {"status": "ok", "detect_status": "none", "context": fout}
        return {"status": "ok", "detect_status": "none"}
    return {
        "status": "stop",
        "context": f"ERROR: Unexpected detect status: {detect_status}",
        "detect_status": detect_status,
    }


def phase_stack_drift(args: argparse.Namespace) -> dict[str, Any]:
    """Write the private drift report. The session payload stays status-only.

    Installed versions, host paths, and addresses belong in the report file.
    A probe failure does not stop the session and does not explain itself here.
    """
    try:
        from lu_machinery.ops.host_stack_drift import write_report

        sink = io.StringIO()
        with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            write_report(Path(args.project_dir), canonical_root=Path(args.repo_root))
    except Exception:
        return {"status": "crashed"}
    return {"status": "ok"}


# --- entrypoint ---------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", required=True, help="runtime state root")
    parser.add_argument("--project-dir", required=True, help="session project directory (may be a worktree)")
    parser.add_argument(
        "--primary-checkout",
        help="validated primary checkout for the version pin, branch checks and dispatch worktree detection",
    )
    parser.add_argument("--agent", required=True)
    parser.add_argument("--session-id", default="")
    parser.add_argument(
        "--record-session-id",
        default="",
        help=(
            "Official hook session id for the session-record phase. Distinct from "
            "--session-id (the durable thread-lease/rollover identity) so each "
            "consumer keys its own store by the right id; falls back to "
            "--session-id when omitted."
        ),
    )
    parser.add_argument("--transcript-path", default="")
    parser.add_argument("--source", default="")
    parser.add_argument("--observed-model", default="")
    parser.add_argument("--agent-type", default="")
    parser.add_argument("--profile-id", default="")
    parser.add_argument("--task-family", default="")
    parser.add_argument("--claim-lease", action="store_true")
    parser.add_argument("--detect", action="store_true")
    parser.add_argument("--stream", default="")
    parser.add_argument("--cto-target", choices=("claude", "codex"), help="Verify the launcher-frozen CTO transfer.")
    args = parser.parse_args(argv)

    result: dict[str, Any] = {
        "session_record": phase_session_record(args),
        "python_version": phase_python_version(args),
        "primary_main": phase_primary_main(args),
    }
    # Verify a directed receipt before touching the destination's thread lease.
    # The undirected Claude path still reports its authoritative lease verdict first.
    directed = phase_rollover_detect(args) if args.cto_target else None
    expected_directed = bool(os.environ.get("CTO_LAUNCHER_ROLLOVER_RECEIPT"))
    if directed is not None and (
        directed.get("detect_status") == "blocked"
        or (expected_directed and directed.get("detect_status") != "directed")
        or (args.cto_target == "codex" and directed.get("detect_status") not in {"none", "directed"})
    ):
        result["thread_lease"] = {"status": "skipped", "reason": "CTO rollover unverified"}
        result["rollover_detect"] = directed
    else:
        result["thread_lease"] = phase_thread_lease(args)
        if result["thread_lease"]["status"] in {"stop", "crashed"}:
            result["rollover_detect"] = {"status": "skipped", "reason": "lease verdict is authoritative"}
        else:
            result["rollover_detect"] = directed if directed is not None else phase_rollover_detect(args)

    if (args.agent == "codex" or args.agent.startswith("codex-")) and _dispatch_worker_identity(args) is not None:
        # Host-wide diagnostics belong to the operator session. A worker's
        # required checks must finish even when the host scan cannot.
        result["stack_drift"] = {"status": "skipped", "reason": "dispatched Codex worker"}
    else:
        result["stack_drift"] = phase_stack_drift(args)

    json.dump(result, sys.stdout, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
