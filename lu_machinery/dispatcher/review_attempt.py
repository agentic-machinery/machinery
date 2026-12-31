"""Execute one bound formal review attempt (#12114).

Admission (``admit``) runs in the dispatch command before anything is created: the
prompt must be the exact render of the attempt's manifest with this dispatch's ids
(``check_review_contract`` and ``check_prompt``), its Sources tool requirements must be
granted, and every pinned input must equal the dispatch commit's bytes, so a refused
tree leaves the attempt id unspent.

Execution (``run``) runs in the task's supervisor once its record exists: the actual
checkout is verified again, the attempt id is claimed (the exclusive empty ledger),
the per-attempt Sources server, sidecar and scoped home are prepared on that claim,
and the seat runs through the agent runtime's attempt boundary
(``agent_runtime.runner.invoke`` with ``review_attempt_tool_config``) with the
rendered prompt's exact bytes. The runtime owns the OS boundary, egress proxy and
Sources socket; there is no fallback to an ordinary launch. The recorder
(``scripts.review.record``) later binds the saved result to this record.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from lu_machinery.common import json_depth
from lu_machinery.dispatcher import store
from lu_machinery.dispatcher.store import RefusalError, RefusalReason
from lu_machinery.dispatcher.types import StartRefusal


def admit(
    args: Any,
    prompt: bytes,
    binding: dict,
    repo: Path,
    sha: str,
    manifest_bytes: bytes | None = None,
) -> dict:
    """Refuse a bound launch whose prompt, tools or pinned inputs do not match; return its review contract."""
    from lu_machinery.agent_runtime.review_mcp import (
        ReviewToolRequirementsRefused,
        check_review_contract,
        check_review_tool_requirements,
    )
    from lu_machinery.orchestration.worktree_claims import required_review_input_root
    from lu_machinery.review.product_hooks import attempt_hooks
    from lu_machinery.review.render_contract import ReviewContractError

    access = args.review_access or "isolated"
    if access == "full" and not args.full_checkout:
        raise RefusalError(RefusalReason.REVIEW_ATTEMPT_OPTIONS,
                           "review_attempt_full_checkout_required: full review access needs --full-checkout")
    if args.output_schema is not None:
        raise RefusalError(RefusalReason.REVIEW_ATTEMPT_OPTIONS,
                           "attempt_output_schema_unsupported: a bound attempt returns its review document")
    from lu_machinery.agent_runtime.attempt_boundary import codex_review_subscriptions

    if args.codex_account is not None and args.codex_account not in codex_review_subscriptions():
        # The runtime boundary stages the named subscription account's own login (_route); an API-billed route
        # has no per-attempt spending cap, so it is refused, never substituted.
        raise RefusalError(RefusalReason.REVIEW_ATTEMPT_OPTIONS,
                           f"review_attempt_account_unsupported: codex account {args.codex_account!r}")
    if args.prompt_file in (None, "-"):
        raise RefusalError(RefusalReason.REVIEW_PROMPT,
                           "review_attempt_prompt_file_required: a bound attempt's prompt is a rendered --prompt-file")
    try:
        raw_manifest = manifest_bytes if manifest_bytes is not None else Path(args.review_attempt).read_bytes()
    except OSError as exc:
        raise RefusalError(RefusalReason.REVIEW_MANIFEST,
                           f"attempt_manifest_hash_mismatch: could not read manifest ({exc})") from None
    expected_sha = binding.get("manifest_sha256")
    if expected_sha is not None and store.digest(raw_manifest) != expected_sha:
        raise RefusalError(RefusalReason.REVIEW_MANIFEST,
                           "attempt_manifest_hash_mismatch: the manifest changed after admission")
    text = prompt.decode("utf-8")
    ids = dict(review_id=binding["review_id"], attempt_id=binding["attempt_id"])
    # A dry run starts nothing that could outlive a change of the manifest, so it reads the file in place.
    dry_run = getattr(args, "dry_run", False)
    with contextlib.nullcontext() if dry_run else tempfile.TemporaryDirectory(prefix="lu-review-manifest-") as snapshot_dir:
        snapshot_path = Path(args.review_attempt)
        if snapshot_dir is not None:
            snapshot_path = Path(snapshot_dir) / (snapshot_path.name or "manifest.yaml")
            snapshot_path.write_bytes(raw_manifest)
        try:
            contract = check_review_contract(Path(args.prompt_file), text, **ids)
            checked = attempt_hooks().check_prompt(
                text,
                snapshot_path,
                repo_root=Path(required_review_input_root(contract)),
                prompts_dir=Path(contract["server_checkout"]) / "scripts/review/prompts",
                recorded_prompts_dir=Path(contract["render_checkout"]) / "scripts/review/prompts",
                files_read=contract["recorded_files_read"],
                template_sha256=contract["recorded_template_sha256"],
                recorded_templates=contract["recorded_templates"],
                review_access=access,
                machinery_dependencies=contract["machinery_dependencies"],
                **ids,
            )
        except ReviewContractError as exc:
            raise RefusalError(RefusalReason.REVIEW_PROMPT, str(exc)) from None
    if not checked.passed:
        raise RefusalError(RefusalReason.REVIEW_PROMPT, "prompt_render_invalid: " + "; ".join(checked.errors))
    try:
        manifest = yaml.safe_load(raw_manifest)
    except yaml.YAMLError as exc:
        raise RefusalError(RefusalReason.REVIEW_MANIFEST, f"attempt_manifest_invalid: {exc}") from None
    if not isinstance(manifest, dict):
        raise RefusalError(RefusalReason.REVIEW_MANIFEST, "attempt_manifest_invalid: manifest must be a YAML mapping")
    if manifest.get("kind") == "lexical":
        from lu_machinery.review.model_catalog import routing_model

        effort = routing_model("execution_routing", "lexical_review", "effort")
        if args.review_profile != "ukrainian" or not args.review_author_model or args.effort != effort:
            raise RefusalError(RefusalReason.REVIEW_ATTEMPT_OPTIONS,
                               f"lexical_review_identity_required: use Ukrainian profile, author model and {effort} effort")
    try:
        check_review_tool_requirements(text, access)
    except ReviewToolRequirementsRefused as exc:
        raise RefusalError(RefusalReason.REVIEW_TOOLS_REQUIRED, str(exc)) from exc
    _check_pins_at_commit(repo, sha, manifest)
    return contract


def _check_pins_at_commit(repo: Path, sha: str, manifest_source: Path | dict[str, Any]) -> None:
    """Every manifest pin must hold the dispatch commit's bytes, before a worktree or record exists."""
    from lu_machinery.review.product_hooks import attempt_hooks

    manifest = manifest_source if isinstance(manifest_source, dict) else yaml.safe_load(manifest_source.read_bytes())
    for _, entry in attempt_hooks().pinned_entries(manifest):
        shown = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "blob", f"{sha}:{entry['path']}"],
            capture_output=True, timeout=60, check=False,
        )
        if shown.returncode or hashlib.sha256(shown.stdout).hexdigest() != entry["sha256"]:
            raise RefusalError(RefusalReason.REVIEW_PIN_MISMATCH,
                               f"full_review_tree_mismatch: {entry['path']} at {sha} is not the manifest's pinned input")


@dataclass
class Outcome:
    status: str
    error: str | None
    text: str | None
    sources_calls: int | None
    identity: dict
    trace: list = field(default_factory=list)
    start_refusal: StartRefusal | None = None
    refusal_reason: RefusalReason | None = None
    session_id: str | None = None


def run(spec: Any, record: dict, prompt: str, deadlines: tuple[float, int, int]) -> Outcome:
    """Claim, prepare and run the bound attempt of ``record``; never falls back to an unbounded launch."""
    # runner.py imports the top-level ``ai_llm`` package (``scripts/ai_llm``), and the supervisor runs as
    # ``python -m`` from the repository root, which does not put ``scripts/`` on ``sys.path``.
    scripts_dir = str(Path(__file__).resolve().parents[1])
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from lu_machinery.agent_runtime import runner
    from lu_machinery.agent_runtime.attempt_boundary import verify_full_review_tree
    from lu_machinery.agent_runtime.errors import (
        AgentRuntimeError,
        AgentStalledError,
        AgentTimeoutError,
        AgentUnavailableError,
        RateLimitedError,
        RulesCoreDeliveryError,
        RulesCoreMissingError,
    )
    from lu_machinery.agent_runtime.result import AgyTelemetry
    from lu_machinery.agent_runtime.review_mcp import prepare_review_attempt, review_attempt_tool_config
    from lu_machinery.review.isolation import ReviewIsolationError
    from lu_machinery.review.product_hooks import attempt_hooks

    ledger = attempt_hooks().ledger()
    binding, access = record["review_attempt"], record.get("review_access") or "isolated"
    manifest = Path(record["options"]["review_attempt"])
    workspace = Path(record["worktree_path"])
    unknown = dict(resolved_model="unknown", resolved_model_known=False, resolved_model_source="unobserved")
    from lu_machinery.review.language_lane import is_ukrainian_review

    ukrainian = is_ukrainian_review(record)
    if ukrainian:
        record.setdefault("claims_total", 0)
        record.setdefault("claims_unsupported", 0)
        record.setdefault("unknown_items", 0)
        record.setdefault("dropped_claims", [])
    refusal_reason = RefusalReason.REVIEW_RULES_BINDING
    try:
        from lu_machinery.review.render_contract import check_rules_dependency

        contract = record.get("review_contract") or {}
        check_rules_dependency((contract.get("machinery_dependencies") or {}).get("rules_core"), prompt)
        refusal_reason = RefusalReason.REVIEW_PROMPT_CHANGED
        if hashlib.sha256(prompt.encode("utf-8")).hexdigest() != contract.get("prompt_sha256"):
            raise ValueError("review_render_record_stale: prompt changed after admission; re-render")
        refusal_reason = RefusalReason.REVIEW_TREE_CHANGED
        if access == "full":
            verify_full_review_tree(manifest, workspace)
        refusal_reason = RefusalReason.REVIEW_TRACE_BINDING
        if (refusal := _trace_context_refusal(record, spec.options)) is not None:
            raise ValueError(refusal)  # before the claim, like the account below: the attempt id stays unspent
        refusal_reason = RefusalReason.REVIEW_ACCOUNT_BINDING
        _bind_codex_account(spec)  # before the claim, so a refused account leaves the attempt id unspent
        _bind_agy_account(spec)
        refusal_reason = RefusalReason.REVIEW_ATTEMPT_CLAIM
        store.check_review_attempt(binding, claim=True, owner=record["task_id"])
        refusal_reason = RefusalReason.REVIEW_ISOLATION_SETUP
        plan = prepare_review_attempt(
            binding["review_id"], binding["attempt_id"], manifest, spec.agent,
            receipts_root=store.receipts_root(), review_contract=record.get("review_contract"),
            review_access=access, checkout_root=workspace, claimed=True,
            agy_account=spec.agy_account if spec.agent == "agy" else None,
        )
        refusal_reason = RefusalReason.REVIEW_MANIFEST_CHANGED
        if plan.manifest_sha256 != binding["manifest_sha256"]:
            raise ValueError("attempt_manifest_hash_mismatch: the manifest changed after admission")
        refusal_reason = RefusalReason.REVIEW_TOOL_CONFIG
        tool_config = review_attempt_tool_config(
            plan, manifest_path=manifest, input_root=record["review_contract"]["input_root"], cwd=workspace,
            task_id=record["task_id"], model=spec.model, effort=spec.effort, review_access=access,
            review_profile=record.get("review_profile") or "code",
            base_tool_config=_route(spec, record),
        )
    except (OSError, ValueError, ReviewIsolationError) as exc:
        return Outcome("failed", f"review_attempt_refused: {exc}"[:500], None, None, unknown,
                       start_refusal=StartRefusal.REVIEW_SETUP, refusal_reason=refusal_reason)
    hard, silence, initial = deadlines
    egress_evidence: dict = {}
    try:
        result = runner.invoke(
            spec.agent, prompt, mode="read-only", cwd=workspace, model=spec.model, task_id=record["task_id"],
            tool_config=dict(tool_config), entrypoint="dispatch", hard_timeout=int(hard) if hard else 86400,
            stdout_silence_timeout=silence or None, initial_response_timeout=initial or None, effort=spec.effort,
            allow_runner_failover=False,
            rules_core_delivery=runner.RulesCoreDelivery.BOUND,
            attempt_evidence=egress_evidence,
        )
    except (AgentTimeoutError, AgentStalledError) as exc:
        # Record the deadline the way an ordinary dispatched task does (worker.supervise, DeadlineExpired).
        from lu_machinery.dispatcher.watchdog import DeadlineExpired

        seconds = exc.hard_timeout if isinstance(exc, AgentTimeoutError) else exc.stall_timeout
        sources = "AGY conversation stream or model request" if spec.agent == "agy" else None
        expired = DeadlineExpired([spec.agent], exc.kind, seconds, activity_sources=sources,
                                  last_output_at=exc.last_output_at)
        record.update(kill_reason=expired.kind, stderr_excerpt=expired.diagnostic)
        if expired.last_output_at is not None:
            record["last_output_at"] = expired.last_output_at
        return Outcome("timeout", expired.diagnostic[:500], None, _ledger_count(ledger, plan.ledger_path), unknown)
    except RateLimitedError as exc:
        return Outcome("rate_limited", str(exc)[:500], None, _ledger_count(ledger, plan.ledger_path), unknown)
    except (AgentUnavailableError, RulesCoreDeliveryError, RulesCoreMissingError) as exc:
        # The runner can retry AGY after a provider fault even for a bound attempt.
        telemetry = getattr(exc, "agy_telemetry", None)
        diagnostic: RefusalReason | None
        if spec.agent == "agy" and (not isinstance(telemetry, AgyTelemetry) or telemetry.attempts):
            diagnostic = None
        elif str(exc).startswith("formal attempt filesystem boundary refused:"):
            diagnostic = RefusalReason.REVIEW_FILESYSTEM_BOUNDARY
        elif isinstance(exc, (RulesCoreDeliveryError, RulesCoreMissingError)):
            diagnostic = RefusalReason.REVIEW_RULES_UNAVAILABLE
        else:
            diagnostic = RefusalReason.REVIEW_RUNTIME_UNAVAILABLE
        return Outcome("failed", str(exc)[:500], None, _ledger_count(ledger, plan.ledger_path), unknown,
                       start_refusal=diagnostic.bucket if diagnostic else None, refusal_reason=diagnostic)
    except AgentRuntimeError as exc:
        return Outcome("failed", str(exc)[:500], None, _ledger_count(ledger, plan.ledger_path), unknown)
    finally:
        # Cancellation unwinds past Outcome. The supervisor still settles this
        # same record, so preserve cleanup's evidence here on every exit.
        exported_session = egress_evidence.pop("session", None)
        record["review_attempt_egress"] = egress_evidence
        if isinstance(exported_session, dict):
            record["session"] = exported_session
    # Only an identity the runtime observed from the provider is attested; a requested model never is.
    known = result.identity_state == "observed"
    identity = dict(
        resolved_model=result.observed_model if known else "unknown",
        resolved_model_known=known,
        resolved_model_source=result.observed_model_source if known else "unobserved",
    )
    ok = result.ok and bool(result.response.strip())
    error = None if ok else (result.failure_code or result.stderr_excerpt or "provider returned no successful response")
    response_text = result.response if ok else None
    if ukrainian and ok and response_text:
        from lu_machinery.review.review_contract import ContractError, validate_ukrainian_reply_claims

        try:
            response_text, validation = validate_ukrainian_reply_claims(
                response_text, ledger_path=plan.ledger_path, binding=binding,
            )
            record.update(
                claims_total=validation.claims_total,
                claims_unsupported=validation.claims_unsupported,
                unknown_items=validation.unknown_items,
                dropped_claims=[dict(claim) for claim in validation.dropped_claims],
            )
        except ContractError as exc:
            ok, error = False, f"review_claim_validation_refused: {exc}"
    # The seat's Sources calls, with each retained body or the reason it is missing.
    calls = getattr(result, "tool_calls", None) or ()
    retained_bodies = missing_bodies = 0
    trace = []
    for call in calls:
        name = str(call.get("name") or "")
        if name.startswith("mcp__sources__"):
            if call.get("output_missing") or not call.get("result"):
                missing_bodies += 1
            else:
                retained_bodies += 1
        entry = {key: call.get(key) for key in ("name", "arguments", "timestamp")}
        if call.get("output_missing"):
            entry["output_missing"] = call["output_missing"]
        elif call.get("result") is not None:
            entry["result"] = call["result"]
        trace.append(_redacted(json_depth.loads(json.dumps(entry, default=str), max_depth=512)))
    record["sources_bodies_retained"] = retained_bodies
    record["sources_bodies_missing"] = missing_bodies
    if ok:
        # The isolated runtime owns this immutable, read-only review envelope. Its only
        # product is the validated document. Compare this claim independently at settlement.
        record["changes_report"] = {"files": [], "outside": []}
        record["changes_report_source"] = "bound_review_runtime"
    return Outcome("done" if ok else "failed", error, response_text if ok else None,
                   _ledger_count(ledger, plan.ledger_path), identity, trace,
                   session_id=getattr(result, "session_id", None))


def _bind_codex_account(spec: Any) -> None:
    """Run this supervisor as the attempt's Codex account; the default account keeps its environment.

    The runtime runs the attempt in this process, which supervises only this task, and attributes its
    usage and rate limits to the account of this process's ``CODEX_HOME`` (``usage.current_codex_account``).
    The binder refuses an unbound home, an ambient conflict or a missing login.
    """
    if spec.agent != "codex":
        return
    from lu_machinery.agent_runtime.attempt_boundary import codex_review_subscriptions
    from lu_machinery.agent_runtime.codex_accounts import (
        DEFAULT_CODEX_ACCOUNT,
        codex_account_env,
        resolve_codex_account_label,
    )

    label = resolve_codex_account_label(spec.codex_account)
    if label not in codex_review_subscriptions():
        raise ValueError("review_attempt_account_unsupported")
    if label != DEFAULT_CODEX_ACCOUNT:
        os.environ["CODEX_HOME"] = codex_account_env(label, os.environ)["CODEX_HOME"]


def _bind_agy_account(spec: Any) -> None:
    """Attribute this supervisor's AGY usage records and runtime headroom to the attempt's AGY account.

    The runtime runs the attempt in this process, which supervises only this task; its runner writes the usage
    records and reads the rate limits of the account bound here (``usage.bind_agy_account``), never another's.
    """
    if spec.agent != "agy":
        return
    from lu_machinery.agent_runtime import usage

    usage.bind_agy_account(spec.agy_account)


def _route(spec: Any, record: dict) -> dict:
    """The admitted credential route, carried into the runtime exactly as dispatch recorded it."""
    from lu_machinery.agent_runtime.attempt_boundary import CLAUDE_ACCOUNT_KEY, resolve_claude_account_label
    from lu_machinery.dispatcher import admission

    route: dict = {"run_nonce": record["run_nonce"]}
    task_id = record.get("task_id") if isinstance(record.get("task_id"), str) else getattr(spec, "task_id", None)
    if isinstance(task_id, str) and task_id:
        route["session_task_id"] = task_id
    if spec.agent == "codex":
        from lu_machinery.agent_runtime.attempt_boundary import CODEX_ACCOUNT_KEY
        from lu_machinery.agent_runtime.codex_accounts import resolve_codex_account_label

        # The boundary stages this account's own login and no other (stage_codex_account_auth).
        route[CODEX_ACCOUNT_KEY] = resolve_codex_account_label(spec.codex_account)
    if spec.agent == "agy" and spec.agy_account is not None:
        from lu_machinery.agent_runtime.agy_accounts import resolve_agy_account_label
        from lu_machinery.agent_runtime.attempt_boundary import AGY_ACCOUNT_KEY

        # The boundary copies this account's own login into the attempt home, as the read-only sandbox does.
        route[AGY_ACCOUNT_KEY] = resolve_agy_account_label(spec.agy_account)
    if spec.agent == "claude":
        # The boundary authenticates as this label and verifies its binding again at use.
        route[CLAUDE_ACCOUNT_KEY] = resolve_claude_account_label(spec.claude_account)
        budget = admission.claude_budget(spec.claude_account, spec.options.get("max_budget_usd"))
        if budget is not None:
            route["max_budget_usd"] = budget
    return route


def _redacted(value: Any) -> Any:
    """A JSON value with every string redacted, mapping keys included, so that it stays valid JSON."""
    from lu_machinery.secret_redactor import redact_text, redact_value

    if isinstance(value, dict):
        value = redact_value(value)  # also blanks the values of secret-named keys
        return {redact_text(key): _redacted(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redacted(item) for item in value]
    return redact_text(value) if isinstance(value, str) else value


def _ledger_count(ledger: Any, path: Path) -> int | None:
    """The attempt's Sources receipts, read from the ledger the outside server wrote."""
    try:
        return len(ledger.records(path))
    except (OSError, ValueError, ledger.LedgerError):
        return None


def _trace_context_refusal(record: dict, options: object) -> str | None:
    """Why this supervisor's ``TRACEPARENT`` must not reach ``runner.invoke``, or None (TRACETEL-1128 Slice 3).

    The same check the supervisor runs before either launch path (``emit.task_trace_refusal``), repeated at this
    boundary: the record's and the options' trace agree and the supervisor environment names exactly that span.
    """
    from lu_machinery.telemetry import emit

    return emit.task_trace_refusal(record, options, os.environ)
