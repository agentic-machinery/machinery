"""CLI for the local-code-review closeout workflow.

Ties together target resolution, scope-baseline freezing/breakers, findings
adjudication, and reviewer resolution behind one state file so an agent
driving the skill in ``agents_extensions/shared/skills/local-code-review/``
can call a subcommand per step instead of re-deriving the logic by hand.

State lives in a single JSON file (``--state-file``, an ``.agent/`` scratch
path by convention) for the duration of one closeout review. Every
subcommand is read-mostly against the repo — nothing here runs ``ruff --fix``,
formatters, generators, or any other mutating command.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

if __package__ in (None, ""):  # run as a file: put the repository root on sys.path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

if TYPE_CHECKING:
    from lu_machinery.review.findings import FindingsLedger
    from lu_machinery.review.scope_baseline import ScopeBaseline
    from lu_machinery.review.target_resolution import ReviewTarget


def _load_common(name: str) -> Any:
    if name == "json_depth":
        from lu_machinery.common import json_depth

        return json_depth
    if name == "sanitized_git_env":
        from lu_machinery.common.git_context import sanitized_git_env

        return sanitized_git_env
    if name == "MachineryConfigError":
        from lu_machinery.common.repo_root import MachineryConfigError

        return MachineryConfigError
    from lu_machinery.common import task_store_paths

    return getattr(task_store_paths, name)


def _load_fleet_or_identity(name: str) -> Any:
    if name == "claude_account_lane":
        from lu_machinery.fleet import claude_account_lane

        return claude_account_lane
    if name == "credit_lane":
        from lu_machinery.fleet import credit_lane

        return credit_lane
    from lu_machinery import identity

    return getattr(identity, name)


def _load_review_symbol(name: str) -> Any:
    if name == "compute_target_input_fingerprint":
        from lu_machinery.review.evidence import compute_target_input_fingerprint

        return compute_target_input_fingerprint
    if name in {"FindingEvent", "FindingsLedger", "FindingsLedgerError"}:
        from lu_machinery.review import findings

        return getattr(findings, name)
    if name in {"REVIEW_SELECTION_PROFILES", "VALID_REVIEW_PROFILES", "VALID_RISKS", "invocation_model"}:
        from lu_machinery.review import model_catalog

        return getattr(model_catalog, name)
    if name in {
        "BranchFactsError",
        "authorship_exclude_sha",
        "collect_branch_review_facts",
        "refuse_excluded_only_range",
    }:
        from lu_machinery.review import record_cf_verdict

        return getattr(record_cf_verdict, name)
    if name in {"LineageRefused", "ReviewRecordsUnreadable", "pr_safety_refused_families"}:
        from lu_machinery.review import review_lineage

        return getattr(review_lineage, name)
    if name in {"REVIEW_CANDIDATES", "RedTeamResolution", "ResolverInputs", "resolve_reviewer"}:
        from lu_machinery.review import reviewer_resolver

        return getattr(reviewer_resolver, name)
    if name in {"ScopeBaseline", "check_cycle_convergence_breaker", "check_expansion_breaker"}:
        from lu_machinery.review import scope_baseline

        return getattr(scope_baseline, name)
    if name == "git_changed_paths":
        from lu_machinery.review.security_paths import git_changed_paths

        return git_changed_paths
    from lu_machinery.review import target_resolution

    return getattr(target_resolution, name)


_LAZY_LOADERS: dict[str, Callable[[str], Any]] = {
    **dict.fromkeys(
        (
            "json_depth",
            "sanitized_git_env",
            "MachineryConfigError",
            "kernel_follows_write_path",
            "require_not_direct_task_store_path",
            "tasks_dir",
            "write_path_argument",
        ),
        _load_common,
    ),
    **dict.fromkeys(
        ("claude_account_lane", "credit_lane", "UNKNOWN_AUTHOR_FAMILY", "resolve_author_family"),
        _load_fleet_or_identity,
    ),
    **dict.fromkeys(
        (
            "compute_target_input_fingerprint",
            "FindingEvent",
            "FindingsLedger",
            "FindingsLedgerError",
            "REVIEW_SELECTION_PROFILES",
            "VALID_REVIEW_PROFILES",
            "VALID_RISKS",
            "invocation_model",
            "BranchFactsError",
            "authorship_exclude_sha",
            "collect_branch_review_facts",
            "refuse_excluded_only_range",
            "LineageRefused",
            "ReviewRecordsUnreadable",
            "pr_safety_refused_families",
            "REVIEW_CANDIDATES",
            "RedTeamResolution",
            "ResolverInputs",
            "resolve_reviewer",
            "ScopeBaseline",
            "check_cycle_convergence_breaker",
            "check_expansion_breaker",
            "git_changed_paths",
            "ReviewTarget",
            "TargetResolutionError",
            "_origin_github_repo",
            "diff_against_base",
            "repository_target_error",
            "resolve_branch_target",
            "resolve_local_target",
            "resolve_review_repository",
            "resolve_review_target",
            "rev_parse",
        ),
        _load_review_symbol,
    ),
}
_LAZY_CACHE: dict[str, Any] = {}


def __getattr__(name: str) -> Any:
    if name in _LAZY_CACHE:
        return _LAZY_CACHE[name]
    loader = _LAZY_LOADERS.get(name)
    if loader is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = loader(name)
    _LAZY_CACHE[name] = value
    return value


def _lazy(name: str) -> Any:
    mod = sys.modules[__name__]
    if name in mod.__dict__:
        return mod.__dict__[name]
    return __getattr__(name)


def _write_path_arg(raw: str) -> Path:
    path: Path = _lazy("write_path_argument")(raw)
    return path


_CLI_RISKS = ("critical", "high", "low", "medium")

BEHAVIOR_PROOF_SCHEMA_VERSION = "behavior-proof.v1"


class CloseoutStateError(RuntimeError):
    """The canonical closeout state is malformed or cannot be read."""


class _ReviewerTimeout(BaseException):
    """Keep the CLI deadline out of the resolver's recoverable read errors."""


def _reviewer_timeout(signum: int, frame: object) -> None:
    raise _ReviewerTimeout


def _load_state(state_file: Path) -> dict:
    if not state_file.exists():
        return {
            "target": None,
            "target_args": None,
            "baseline": None,
            "behavior_proof": {},
            "cycle_outstanding_counts": [],
            "findings": [],
        }
    try:
        state = _lazy("json_depth").loads(state_file.read_text(encoding="utf-8"), max_depth=512)
    except (OSError, UnicodeDecodeError) as exc:
        raise CloseoutStateError(f"state_unreadable:{exc}") from exc
    except json.JSONDecodeError as exc:
        raise CloseoutStateError(f"state_invalid_json:{exc.msg}") from exc
    if not isinstance(state, dict):
        raise CloseoutStateError("state_must_be_object")
    return state


def _require_writable_path(path: Path, *, label: str) -> None:
    try:
        _lazy("require_not_direct_task_store_path")(path, label=label)
    except ValueError as exc:
        raise CloseoutStateError(str(exc)) from None


def _save_state(state_file: Path, state: dict) -> None:
    _require_writable_path(state_file, label="closeout state")
    if not _lazy("kernel_follows_write_path")(state_file):
        raise CloseoutStateError(
            f"state_unwritable: {state_file} is a directory, or a component of it cannot be followed"
        )
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    except OSError as exc:
        raise CloseoutStateError(f"state_unwritable:{exc}") from exc


def _target_from_dict(data: object) -> ReviewTarget:
    from lu_machinery.common.commit_id import is_commit_id

    if not isinstance(data, dict):
        raise CloseoutStateError("target_must_be_object")
    mode = data.get("mode")
    base_sha = data.get("base_sha")
    head_sha = data.get("head_sha")
    changed_paths = data.get("changed_paths")
    non_test_loc = data.get("non_test_loc")
    clean_tree = data.get("clean_tree")
    description = data.get("description")
    base_ref_name = data.get("base_ref_name")
    head_ref_name = data.get("head_ref_name")
    if mode not in {"local", "commit", "branch", "pr"}:
        raise CloseoutStateError("target_mode_invalid")
    if not all(value is None or is_commit_id(value) for value in (base_sha, head_sha)):
        raise CloseoutStateError("target_sha_invalid")
    if not isinstance(changed_paths, list) or not all(isinstance(path, str) and path for path in changed_paths):
        raise CloseoutStateError("target_changed_paths_invalid")
    if not isinstance(non_test_loc, int) or isinstance(non_test_loc, bool) or non_test_loc < 0:
        raise CloseoutStateError("target_non_test_loc_invalid")
    if not isinstance(clean_tree, bool):
        raise CloseoutStateError("target_clean_tree_invalid")
    if not isinstance(description, str) or not description.strip():
        raise CloseoutStateError("target_description_invalid")
    if base_ref_name is not None and (not isinstance(base_ref_name, str) or not base_ref_name.strip()):
        raise CloseoutStateError("target_base_ref_invalid")
    if head_ref_name is not None and (not isinstance(head_ref_name, str) or not head_ref_name.strip()):
        raise CloseoutStateError("target_head_ref_invalid")
    target: ReviewTarget = _lazy("ReviewTarget")(
        mode=mode,
        base_sha=base_sha,
        head_sha=head_sha,
        changed_paths=tuple(changed_paths),
        non_test_loc=non_test_loc,
        clean_tree=clean_tree,
        description=description,
        base_ref_name=base_ref_name,
        head_ref_name=head_ref_name,
    )
    return target


def _target_args_from_state(state: dict) -> dict:
    target_args = state.get("target_args")
    if target_args is None:
        return {}
    if not isinstance(target_args, dict):
        raise CloseoutStateError("target_args_must_be_object")
    return target_args


def _ledger_from_state(state: dict) -> FindingsLedger:
    finding_event = _lazy("FindingEvent")
    ledger: FindingsLedger = _lazy("FindingsLedger").from_events(
        finding_event(**raw) for raw in state.get("findings", [])
    )
    return ledger


def _parse_positive_pr_arg(raw: str) -> int:
    from lu_machinery.orchestration.fleet_repos import parse_ascii_positive_int

    parsed = parse_ascii_positive_int(raw)
    if parsed is None:
        raise argparse.ArgumentTypeError(f"invalid positive ASCII PR number: {raw!r}")
    return parsed


def _cmd_target(args: argparse.Namespace) -> int:
    state = _load_state(args.state_file)
    if state.get("baseline"):
        print(
            json.dumps(
                {
                    "error": (
                        "baseline already frozen for this state file — the target is immutable "
                        "once frozen; start a new review with a new --state-file"
                    )
                }
            ),
            file=sys.stderr,
        )
        return 1
    target_resolution_error = _lazy("TargetResolutionError")
    repository_target_error = _lazy("repository_target_error")
    try:
        repo_root = _lazy("resolve_review_repository")(
            Path(args.repo_root).resolve(),
            args.repo,
            mode=args.mode,
            commit=args.commit,
            branch=args.branch,
            base=args.base,
        )
        expected_head_sha = None
        if args.mode == "pr":
            previous_args = _target_args_from_state(state)
            if (
                previous_args.get("mode") == "pr"
                and previous_args.get("pr") == args.pr
                and state.get("target") is not None
            ):
                expected_head_sha = _target_from_dict(state["target"]).head_sha
        target = _lazy("resolve_review_target")(
            args.mode,
            repo_root,
            commit=args.commit,
            branch=args.branch,
            base=args.base,
            pr_number=args.pr,
            expected_head_sha=expected_head_sha,
        )
    except (target_resolution_error, OSError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"error": str(repository_target_error(args.repo, exc))}), file=sys.stderr)
        return 1
    except UnicodeDecodeError:
        print(
            json.dumps(
                {
                    "error": str(
                        repository_target_error(
                            args.repo, target_resolution_error("checkout origin is not valid ASCII")
                        )
                    )
                }
            ),
            file=sys.stderr,
        )
        return 1

    state["target"] = asdict(target)
    # PR mode has no --base or --branch. Keep the refs GitHub named so a later
    # resolve-reviewer excludes the default branch and matches branch-only
    # safety-filter refusal records.
    stored_base = target.base_ref_name if args.mode == "pr" else args.base
    stored_branch = target.head_ref_name if args.mode == "pr" else args.branch
    state["target_args"] = {
        "repo_root": str(repo_root),
        "mode": args.mode,
        "commit": args.commit,
        "branch": stored_branch,
        "base": stored_base,
        "pr": args.pr,
    }
    _save_state(args.state_file, state)
    print(json.dumps(asdict(target), indent=2))
    return 0


# code and infra select a reviewer. ukrainian only freezes a behavior-proof carrier.
PROOF_CARRIER_PROFILES = frozenset({"code", "infra", "ukrainian"})


def _cmd_freeze(args: argparse.Namespace) -> int:
    profile = args.review_profile.strip().casefold()
    if profile not in PROOF_CARRIER_PROFILES:
        print(
            json.dumps(
                {
                    "error": (
                        f"unsupported local-code-review profile {args.review_profile!r}; "
                        "learner-content semantic review belongs to track-completion via "
                        "post-build-review"
                    )
                }
            ),
            file=sys.stderr,
        )
        return 1
    args.review_profile = profile
    state = _load_state(args.state_file)
    if state.get("baseline"):
        print(
            json.dumps(
                {
                    "error": (
                        "baseline already frozen for this state file — freeze may only be called "
                        "once; start a new review with a new --state-file"
                    )
                }
            ),
            file=sys.stderr,
        )
        return 1
    if state.get("target") is None:
        print(json.dumps({"error": "no target resolved yet — run the `target` subcommand first"}), file=sys.stderr)
        return 1

    target = _target_from_dict(state["target"])
    baseline = _lazy("ScopeBaseline").freeze(
        issue_ref=args.issue,
        intended_behavior=args.intended_behavior,
        non_goals=args.non_goals,
        owner_boundary=args.owner_boundary,
        target=target,
        review_profile=args.review_profile,
        risk=args.risk,
    )
    state["baseline"] = {
        "issue_ref": baseline.issue_ref,
        "intended_behavior": baseline.intended_behavior,
        "non_goals": baseline.non_goals,
        "owner_boundary": baseline.owner_boundary,
        "target": asdict(baseline.target),
        "review_profile": baseline.review_profile,
        "risk": baseline.risk,
        "frozen_files": sorted(baseline.frozen_files),
        "frozen_non_test_loc": baseline.frozen_non_test_loc,
    }
    state["cycle_outstanding_counts"] = []
    _save_state(args.state_file, state)
    print(baseline.render())
    return 0


def _baseline_from_state(state: dict) -> ScopeBaseline:
    data = state.get("baseline")
    if not isinstance(data, dict):
        raise CloseoutStateError("baseline_must_be_object")
    required_strings = (
        "issue_ref",
        "intended_behavior",
        "non_goals",
        "owner_boundary",
        "review_profile",
        "risk",
    )
    for key in required_strings:
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            raise CloseoutStateError(f"baseline_{key}_invalid")
    frozen_files = data.get("frozen_files")
    frozen_non_test_loc = data.get("frozen_non_test_loc")
    if not isinstance(frozen_files, list) or not all(isinstance(path, str) and path for path in frozen_files):
        raise CloseoutStateError("baseline_frozen_files_invalid")
    if not isinstance(frozen_non_test_loc, int) or isinstance(frozen_non_test_loc, bool) or frozen_non_test_loc < 0:
        raise CloseoutStateError("baseline_frozen_non_test_loc_invalid")
    target = data.get("target")
    if not isinstance(target, dict):
        raise CloseoutStateError("baseline_target_invalid")
    baseline: ScopeBaseline = _lazy("ScopeBaseline")(
        issue_ref=data["issue_ref"],
        intended_behavior=data["intended_behavior"],
        non_goals=data["non_goals"],
        owner_boundary=data["owner_boundary"],
        target=_target_from_dict(target),
        review_profile=data["review_profile"],
        risk=data["risk"],
        frozen_files=frozenset(frozen_files),
        frozen_non_test_loc=frozen_non_test_loc,
    )
    return baseline


def _cmd_check_expansion(args: argparse.Namespace) -> int:
    """Re-measure the frozen target's mode against its current state.

    Local mode measures the working tree. Branch and PR modes measure the
    explicit current head from its merge base with the stored base branch,
    excluding unrelated changes integrated from that branch. Commit mode
    retains its frozen parent. The frozen baseline and receipts never change.

    The diff runs in the repository stored with the target. ``--repo-root``
    is only the fallback when that stored root is absent, so a worktree
    ``HEAD`` frozen by ``target`` is the ``HEAD`` measured here.
    """
    state = _load_state(args.state_file)
    if state.get("baseline") is None:
        print(json.dumps({"error": "no frozen baseline yet — run `freeze` first"}), file=sys.stderr)
        return 1
    baseline = _baseline_from_state(state)
    target_args = _target_args_from_state(state)
    stored_root = target_args.get("repo_root")
    if isinstance(stored_root, str) and stored_root.strip():
        repo_root = Path(stored_root)
    else:
        repo_root = Path(args.repo_root).resolve()
    mode = target_args.get("mode") or baseline.target.mode

    target_resolution_error = _lazy("TargetResolutionError")
    try:
        if mode == "local":
            current = _lazy("resolve_local_target")(repo_root)
            current_files = frozenset(current.changed_paths)
            current_non_test_loc = current.non_test_loc
        else:
            if not args.current_head:
                print(
                    json.dumps(
                        {
                            "error": (
                                f"check-expansion for mode={mode!r} requires --current-head "
                                "(the explicit reviewed head after any committed fixes) — "
                                "a clean local working tree is not evidence that committed "
                                "fixes were re-measured against the frozen baseline"
                            )
                        }
                    ),
                    file=sys.stderr,
                )
                return 1
            if not baseline.target.base_sha:
                print(
                    json.dumps({"error": f"frozen baseline for mode={mode!r} has no base_sha to re-diff against"}),
                    file=sys.stderr,
                )
                return 1
            current_head_sha = _lazy("rev_parse")(repo_root, args.current_head)
            if mode in {"branch", "pr"}:
                base = target_args.get("base")
                if not isinstance(base, str) or not base.strip():
                    raise target_resolution_error(f"check-expansion for mode={mode!r} requires the stored base branch")
                if mode == "pr":
                    base = f"refs/remotes/origin/{base}"
                current = _lazy("resolve_branch_target")(repo_root, current_head_sha, base)
                current_files = frozenset(current.changed_paths)
                current_non_test_loc = current.non_test_loc
            else:
                changed_paths, non_test_loc = _lazy("diff_against_base")(
                    repo_root, baseline.target.base_sha, current_head_sha
                )
                current_files = frozenset(changed_paths)
                current_non_test_loc = non_test_loc
    except target_resolution_error as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    except UnicodeDecodeError:
        print(json.dumps({"error": "repository metadata is not valid UTF-8"}), file=sys.stderr)
        return 1

    result = _lazy("check_expansion_breaker")(baseline, current_files, current_non_test_loc)
    print(json.dumps({"triggered": result.triggered, "reason": result.reason}, indent=2))
    return 0


def _cmd_record_cycle(args: argparse.Namespace) -> int:
    state = _load_state(args.state_file)
    if state.get("baseline") is None:
        print(json.dumps({"error": "no frozen baseline yet — run `freeze` first"}), file=sys.stderr)
        return 1
    if args.outstanding_count < 0:
        print(
            json.dumps({"error": f"--outstanding-count must be >= 0, got {args.outstanding_count}"}),
            file=sys.stderr,
        )
        return 1
    state.setdefault("cycle_outstanding_counts", []).append(args.outstanding_count)
    result = _lazy("check_cycle_convergence_breaker")(state["cycle_outstanding_counts"])
    _save_state(args.state_file, state)
    print(
        json.dumps(
            {"triggered": result.triggered, "reason": result.reason, "history": state["cycle_outstanding_counts"]},
            indent=2,
        )
    )
    return 0


def _checkout_git(repo_root: Path, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env=_lazy("sanitized_git_env")(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CloseoutStateError(f"git {args[0]} unavailable") from exc
    if proc.returncode:
        raise CloseoutStateError(f"git {args[0]} failed")
    return proc.stdout.strip()


def _checkout_repository(repo_root: Path) -> str:
    """``owner/name`` of the checkout's GitHub origin, which task records must name.

    Parsed exactly as target resolution parses it: a case-insensitive, exact
    ``github.com`` host, so a lookalike host is never read as a repository.
    """
    target_resolution_error = _lazy("TargetResolutionError")
    origin: str | None
    try:
        origin = _lazy("_origin_github_repo")(repo_root)
    except target_resolution_error as exc:
        raise CloseoutStateError(f"repository unknown: {exc}") from exc
    except (OSError, subprocess.TimeoutExpired):
        origin = None
    if origin is None:
        raise CloseoutStateError("repository unknown: pass --repository owner/name")
    return origin


def _resolve_on_authority(args: argparse.Namespace) -> int:
    from lu_machinery.fleet_comms import peer_relay

    is_coordinator = peer_relay.placed_coordinator()
    state = _load_state(args.state_file)
    target_args = _target_args_from_state(state)
    if (target_args.get("mode") not in {"pr", "branch"} or state.get("target") is None
            or args.review_mode != "cross_family" or not args.author_model or args.author_family
            or any((args.task_root, args.language_lane,
                    args.data_egress_policy, args.isolation_required))):
        raise CloseoutStateError("relay_review_options_unsupported: an own-branch cross-family PR review is required")
    if is_coordinator and target_args.get("pr") is None:
        raise CloseoutStateError("relay_review_options_unsupported: placed coordinator resolution requires a PR target")
    target = _target_from_dict(state["target"])
    repository = args.repository
    if repository is None:
        root = target_args.get("repo_root")
        if not isinstance(root, str) or not root:
            raise CloseoutStateError("target_repo_root_missing")
        repository = _checkout_repository(Path(root))
    fields = {
        "repo": repository, "head": target.head_sha, "pr": target_args.get("pr"),
        "author_model": args.author_model,
        "profile": args.review_profile.strip().casefold(), "risk": args.risk, "domain": args.domain.strip().casefold(),
        "first_seat_model": args.first_seat_model,
        "claude_account": args.claude_account, "owned_path": args.owned_path,
        "subject_seat": args.subject_seat, "subject_family": args.subject_family,
        "required_capability": args.required_capability,
    }
    if not is_coordinator:
        fields["branch"] = target_args.get("branch")
    try:
        if is_coordinator:
            code, output = peer_relay.coordinator_call("turn-review-resolve", fields)
        else:
            code, output = peer_relay.review_call("review-resolve", fields)
        result = _lazy("json_depth").loads(output, max_depth=64)
        if not isinstance(result, dict):
            raise ValueError("relay_review_reply_invalid")
    except ValueError as exc:
        raise CloseoutStateError(str(exc)) from None
    state["resolved_reviewer"] = result
    _save_state(args.state_file, state)
    print(json.dumps(result, indent=2))
    return code


def resolve_placed_pr(
    repo: str, repository: str, number: int, head: str, author_model: str, fields: Mapping[str, Any],
) -> tuple[int, dict[str, Any]]:
    """Run the usual resolver against an authority-verified PR using main's own bindings and meters."""
    import io
    from contextlib import redirect_stdout
    from tempfile import TemporaryDirectory

    from lu_machinery.dispatcher import git

    target_resolution_error = _lazy("TargetResolutionError")
    try:
        root, _ = git.resolve_repo(repo)
        target = _lazy("resolve_review_target")("pr", root, pr_number=number, expected_head_sha=head)
        if target.head_sha != head:
            return 1, {"selected": None, "reason_code": "relay_review_head_moved"}
    except (OSError, ValueError, target_resolution_error, subprocess.SubprocessError):
        return 1, {"selected": None, "reason_code": "relay_review_target_unavailable"}
    with TemporaryDirectory(prefix="peer-review-") as directory:
        state_file = Path(directory) / "state.json"
        resolved_branch = (
            fields["branch"]
            if isinstance(fields.get("branch"), str) and fields["branch"].strip()
            else target.head_ref_name
        )
        _save_state(state_file, {"target": asdict(target), "target_args": {
            "repo_root": str(root), "mode": "pr", "pr": number, "base": target.base_ref_name,
            **({"branch": resolved_branch} if isinstance(resolved_branch, str) and resolved_branch.strip() else {}),
        }})
        argv = ["--state-file", str(state_file), "resolve-reviewer", f"--repository={repository}",
                f"--author-model={author_model}"]
        for key in ("profile", "domain", "risk", "claude_account", "first_seat_model"):
            if key in fields:
                flag = "review-profile" if key == "profile" else key.replace("_", "-")
                argv.append(f"--{flag}={fields[key]}")
        for key in ("owned_path", "subject_seat", "subject_family", "required_capability"):
            argv.extend(f"--{key.replace('_', '-')}={item}" for item in fields.get(key, ()))
        with redirect_stdout(io.StringIO()):
            code = main(argv)
        result = _load_state(state_file).get("resolved_reviewer")
    if not isinstance(result, dict):
        return 1, {"selected": None, "reason_code": "relay_review_resolution_unavailable"}
    snapshot = result.get("routing_snapshot")
    if not isinstance(snapshot, dict):  # pre-routing failure may contain the location of main's task store
        if result.get("reason_code") == "AUTHOR_UNRESOLVED" and result.get("missing_author_help"):
            return 1, {
                "selected": None, "reason_code": "AUTHOR_UNRESOLVED", "fail_closed_reason": result["missing_author_help"],
            }
        if result.get("reason_code") == _lazy("ReviewRecordsUnreadable").reason_code:
            return 1, {
                "selected": None, "reason_code": result["reason_code"], "fail_closed_reason": result["fail_closed_reason"],
            }
        return code or 1, {
            "selected": None, "reason_code": result.get("reason_code") or "relay_review_resolution_unavailable",
        }
    if snapshot.get("freshness") != "fresh":
        return 1, {"selected": None, "reason_code": "relay_review_routing_unavailable", "routing_snapshot": snapshot}
    # Only the decision and its policy trace cross the relay. The meters and
    # credit-account data stay with the routing authority.
    for candidate in [result.get("selected"), *result.get("quorum", []), *result.get("advisory", []), *result.get("trace", [])]:
        if isinstance(candidate, dict):
            for key in ("capacity", "credit", "selection_score"):
                candidate.pop(key, None)
    result.pop("claude_account", None)
    return code, result


def _cmd_resolve_reviewer(args: argparse.Namespace) -> int:
    if os.environ.get("LU_PLACED_WORKTREE"):
        from lu_machinery.fleet_comms import peer_relay

        if peer_relay.placed_review():
            if args.routing_snapshot_file:
                raise CloseoutStateError("relay_review_options_unsupported: the authority supplies the routing snapshot")
            return _resolve_on_authority(args)
    automation = args.author_family == "automation"
    if automation and args.author_model is not None:
        raise CloseoutStateError("--author-family automation cannot be combined with --author-model")
    if not automation and args.author_model is None:
        raise CloseoutStateError("pass --author-model or --author-family automation")
    profile = args.review_profile.strip().casefold()
    domains = _lazy("REVIEW_SELECTION_PROFILES") if profile == "ukrainian" else _lazy("VALID_REVIEW_PROFILES")
    if args.domain.strip().casefold() not in domains:
        print(
            json.dumps(
                {
                    "selected": None,
                    "fail_closed_reason": (
                        f"unsupported local-code-review domain {args.domain!r}; learner-content "
                        "semantic review belongs to track-completion via post-build-review"
                    ),
                },
                indent=2,
            )
        )
        return 1
    credit_lane = _lazy("credit_lane")
    if args.routing_snapshot_file:
        routing_snapshot = _lazy("json_depth").loads(Path(args.routing_snapshot_file).read_text(encoding="utf-8"), max_depth=512)
        snapshot_source = "file"
    else:
        routing_snapshot = credit_lane.read_routing_budget(timeout=8.0)
        snapshot_source = "live"
    diagnostics = routing_snapshot.get("diagnostics") if isinstance(routing_snapshot, dict) else None
    freshness, fallback_reason = credit_lane.snapshot_freshness(diagnostics)
    if routing_snapshot is None:
        fallback_reason = "live routing snapshot unavailable"
    snapshot_receipt = {
        "source": snapshot_source,
        "freshness": freshness,
        "fallback_reason": fallback_reason or None,
    }
    state = _load_state(args.state_file)
    target = _target_from_dict(state["target"]) if state.get("target") is not None else None
    if automation and (target is None or target.mode == "local"):
        raise CloseoutStateError("AUTHOR_UNRESOLVED: automation requires a committed target with a verified app-bot author")
    if args.review_profile.strip().casefold() in {"code", "infra"} and target is None and not args.owned_path:
        raise CloseoutStateError("review_target_required: resolve the target first or supply --owned-path")
    changed_paths = target.changed_paths if target else ()
    facts = None
    safety_refused_families: frozenset[str] = frozenset()
    if target:
        # numstat display paths compact renames (a/{old => new}/file). Read
        # literal filenames from the frozen endpoints instead of parsing that
        # presentation; --no-renames exposes both names, including deletions.
        target_args = _target_args_from_state(state)
        repo_root_value = target_args.get("repo_root")
        if not isinstance(repo_root_value, str) or not repo_root_value:
            raise CloseoutStateError("target_repo_root_missing")
        repo_root = Path(repo_root_value)
        target_resolution_error = _lazy("TargetResolutionError")
        try:
            base_sha = _lazy("rev_parse")(repo_root, "HEAD") if target.mode == "local" else target.base_sha
            if base_sha is None:
                raise CloseoutStateError("target_sha_invalid")
            literal_paths = _lazy("git_changed_paths")(repo_root, base_sha, target.head_sha)
        except target_resolution_error as exc:
            raise CloseoutStateError(str(exc)) from exc
        except UnicodeDecodeError as exc:
            raise CloseoutStateError("repository metadata is not valid UTF-8") from exc
        changed_paths = tuple(dict.fromkeys((*changed_paths, *literal_paths)))
        if target.mode != "local":
            # A committed target has complete Git authorship: select from the
            # same facts the verdict recorder accepts (#9739). --author-model is
            # added to them, never substituted for them.
            branch_facts_error = _lazy("BranchFactsError")
            lineage_refused = _lazy("LineageRefused")
            machinery_config_error = _lazy("MachineryConfigError")
            try:
                head_sha = target.head_sha
                if head_sha is None:
                    raise CloseoutStateError("target_sha_invalid")
                raw_base = target_args.get("base")
                exclude = _lazy("authorship_exclude_sha")(repo_root, base_branch=raw_base if isinstance(raw_base, str) else None)
                # Resolution previews the explicit plan on the frozen target.
                # Executing dispatch and publication still require the writer's
                # admission receipt; this read-only preview creates no allowance.
                history = (
                    _checkout_git(repo_root, "rev-list", f"{target.base_sha}..{target.head_sha}").split()
                    if args.review_mode == "red_team"
                    else ()
                )
                task_root = (Path(args.task_root) if args.task_root else _lazy("tasks_dir")()).absolute()
                target_repository = args.repository or _checkout_repository(repo_root)
                # The author trailer can point into the same store. Diagnose a damaged record before attribution.
                target_pr = target_args.get("pr") if type(target_args.get("pr")) is int else None
                raw_branch = target_args.get("branch")
                target_branch = raw_branch.strip() if isinstance(raw_branch, str) and raw_branch.strip() else None
                if target_branch is None and isinstance(target.head_ref_name, str) and target.head_ref_name.strip():
                    target_branch = target.head_ref_name.strip()
                safety_refused_families = _lazy("pr_safety_refused_families")(
                    task_root,
                    repository=target_repository,
                    number=target_pr,
                    branch=target_branch,
                )
                facts = _lazy("collect_branch_review_facts")(
                    repository=target_repository,
                    repo_root=repo_root,
                    base_tip_sha=base_sha,
                    head_sha=head_sha,
                    task_root=task_root,
                    owned_paths=tuple(args.owned_path or []),
                    subject_seats=tuple(args.subject_seat or []),
                    subject_families=tuple(args.subject_family or []),
                    authorship_exclude_sha=exclude,
                    unknown_history=history,
                )
                _lazy("refuse_excluded_only_range")(facts, repo_root=repo_root, exclude_sha=exclude)
            except (branch_facts_error, CloseoutStateError, lineage_refused, machinery_config_error) as exc:
                failed: dict[str, Any] = {"selected": None}
                if isinstance(exc, _lazy("ReviewRecordsUnreadable")):
                    failed.update(reason_code=exc.reason_code, fail_closed_reason=exc.message)
                else:
                    failed["fail_closed_reason"] = f"branch review facts unavailable: {exc}"
                state["resolved_reviewer"] = failed
                _save_state(args.state_file, state)
                print(json.dumps(failed, indent=2))
                return 1
            unknown_authors = list(facts.unresolved_authors)
            if automation:
                if not facts.app_bot_commits:
                    unknown_authors.append("--author-family automation without a verified app-bot commit")
            elif _lazy("resolve_author_family")(args.author_model, args.author_family) == _lazy("UNKNOWN_AUTHOR_FAMILY"):
                unknown_authors.append(f"--author-model {args.author_model!r}")
            if unknown_authors:
                failed = {
                    "selected": None,
                    "quorum": [],
                    "reason_code": "AUTHOR_UNRESOLVED",
                    "fail_closed_reason": (
                        f"No resolvable author family for {', '.join(unknown_authors)} "
                        f"(task root: {str(task_root)!r})."
                    ),
                    "branch_facts": facts.receipt(),
                }
                # Only a commit SHA and a validated task ID may cross the relay, never the local task root.
                for commit in facts.commits:
                    if commit.missing_task_id:
                        failed["missing_author_help"] = (
                            f"Commit {commit.sha} names task {commit.missing_task_id}, whose record is missing. "
                            "Ask the coordinator to verify the original run and identify its author manually."
                        )
                        break
                state["resolved_reviewer"] = failed
                _save_state(args.state_file, state)
                print(json.dumps(failed, indent=2))
                return 1
    from lu_machinery.agent_runtime.attempt_boundary import DEFAULT_CLAUDE_ACCOUNT

    # A claude reviewer runs as the account the review dispatch binds before
    # admission. --claude-account names that account; omitted, it is the
    # default-account file, else the built-in default (#10619, #10733, #2102).
    # Its seats are judged on that account; one that cannot be resolved or
    # bound removes only the claude seats, and its code is recorded on the receipt.
    claude_account_lane = _lazy("claude_account_lane")
    account = claude_account_lane.resolve_route_account(args.claude_account, strict=False)
    evidence: dict[str, Any] = {"label": account.label, "meter": None}
    if isinstance(routing_snapshot, dict):
        routing_snapshot, evidence = claude_account_lane.select_account(routing_snapshot, account=account)
    if account.api_key:
        evidence = {"label": account.label, "meter": None, "route": "api-key"}
    first_reviewer_family = None
    if args.first_seat_model is not None:
        inv_model = _lazy("invocation_model")
        first_reviewer = next(
            (candidate for candidate in _lazy("REVIEW_CANDIDATES").values()
             if "ukrainian" in candidate.review_profiles
             and inv_model(candidate.invocation) == args.first_seat_model),
            None,
        )
        if profile != "ukrainian" or first_reviewer is None:
            raise CloseoutStateError("--first-seat-model requires the Ukrainian profile and an eligible reviewer model")
        first_reviewer_family = first_reviewer.family

    common: dict[str, Any] = {
        "first_reviewer_family": first_reviewer_family,
        "author_model": args.author_model or "",
        "domain": args.domain,
        "language_lane": args.language_lane,
        "required_capabilities": frozenset(args.required_capability or []),
        "data_egress_policy": args.data_egress_policy,
        "isolation_required": args.isolation_required,
        "routing_snapshot": routing_snapshot,
        "author_family": None if automation else args.author_family,
        "claude_account": account,
        "safety_refused_families": safety_refused_families,
    }
    if facts is not None:
        inputs = facts.resolver_inputs(risk=args.risk, review_profile=args.review_profile, **common)
    else:
        # A preview names its paths' repository like the committed facts do; an
        # unknown origin leaves it None, which keeps the legacy scripts/ relocation.
        repository = args.repository
        if repository is None and target is not None:
            try:
                repository = _checkout_repository(repo_root)
            except CloseoutStateError:
                repository = None
        inputs = _lazy("ResolverInputs")(
            review_profile=args.review_profile,
            risk=args.risk,
            changed_paths=changed_paths,
            subject_seats=frozenset(args.subject_seat or []),
            subject_families=frozenset(args.subject_family or []),
            owned_paths=tuple(args.owned_path or []),
            repository=repository,
            **common,
        )
    resolution = _lazy("resolve_reviewer")(inputs, review_mode=args.review_mode)
    payload: dict[str, Any] = {
        "selected": asdict(resolution.selected) if resolution.selected else None,
        "routing_snapshot": snapshot_receipt,
        # Named only when claude seats were judged on another account than the lane row's.
        **(
            {"claude_account": {**evidence, "source": account.source}}
            if account.resolved and account.label != DEFAULT_CLAUDE_ACCOUNT
            else {}
        ),
        "branch_facts": facts.receipt() if facts is not None else None,
        "quorum": [asdict(q) for q in resolution.quorum],
        "quorum_rule": resolution.quorum_rule,
        "advisory": [asdict(a) for a in resolution.advisory],
        "trace": [asdict(t) for t in resolution.trace],
        "substitution_note": resolution.substitution_note,
        "policy_version": resolution.policy_version,
        "catalog_reviewed_on": resolution.catalog_reviewed_on,
        "resolved_risk": resolution.resolved_risk,
        "fail_closed_reason": resolution.fail_closed_reason,
    }
    if resolution.reason_code:
        payload["reason_code"] = resolution.reason_code
    if safety_refused_families:
        payload["safety_refused_families"] = sorted(safety_refused_families)
    if resolution.review_scopes:
        scopes = {scope.reviewer_family: asdict(scope) for scope in resolution.review_scopes}
        payload["quorum"] = [{**asdict(seat), "scope": scopes[seat.family]} for seat in resolution.quorum]
    if not account.resolved:
        payload["claude_account_unresolved"] = account.refusal
        if resolution.selected is None and len(resolution.quorum) < 2:
            # Nothing outside the claude seats qualified: name why they could not.
            payload["fail_closed_reason"] = "; ".join(
                part
                for part in (f"claude account unresolved: {account.refusal}", resolution.fail_closed_reason)
                if part
            )
    # Persist the durable receipt: drivers downstream expect the resolution on
    # disk, not just on stdout. Merge with any prior state; without a target,
    # code/infra resolution needs explicit owned paths.
    if args.review_mode == "red_team" and isinstance(resolution, _lazy("RedTeamResolution")):
        payload.update(review_mode=resolution.review_mode, limitation=resolution.limitation)
    state["resolved_reviewer"] = payload
    _save_state(args.state_file, state)
    print(json.dumps(payload, indent=2))
    if payload["fail_closed_reason"]:
        return 1
    # A dual-family quorum or mixed-family pair is a successful
    # resolution: no single reviewer of record, both seats must PASS.
    if len(resolution.quorum) >= 2:
        return 0
    return 1 if resolution.selected is None else 0


def _cmd_finding(args: argparse.Namespace) -> int:
    state = _load_state(args.state_file)
    ledger = _ledger_from_state(state)
    try:
        if args.finding_action == "raise":
            ledger.raise_finding(args.id, summary=args.summary, source=args.source)
        elif args.finding_action == "adjudicate":
            ledger.adjudicate(args.id, disposition=args.disposition, rationale=args.rationale)
        elif args.finding_action == "apply":
            ledger.apply(args.id)
        elif args.finding_action == "skip":
            ledger.skip(args.id, rationale=args.rationale)
        elif args.finding_action == "report":
            print(ledger.render_report())
            return 0
    except _lazy("FindingsLedgerError") as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1

    state["findings"] = [asdict(e) for e in ledger.events()]
    _save_state(args.state_file, state)
    print(json.dumps({"ok": True, "finding_id": args.id}))
    return 0


def _cmd_behavior_proof(args: argparse.Namespace) -> int:
    """Record target-bound behavior proof from the frozen closeout state."""
    state = _load_state(args.state_file)
    if state.get("baseline") is None:
        print(json.dumps({"error": "no frozen baseline yet — run `freeze` first"}), file=sys.stderr)
        return 1
    baseline = _baseline_from_state(state)
    target_args = _target_args_from_state(state)
    repo_root_raw = target_args.get("repo_root")
    if not isinstance(repo_root_raw, str) or not repo_root_raw:
        print(json.dumps({"error": "frozen target has no repository root"}), file=sys.stderr)
        return 1
    try:
        target_input_sha256 = _lazy("compute_target_input_fingerprint")(Path(repo_root_raw), baseline.target)
    except Exception as exc:
        print(json.dumps({"error": f"target_fingerprint_unavailable:{exc}"}), file=sys.stderr)
        return 1

    proof = state.get("behavior_proof", {})
    if not isinstance(proof, dict):
        raise CloseoutStateError("behavior_proof_must_be_object")
    if proof and proof.get("schema_version") != BEHAVIOR_PROOF_SCHEMA_VERSION:
        raise CloseoutStateError("behavior_proof_schema_version_invalid")
    if args.behavior_action == "emit":
        if not any(key in proof for key in ("source_aware", "source_blind")):
            print(json.dumps({"error": "no behavior proof recorded yet"}), file=sys.stderr)
            return 1
        print(json.dumps(proof, indent=2, sort_keys=True))
        return 0

    if args.status == "pass":
        command = args.command.strip() if isinstance(args.command, str) else None
        step = args.step.strip() if isinstance(args.step, str) else None
        has_command = bool(command)
        has_step = bool(step)
        if has_command == has_step:
            print(json.dumps({"error": "passing proof requires --command or --step"}), file=sys.stderr)
            return 1
        if has_command and (not isinstance(args.cwd, str) or not args.cwd.strip()):
            print(json.dumps({"error": "command proof requires --cwd"}), file=sys.stderr)
            return 1
        if args.exit_code is None and (not isinstance(args.result, str) or not args.result.strip()):
            print(json.dumps({"error": "passing proof requires --exit-code or --result"}), file=sys.stderr)
            return 1
        if not isinstance(args.observation, str) or not args.observation.strip():
            print(json.dumps({"error": "passing proof requires --observation"}), file=sys.stderr)
            return 1
        if not isinstance(args.evidence_ref, str) or not args.evidence_ref.strip():
            print(json.dumps({"error": "passing proof requires --evidence-ref"}), file=sys.stderr)
            return 1
        clause: dict[str, object] = {
            # The claim is derived from the frozen baseline; callers cannot
            # provide a competing behavior-surface string.
            "claim": baseline.intended_behavior,
            "target_input_sha256": target_input_sha256,
            "observation": args.observation,
            "evidence_ref": args.evidence_ref,
        }
        if has_command:
            clause["command"] = command
            clause["cwd"] = args.cwd
        else:
            clause["step"] = step
        if args.exit_code is not None:
            clause["exit_code"] = args.exit_code
        else:
            clause["result"] = args.result
        surface: dict[str, object] = {"status": "pass", "clauses": [clause]}
    else:
        if args.status == "n/a" and (not isinstance(args.reason, str) or not args.reason.strip()):
            print(json.dumps({"error": "n/a proof requires --reason"}), file=sys.stderr)
            return 1
        surface = {"status": args.status, "reason": args.reason}

    proof["schema_version"] = BEHAVIOR_PROOF_SCHEMA_VERSION
    if args.surface == "source_blind" and (args.status == "pass" or args.blind_enforced):
        surface["blind_enforced"] = args.blind_enforced
    proof[args.surface] = surface
    state["behavior_proof"] = proof
    _save_state(args.state_file, state)
    print(json.dumps(proof, indent=2, sort_keys=True))
    return 0


def _flatten_comment_pages(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list) and payload and all(isinstance(page, list) for page in payload):
        rows = [row for page in payload for row in page]
    elif isinstance(payload, list):
        rows = payload
    else:
        raise CloseoutStateError("ukrainian_behavior_proof_comments_unavailable")
    if not all(isinstance(row, dict) for row in rows):
        raise CloseoutStateError("ukrainian_behavior_proof_comments_unavailable")
    return rows


def load_pull_request_comments(
    repo_root: Path, repository: str, pr_number: int
) -> tuple[list[dict[str, Any]], str]:
    """Live issue comments with their HTML permalinks, and the authenticated login."""
    from lu_machinery.publish.github import Request, request_run

    def run(request: Any) -> Any:
        completed = request_run(
            request,
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if completed.returncode:
            raise CloseoutStateError("ukrainian_behavior_proof_comments_unavailable")
        try:
            return _lazy("json_depth").loads(completed.stdout or "null", max_depth=512)
        except json.JSONDecodeError as exc:
            raise CloseoutStateError("ukrainian_behavior_proof_comments_unavailable") from exc

    identity = run(Request("read-identity"))
    login = identity.get("login", "").strip() if isinstance(identity, dict) else ""
    if not login:
        raise CloseoutStateError("ukrainian_behavior_proof_identity_unavailable")
    payload = run(Request("read-comments", repo=repository, number=pr_number, paginate=True, slurp=True))
    comments = _flatten_comment_pages(payload)
    return [{**comment, "url": comment.get("html_url")} for comment in comments], login


def _proof_author_attributions(
    repo_root: Path, target: Mapping[str, Any], *, base_branch: str | None = None
) -> list[dict[str, str]]:
    """Model and harness pairs from this change's own ``X-Agent`` trailers.

    Task ids in those trailers resolve in the dispatcher's configured task
    store, not in the reviewed checkout.

    The frozen ``base_sha..head_sha`` range also lists commits merged in from
    the default branch after that base was recorded. Those commits belong to
    other changes. While this head is not yet on that branch, ``git rev-list``
    drops every commit reachable from the default-branch tip. This change's
    own commits, including its merge commits, remain, and an untrailered one
    of those still fails closed. Once the tip already contains this head, it
    also contains the commits this change merged in, so the two sides are no
    longer separable. The exclusion stays off and the frozen range keeps the
    trailer check; falling back to the head alone would skip an earlier
    untrailered commit. A first-parent walk is the wrong cut: the base can be
    the merge's first parent, as when the branch is merged onto an updated base.
    """
    from lu_machinery.review.record_cf_verdict import RecordError, _attribute_trailer

    head = target.get("head_sha")
    base = target.get("base_sha")
    if not isinstance(head, str) or not head:
        raise CloseoutStateError("ukrainian_behavior_proof_requires_head_sha")
    if isinstance(base, str) and base and base != head:
        listed = _checkout_git(repo_root, "rev-list", "--reverse", f"{base}..{head}")
        shas = [sha for sha in listed.split() if sha]
        # Same reachability resolve-reviewer uses: the tip is read, never stored.
        exclude = _lazy("authorship_exclude_sha")(repo_root, base_branch=base_branch)
        if exclude and shas:
            narrowed = _checkout_git(repo_root, "rev-list", "--reverse", f"{base}..{head}", f"^{exclude}")
            own = [sha for sha in narrowed.split() if sha]
            # An empty narrowing means the tip contains this head. Keep ``shas``.
            if own:
                shas = own
    else:
        shas = []
    if not shas:
        shas = [head]
    repository = _checkout_repository(repo_root)
    # The dispatcher's configured store, the same resolver resolve-reviewer uses.
    task_root = _lazy("tasks_dir")().absolute()
    pairs: dict[str, str] = {}
    for sha in shas:
        message = _checkout_git(repo_root, "log", "-1", "--format=%B", sha)
        trailers = re.findall(r"(?m)^X-Agent:\s*(\S+)\s*$", message)
        if len(trailers) != 1 or "/" not in trailers[0]:
            raise CloseoutStateError("ukrainian_behavior_proof_author_trailer_missing")
        trailer = trailers[0]
        harness = trailer.split("/", 1)[0]
        try:
            attribution = _attribute_trailer(sha, trailer, repository=repository, task_root=task_root)
        except RecordError as exc:
            raise CloseoutStateError("ukrainian_behavior_proof_author_model_unresolved") from exc
        models = [model for model in attribution.author_models if isinstance(model, str) and model]
        if not models:
            raise CloseoutStateError("ukrainian_behavior_proof_author_model_unresolved")
        for model in models:
            previous = pairs.get(model)
            if previous is not None and previous != harness:
                raise CloseoutStateError("ukrainian_behavior_proof_author_harness_conflict")
            pairs[model] = harness
    return [{"model": model, "harness": pairs[model]} for model in sorted(pairs)]


def _cmd_behavior_proof_receipt(args: argparse.Namespace) -> int:
    """Write the Ukrainian receipt from the frozen proof and the live PR comments."""
    from lu_machinery.review.review_contract import ContractError, build_ukrainian_behavior_receipt

    raw_receipt_path = args.state_file.with_name(f"{args.state_file.stem}.ukrainian-behavior-proof-receipt.json")
    _require_writable_path(raw_receipt_path, label="behavior-proof receipt")
    state = _load_state(args.state_file)
    if state.get("baseline") is None:
        print(json.dumps({"error": "no frozen baseline yet — run `freeze` first"}), file=sys.stderr)
        return 1
    baseline = _baseline_from_state(state)
    if baseline.review_profile != "ukrainian":
        print(json.dumps({"error": "ukrainian_behavior_proof_requires_profile"}), file=sys.stderr)
        return 1
    proof = state.get("behavior_proof")
    if not isinstance(proof, dict) or "source_aware" not in proof or "source_blind" not in proof:
        print(json.dumps({"error": "ukrainian_behavior_proof_requires_both_surfaces"}), file=sys.stderr)
        return 1
    target_args = _target_args_from_state(state)
    repo_root_raw = target_args.get("repo_root")
    pr_number = target_args.get("pr")
    if not isinstance(repo_root_raw, str) or not repo_root_raw:
        print(json.dumps({"error": "frozen target has no repository root"}), file=sys.stderr)
        return 1
    if not isinstance(pr_number, int) or isinstance(pr_number, bool) or pr_number < 1:
        print(json.dumps({"error": "ukrainian_behavior_proof_requires_pull_request"}), file=sys.stderr)
        return 1
    repo_root = Path(repo_root_raw)
    target = baseline.target
    if not isinstance(target.head_sha, str) or not target.head_sha:
        print(json.dumps({"error": "ukrainian_behavior_proof_requires_head_sha"}), file=sys.stderr)
        return 1
    try:
        repository = _checkout_repository(repo_root)
        comments, login = load_pull_request_comments(repo_root, repository, pr_number)
        named_base = target.base_ref_name
        if not isinstance(named_base, str) or not named_base.strip():
            stored_base = target_args.get("base")
            named_base = stored_base if isinstance(stored_base, str) and stored_base.strip() else None
        attributions = _proof_author_attributions(repo_root, asdict(target), base_branch=named_base)
        input_sha256 = _lazy("compute_target_input_fingerprint")(repo_root, target)
    except CloseoutStateError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    commands = [
        clause["command"]
        for surface_name in ("source_aware", "source_blind")
        for clause in (proof.get(surface_name) or {}).get("clauses") or []
        if isinstance(clause, dict) and isinstance(clause.get("command"), str) and clause["command"].strip()
    ]
    try:
        receipt = build_ukrainian_behavior_receipt(
            behavior_proof=proof,
            frozen_intended_behavior=baseline.intended_behavior,
            comments=comments,
            authenticated_login=login,
            head_sha=target.head_sha,
            author_attributions=attributions,
            target=asdict(target),
            input_sha256=input_sha256,
            issue_ref=baseline.issue_ref,
            scope={"owner_boundary": baseline.owner_boundary},
            tests={"commands": commands, "passed": True},
        )
    except ContractError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    # Re-validate and resolve once before writing so a relative --state-file prints a path reconciliation accepts.
    _require_writable_path(raw_receipt_path, label="behavior-proof receipt")
    if not _lazy("kernel_follows_write_path")(raw_receipt_path):
        raise CloseoutStateError(
            f"receipt_unwritable: {raw_receipt_path} is a directory, or a component of it cannot be followed"
        )
    receipt_path = raw_receipt_path.resolve()
    _require_writable_path(receipt_path, label="behavior-proof receipt")
    receipt_bytes = (json.dumps(receipt, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    try:
        receipt_path.parent.mkdir(parents=True, exist_ok=True)
        receipt_path.write_bytes(receipt_bytes)
    except OSError as exc:
        raise CloseoutStateError(f"receipt_unwritable:{exc}") from exc
    print(
        json.dumps(
            {
                "receipt_path": str(receipt_path),
                "receipt_sha256": "sha256:" + hashlib.sha256(receipt_bytes).hexdigest(),
            },
            indent=2,
        )
    )
    return 0


# Diff-triggered reliability checklist (VERIFY-ADOPT-1117 item 2). The checklist and the judge's
# inputs are read from the merge-base, never from the change under review: a PR that edits them
# is still judged with the copy it started from.
_CHECKLIST_RELATIVE = "config/reliability_checklist.yaml"
_SCHEMA_RELATIVE = "schemas/code-review-findings.v1.schema.json"
_CODE_OWNERS_RELATIVE = "config/code_owners.yaml"
_CODE_OWNER_KEYS = frozenset({"area", "owner", "paths", "ui_qa", "note"})
_CHECKLIST_CHANGES = {
    "A": "added",
    "M": "modified",
    "D": "deleted",
    "R": "renamed",
    "C": "copied",
    "T": "type_changed",
}
_CHECKLIST_TRIGGER_KEYS = frozenset({"paths", "change", "added", "removed"})
_CHECKLIST_ITEM_KEYS = frozenset({"id", "area", "check", "incident", "triggers"})
_CHECKLIST_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_CHECKLIST_EVIDENCE_LIMIT = 5
# Renames and copies, including copies of a file the diff leaves unchanged; both diff passes use
# the same options so every patch header names a file the status list holds.
_CHECKLIST_DETECTION = ("-M", "-C", "--find-copies-harder")
# What judges a change, as classes rather than a file list (a list kept missing siblings):
# - anything named for review or verdicts in the code and agent trees (the review package, verdict
#   parsing, recording, publication, finalization and ground truth, the review MCP, review configs,
#   the reply schema, the queue review gate, the reviewer guard hooks, the review skills);
# - the harnesses that launch a reviewer and validate its reply: the agent runtime and its adapters,
#   the dispatcher, its entry module and its providers, and the agent bridge;
# - what accepts a verdict or lets it land a PR: the Fleet authority's formal-review acceptance and its
#   finalize command, the publisher, the integration sweep, the keeper;
# - what seats the reviewer: the model catalog, substitutions, runtime failover and routing defaults;
# - the rules, and this checklist and ownership map.
# Code that only reports or counts verdicts (dashboards, metrics, stalled-work reports) is outside.
# A diff touching any of them changes its own judge, so it gets the built-in judge-change item, which
# no checklist edit removes.
_JUDGE_PATHS = (
    *(
        f"{tree}/**/*{name}*{rest}"
        for tree in ("lu_machinery", "scripts", "agents_extensions")
        for name in ("review", "verdict")
        for rest in ("", "/**")
    ),
    "**/agent_runtime/**",
    "**/dispatcher/**",
    "**/dispatch.py",
    "**/ai_agent_bridge/**",
    "**/publish/**",
    "**/orchestration/integration_sweep.py",
    "**/orchestration/merge_queue_keeper.py",
    "**/fleet_comms/authority.py",
    "**/fleet_comms/cli.py",
    "**/config/model_catalog.yaml",
    "**/config/agent_fallback_substitutions.yaml",
    "**/config/agent_runtime_failover.yaml",
    "**/config/routing_defaults.yaml",
    "**/config/reliability_checklist.yaml",
    "**/config/code_owners.yaml",
    "**/verify_review.py",
    "agents_extensions/**/rules/**",
)
_JUDGE_CHANGE_ID = "judge-change"
_JUDGE_CHANGE_CHECK = (
    "This diff changes what reviewers read or how a review is judged. Is every changed judge file "
    "reviewed against its merge-base copy (`git show <merge-base>:<path>`), never the head copy, and "
    "does the PR cite the designated approval (rules core P6) that a review policy, reply schema, "
    "rules or checklist change needs?"
)
_JUDGE_CHANGE_INCIDENT = "VERIFY-ADOPT-1117 item 2: a PR could edit the schema and rules that judge it"
_JUDGE_CHANGE_AREA = "rules-skills-policy"


def _glob_regex(pattern: str) -> re.Pattern[str]:
    """A full-path match for ``pattern``: ``**`` spans whole directories, ``*`` and ``?`` stay in one."""
    if not pattern or pattern.startswith("/") or "\x00" in pattern:
        raise CloseoutStateError(f"checklist path glob invalid: {pattern!r}")
    parts: list[str] = []
    segments = pattern.split("/")
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment == "**":
            parts.append(".*" if last else "(?:[^/]+/)*")
            continue
        body = ""
        position = 0
        while position < len(segment):
            char = segment[position]
            if char == "*":
                body += "[^/]*"
            elif char == "?":
                body += "[^/]"
            elif char == "[":
                end = segment.find("]", position + 2)
                if end < 0:
                    raise CloseoutStateError(f"checklist path glob invalid: {pattern!r}")
                inner = segment[position + 1 : end]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                body += "[" + inner.replace("\\", "\\\\") + "]"
                position = end
            else:
                body += re.escape(char)
            position += 1
        parts.append(body if last else body + "/")
    try:
        return re.compile("".join(parts), re.DOTALL)
    except (re.error, OverflowError, RecursionError) as exc:
        raise CloseoutStateError(f"checklist path glob invalid: {pattern!r}") from exc


def _checklist_git(repo_root: Path, *args: str) -> bytes:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            check=False,
            timeout=120,
            env=_lazy("sanitized_git_env")(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CloseoutStateError(f"git {args[0]} unavailable") from exc
    if proc.returncode:
        raise CloseoutStateError(f"git {args[0]} failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout


def _checklist_commit(repo_root: Path, ref: str) -> str:
    if not ref or ref.startswith("-") or any(ord(char) < 0x20 for char in ref):
        raise CloseoutStateError(f"revision invalid: {ref!r}")
    return _checklist_git(repo_root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()


def _checklist_blob(repo_root: Path, commit: str, path: str) -> bytes | None:
    """``path`` at ``commit``, or None when the commit has no such file."""
    listing = _checklist_git(repo_root, "ls-tree", "-z", "--full-tree", commit, "--", path)
    entries = [entry for entry in listing.split(b"\x00") if entry]
    if not entries:
        return None
    meta, _, name = entries[0].partition(b"\t")
    mode, kind, oid = meta.split(b" ")
    if name.decode() != path or kind != b"blob" or mode not in {b"100644", b"100755"}:
        raise CloseoutStateError(f"{path} at {commit} is not a regular file")
    return _checklist_git(repo_root, "cat-file", "blob", oid.decode())


def _checkout_top(repo_root: Path) -> Path:
    """The work tree holding ``repo_root``: the checkout under review, whichever subdirectory names it."""
    raw = _checklist_git(repo_root, "rev-parse", "--show-toplevel").decode("utf-8", "surrogateescape")
    try:
        return Path(raw[:-1] if raw.endswith("\n") else raw).resolve(strict=True)
    except (OSError, RuntimeError) as exc:  # RuntimeError: a symlink loop before 3.13
        raise CloseoutStateError("the checkout's top level is unavailable") from exc


def _checkout_source(path: Path, top: Path, head: str) -> bool:
    """Whether ``path`` (resolved) is a file the checkout under review tracks, so it could be the change itself.

    Tracked means in the work tree's index or in the reviewed head's tree, and a file is matched by
    identity (device and inode), not by name, so a staged deletion, a case alias on a
    case-insensitive filesystem or a hard link still counts. An installed release in an untracked
    virtual environment inside the work tree (``<top>/.venv``) is not checkout source. No path
    comparison decides it: a case alias of the checkout directory names the same files.

    A file in another work tree nested in the checkout (a submodule, a linked worktree or a clone
    below ``top``) counts too: the index lists a submodule only as its gitlink, never the files
    under it, and a nested worktree can hold the reviewed head itself.
    """
    target = _file_identity(path)
    if target is None:
        raise CloseoutStateError("the running checklist file is unavailable")
    top_identity = _file_identity(top)
    nested = False
    for parent in path.parents:
        if _file_identity(parent) == top_identity:
            if nested:
                return True
            break
        nested = nested or _file_identity(parent / ".git") is not None
    names = set(_checklist_git(top, "ls-files", "-z").split(b"\x00"))
    names |= set(_checklist_git(top, "ls-tree", "-r", "-z", "--name-only", "--full-tree", head).split(b"\x00"))
    return any(_file_identity(top / os.fsdecode(name)) == target for name in names - {b""})


def _file_identity(path: Path) -> tuple[int, int] | None:
    """``path``'s device and inode, without following a final symlink; None only when nothing is there.

    Any other failure (a permission error, a symlink loop) cannot show that ``path`` is a different
    file, so the guard fails closed on it.
    """
    try:
        status = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise CloseoutStateError("a path in the checkout under review cannot be inspected") from exc
    return status.st_dev, status.st_ino


def _judge_input(repo_root: Path, top: Path, head: str, merge_base: str, relative: str) -> tuple[bytes, dict[str, str]]:
    """Machinery file ``relative`` as the merge-base holds it, else as the installed package holds it.

    A repository without the file at its merge-base (a consumer repository) cannot change the
    package copy. A package copy inside the checkout under review (``top``) could be the change
    itself, so that read is refused.
    """
    checkout_path = _checkout_relative(relative)
    blob = _checklist_blob(repo_root, merge_base, checkout_path)
    if blob is not None:
        return blob, {
            "kind": "merge-base",
            "commit": merge_base,
            "path": checkout_path,
            "sha256": hashlib.sha256(blob).hexdigest(),
        }
    from lu_machinery.common.repo_root import machinery_path

    try:
        package_file = machinery_path(relative)
        resolved = package_file.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:  # RuntimeError: a symlink loop before 3.13
        raise CloseoutStateError(f"{checkout_path} unavailable in the installed package") from exc
    if _checkout_source(resolved, top, head):
        raise CloseoutStateError(
            f"{checkout_path} is missing at the merge-base and the only other copy is in the checkout "
            "under review; run this command from the installed release"
        )
    try:
        blob = package_file.read_bytes()
    except OSError as exc:
        raise CloseoutStateError(f"{checkout_path} unavailable in the installed package") from exc
    return blob, {"kind": "installed-package", "path": checkout_path, "sha256": hashlib.sha256(blob).hexdigest()}


def _load_yaml(raw: bytes, what: str) -> Any:
    """``raw`` as YAML, refusing a repeated mapping key (PyYAML keeps the last one silently)."""
    import yaml

    class _UniqueKeyLoader(yaml.SafeLoader):
        def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
            keys = [self.construct_object(key, deep=True) for key, _ in node.value]
            if any(not isinstance(key, str) for key in keys) or len(set(keys)) != len(keys):
                raise yaml.constructor.ConstructorError(None, None, "repeated or non-string key", node.start_mark)
            mapping: dict[Any, Any] = super().construct_mapping(node, deep=deep)
            return mapping

    try:
        loader = _UniqueKeyLoader(raw.decode("utf-8"))
        try:
            return loader.get_single_data()
        finally:
            loader.dispose()
    except (UnicodeDecodeError, yaml.YAMLError, ValueError, OverflowError, TypeError, RecursionError) as exc:
        # A SafeLoader scalar can still raise ValueError (an impossible date) or OverflowError.
        raise CloseoutStateError(f"{what} is not valid YAML") from exc


def _code_owners(raw: bytes) -> dict[str, Any]:
    """The validated ownership map: its main owner and each area's owner and compiled path globs."""
    data = _load_yaml(raw, "code owners map")
    if not isinstance(data, dict) or set(data) != {"version", "main_owner", "areas"} or type(data["version"]) is not int:
        raise CloseoutStateError("code owners map needs exactly version: 1, main_owner and areas")
    if data["version"] != 1:
        raise CloseoutStateError("code owners map needs exactly version: 1, main_owner and areas")
    if not isinstance(data["main_owner"], str) or not data["main_owner"].strip():
        raise CloseoutStateError("code owners main_owner must be a non-empty string")
    if not isinstance(data["areas"], list) or not data["areas"]:
        raise CloseoutStateError("code owners areas must be a non-empty list")
    areas: dict[str, dict[str, Any]] = {}
    for entry in data["areas"]:
        if not isinstance(entry, dict) or not {"area", "owner", "paths"} <= set(entry) or set(entry) - _CODE_OWNER_KEYS:
            raise CloseoutStateError(f"code owners area keys: area, owner, paths; optional {sorted(_CODE_OWNER_KEYS)}")
        area = entry["area"]
        if not isinstance(area, str) or not _CHECKLIST_ID.fullmatch(area) or area in areas:
            raise CloseoutStateError(f"code owners area invalid or repeated: {area!r}")
        for key in ("owner", "ui_qa", "note"):
            if key in entry and (not isinstance(entry[key], str) or not entry[key].strip()):
                raise CloseoutStateError(f"code owners area {area} {key} must be a non-empty string")
        paths = entry["paths"]
        if not isinstance(paths, list) or not paths or not all(isinstance(path, str) and path for path in paths):
            raise CloseoutStateError(f"code owners area {area} paths must list strings")
        areas[area] = {
            **{key: entry[key].strip() for key in ("owner", "ui_qa", "note") if key in entry},
            "globs": [_glob_regex(path) for path in paths],
        }
    return {"main_owner": data["main_owner"].strip(), "areas": areas}


def _checklist_items(raw: bytes, areas: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The validated checklist entries, each trigger compiled; anything unexpected fails closed."""
    data = _load_yaml(raw, "reliability checklist")
    if not isinstance(data, dict) or set(data) != {"version", "items"} or type(data["version"]) is not int:
        raise CloseoutStateError("reliability checklist needs exactly version: 1 and items")
    if data["version"] != 1:
        raise CloseoutStateError("reliability checklist needs exactly version: 1 and items")
    if not isinstance(data["items"], list) or not data["items"]:
        raise CloseoutStateError("reliability checklist items must be a non-empty list")
    items: list[dict[str, Any]] = []
    seen: set[str] = {_JUDGE_CHANGE_ID}
    for entry in data["items"]:
        if not isinstance(entry, dict) or set(entry) != _CHECKLIST_ITEM_KEYS:
            raise CloseoutStateError(f"checklist item needs exactly {sorted(_CHECKLIST_ITEM_KEYS)}")
        item_id = entry["id"]
        if not isinstance(item_id, str) or not _CHECKLIST_ID.fullmatch(item_id) or item_id in seen:
            raise CloseoutStateError(f"checklist item id invalid or repeated: {item_id!r}")
        seen.add(item_id)
        for key in ("check", "incident"):
            if not isinstance(entry[key], str) or not entry[key].strip():
                raise CloseoutStateError(f"checklist item {item_id} needs a non-empty {key}")
        if not isinstance(entry["area"], str) or entry["area"] not in areas:
            raise CloseoutStateError(f"checklist item {item_id} names an area the code owners map lacks")
        if not isinstance(entry["triggers"], list) or not entry["triggers"]:
            raise CloseoutStateError(f"checklist item {item_id} needs a non-empty triggers list")
        triggers = []
        for trigger in entry["triggers"]:
            if not isinstance(trigger, dict) or not trigger or set(trigger) - _CHECKLIST_TRIGGER_KEYS:
                raise CloseoutStateError(f"checklist item {item_id} trigger keys: {sorted(_CHECKLIST_TRIGGER_KEYS)}")
            if not {"paths", "added", "removed"} & set(trigger):
                raise CloseoutStateError(f"checklist item {item_id} trigger needs paths, added or removed")
            compiled: dict[str, Any] = {}
            for key, values in trigger.items():
                if not isinstance(values, list) or not values or not all(isinstance(v, str) and v for v in values):
                    raise CloseoutStateError(f"checklist item {item_id} trigger {key} must list strings")
                if key == "paths":
                    compiled[key] = [_glob_regex(value) for value in values]
                elif key == "change":
                    if set(values) - set(_CHECKLIST_CHANGES.values()):
                        raise CloseoutStateError(f"checklist item {item_id} change values invalid")
                    compiled[key] = frozenset(values)
                else:
                    try:
                        compiled[key] = [re.compile(value) for value in values]
                    except (re.error, OverflowError, RecursionError) as exc:
                        raise CloseoutStateError(f"checklist item {item_id} {key} regex invalid") from exc
            triggers.append(compiled)
        items.append(
            {
                "id": item_id,
                "area": entry["area"],
                "check": entry["check"].strip(),
                "incident": entry["incident"].strip(),
                "triggers": triggers,
            }
        )
    return items


def _git_path(raw: str) -> str:
    """A path from a patch header, C-unquoted when Git quoted it."""
    if not (raw.startswith('"') and raw.endswith('"') and len(raw) >= 2):
        return raw
    out = bytearray()
    body = raw[1:-1]
    index = 0
    escapes = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}
    while index < len(body):
        char = body[index]
        if char != "\\":
            out += char.encode("utf-8")
            index += 1
            continue
        nxt = body[index + 1 : index + 2]
        if nxt in escapes:
            out.append(escapes[nxt])
            index += 2
        elif re.fullmatch(r"[0-7]{3}", body[index + 1 : index + 4]):
            out.append(int(body[index + 1 : index + 4], 8))
            index += 4
        else:
            raise CloseoutStateError("unparseable quoted path in diff")
    return out.decode("utf-8", "surrogateescape")


def _checklist_diff(repo_root: Path, merge_base: str, head: str) -> list[dict[str, Any]]:
    """Every changed file of ``merge_base..head``: its paths, change kind, and added and removed lines."""
    # A gitlink is a changed path whatever `.gitmodules` (from the change under review) or
    # configuration says: `ignore = all` would drop it from both passes.
    status_flags = (
        "--no-ext-diff",
        "--no-relative",
        "--ignore-submodules=none",
        "--name-status",
        "-z",
        *_CHECKLIST_DETECTION,
    )
    status = _checklist_git(repo_root, "diff", *status_flags, merge_base, head, "--")
    fields = status.decode("utf-8", "surrogateescape").split("\x00")
    files: dict[str, dict[str, Any]] = {}
    index = 0
    while index < len(fields) and fields[index]:
        letter = fields[index][0]
        if letter in {"R", "C"}:
            old, new = fields[index + 1], fields[index + 2]
            index += 3
        else:
            old = new = fields[index + 1]
            index += 2
        if letter not in _CHECKLIST_CHANGES:
            raise CloseoutStateError(f"unknown diff status {fields[index - 1]!r}")
        files[new] = {
            "path": new,
            "paths": sorted({old, new}),
            "change": _CHECKLIST_CHANGES[letter],
            "added": [],
            "removed": [],
        }
    # Content is matched as text whatever the checkout's attributes say: `-diff`, `binary` and
    # textconv drivers come from the change under review and could hide its lines. Prefixes,
    # relativity, hunk merging and the submodule format are fixed so local diff configuration cannot
    # reshape the patch (`diff.submodule=diff` would list files inside the submodule).
    patch_flags = (
        "--no-ext-diff",
        "--no-textconv",
        "--text",
        "--no-color",
        "--no-relative",
        "--ignore-submodules=none",
        "--submodule=short",
        "--src-prefix=a/",
        "--dst-prefix=b/",
        "--inter-hunk-context=0",
        "-U0",
        *_CHECKLIST_DETECTION,
    )
    patch = _checklist_git(repo_root, "-c", "core.quotePath=true", "diff", *patch_flags, merge_base, head, "--")
    patch_text = patch.decode("utf-8", "surrogateescape")
    current: dict[str, Any] | None = None
    old_path = ""
    old_line = new_line = old_left = new_left = 0
    for line in patch_text.split("\n"):
        if old_left or new_left:
            if line.startswith("-") and old_left:
                if current is not None:
                    current["removed"].append((old_line, line[1:]))
                old_line += 1
                old_left -= 1
            elif line.startswith("+") and new_left:
                if current is not None:
                    current["added"].append((new_line, line[1:]))
                new_line += 1
                new_left -= 1
            elif line.startswith(" ") and old_left and new_left:
                old_line, new_line, old_left, new_left = old_line + 1, new_line + 1, old_left - 1, new_left - 1
            elif not line.startswith("\\"):
                raise CloseoutStateError("diff hunk ended early")
            continue
        if line.startswith("--- "):
            old_path = line[4:]
        elif line.startswith("+++ "):
            new_raw = line[4:]
            name = old_path if new_raw == "/dev/null" else new_raw
            # Git ends an unquoted header name that holds a space with a tab.
            name = _git_path(name[:-1] if name.endswith("\t") else name)
            if name.startswith(("a/", "b/")):
                name = name[2:]
            current = files.get(name)
            if current is None:
                current = next((entry for entry in files.values() if name in entry["paths"]), None)
            if current is None:
                raise CloseoutStateError(f"diff names a file the status list lacks: {name!r}")
        elif line.startswith("@@ "):
            match = re.match(r"@@ -([0-9]{1,10})(?:,([0-9]{1,10}))? \+([0-9]{1,10})(?:,([0-9]{1,10}))? @@", line)
            if match is None:
                raise CloseoutStateError("unparseable diff hunk header")
            old_line, new_line = int(match.group(1)), int(match.group(3))
            old_left = 1 if match.group(2) is None else int(match.group(2))
            new_left = 1 if match.group(4) is None else int(match.group(4))
    return list(files.values())


_PLAIN_PATH = re.compile(r"[A-Za-z0-9._/@+=,~-]+")


def _path_label(path: str) -> str:
    """``path`` as one line of inert brief text: itself when plain, else a JSON string literal.

    A path comes from the change under review, so it may hold backticks, newlines, Markdown or
    bidi controls. The literal escapes every control and non-ASCII character and the backtick,
    so the label cannot leave its code span or add a line to the brief; it decodes back exactly.
    """
    if _PLAIN_PATH.fullmatch(path):
        return path
    return json.dumps(path, ensure_ascii=True).replace("`", "\\u0060")


def _checklist_match(trigger: dict[str, Any], changed: dict[str, Any]) -> list[str]:
    """Evidence (a path label, with ``:line`` for a line) that ``trigger`` fires on one file; empty when it does not."""
    paths = trigger.get("paths")
    if paths is not None and not any(glob.fullmatch(path) for glob in paths for path in changed["paths"]):
        return []
    if "change" in trigger and changed["change"] not in trigger["change"]:
        return []
    name = _path_label(changed["path"])
    if "added" not in trigger and "removed" not in trigger:
        return [f"{name} ({changed['change']})"]
    evidence = [
        f"{name}:{number}"
        for number, text in changed["added"]
        if any(pattern.search(text) for pattern in trigger.get("added", ()))
    ]
    evidence += [
        f"{name}:{number} (removed)"
        for number, text in changed["removed"]
        if any(pattern.search(text) for pattern in trigger.get("removed", ()))
    ]
    return evidence


def reliability_checklist(repo_root: Path, base: str, head: str) -> dict[str, Any]:
    """The checklist items and code owners ``base..head`` touches, read from the merge-base, with the brief section."""
    top = _checkout_top(repo_root)
    head_sha = _checklist_commit(repo_root, head)
    # This code matches the change and reads the judge inputs, so a copy from the checkout under
    # review could be the change itself, whatever data it reads.
    try:
        running = Path(__file__).resolve(strict=True)
    except (OSError, RuntimeError) as exc:  # RuntimeError: a symlink loop before 3.13
        raise CloseoutStateError("the running checklist file is unavailable") from exc
    if _checkout_source(running, top, head_sha):
        raise CloseoutStateError(
            "checklist is running from the checkout under review; run the installed release with "
            "python -P -m lu_machinery.review.closeout_cli"
        )
    base_sha = _checklist_commit(repo_root, base)
    merge_base = _checklist_git(repo_root, "merge-base", base_sha, head_sha).decode().strip()
    owners_raw, owners_source = _judge_input(repo_root, top, head_sha, merge_base, _CODE_OWNERS_RELATIVE)
    owners = _code_owners(owners_raw)
    if _JUDGE_CHANGE_AREA not in owners["areas"]:
        raise CloseoutStateError(f"code owners map lacks the {_JUDGE_CHANGE_AREA} area")
    raw, source = _judge_input(repo_root, top, head_sha, merge_base, _CHECKLIST_RELATIVE)
    items = _checklist_items(raw, owners["areas"])
    schema, schema_source = _judge_input(repo_root, top, head_sha, merge_base, _SCHEMA_RELATIVE)
    diff = _checklist_diff(repo_root, merge_base, head_sha)
    changed_paths = sorted({path for changed in diff for path in changed["paths"]})
    judge_globs = [_glob_regex(pattern) for pattern in _JUDGE_PATHS]
    judge_changed = [path for path in changed_paths if any(glob.fullmatch(path) for glob in judge_globs)]
    matched: list[dict[str, Any]] = []
    if judge_changed:
        matched.append(
            {
                "id": _JUDGE_CHANGE_ID,
                "area": _JUDGE_CHANGE_AREA,
                "check": _JUDGE_CHANGE_CHECK,
                "incident": _JUDGE_CHANGE_INCIDENT,
                "evidence": [_path_label(path) for path in judge_changed],
            }
        )
    for item in items:
        evidence: list[str] = []
        for trigger in item["triggers"]:
            for changed in diff:
                evidence += [entry for entry in _checklist_match(trigger, changed) if entry not in evidence]
        if evidence:
            matched.append({key: item[key] for key in ("id", "area", "check", "incident")} | {"evidence": evidence})
    for item in matched:
        item["owner"] = owners["areas"][item["area"]]["owner"]
    touched: list[dict[str, Any]] = []
    for area, spec in owners["areas"].items():
        paths = [path for path in changed_paths if any(glob.fullmatch(path) for glob in spec["globs"])]
        if paths:
            details = {key: value for key, value in spec.items() if key != "globs"}
            touched.append({"area": area} | details | {"paths": paths})
    mapped = {path for area in touched for path in area["paths"]}
    owner_report = {
        "source": owners_source,
        "main_owner": owners["main_owner"],
        "areas": touched,
        "unmapped": [path for path in changed_paths if path not in mapped],
    }
    schema_text = None
    if schema_source["path"] in judge_changed:
        try:
            schema_text = schema.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CloseoutStateError(f"{schema_source['path']} at the merge-base is not UTF-8") from exc
    return {
        "base": base_sha,
        "head": head_sha,
        "merge_base": merge_base,
        "changed_files": len(diff),
        "checklist_source": source,
        "checklist_items": len(items),
        "schema_source": schema_source,
        "judge_files_changed": judge_changed,
        "matched": matched,
        "code_owners": owner_report,
        "brief_section": _checklist_brief(
            merge_base, head_sha, source, matched, owner_report, schema_text
        ),
    }


def _shown(entries: list[str]) -> str:
    """The first few ``entries`` as code spans, with a count of the rest."""
    shown = entries[:_CHECKLIST_EVIDENCE_LIMIT]
    more = len(entries) - len(shown)
    return ", ".join(f"`{entry}`" for entry in shown) + (f" and {more} more" if more > 0 else "")


def _checklist_brief(
    merge_base: str,
    head: str,
    source: dict[str, str],
    matched: list[dict[str, Any]],
    owners: dict[str, Any],
    changed_schema: str | None,
) -> str:
    def origin(read: dict[str, str]) -> str:
        where = f"merge-base `{merge_base}`" if read["kind"] == "merge-base" else "the installed release"
        return f"`{read['path']}` read from {where} (sha256 `{read['sha256']}`)"

    judge_rule = (
        "Every judge file this repository holds (the reply schema, the review policy, the rules, this "
        f"checklist) is read as the merge-base holds it: `git show {merge_base}:<path>`. A head copy this "
        "diff changes is the change under review, never the standard."
    )
    lines = [
        "## Reliability checklist",
        "",
        f"Matched against `{merge_base}..{head}`; checklist {origin(source)}.",
        "",
        judge_rule,
        "",
    ]
    if not matched:
        lines.append("No checklist item matched this diff.")
    else:
        lines.append("Each item below needs an answer with file:line or test evidence in the reply.")
        lines.append("")
        for item in matched:
            lines.append(
                f"- **{item['id']}** ({item['area']}, owner {item['owner']}): {item['check']} "
                f"(incident: {item['incident']}; matched: {_shown(item['evidence'])})"
            )
    lines += [
        "",
        "### Code owners",
        "",
        f"Main owner: {owners['main_owner']}. Map {origin(owners['source'])}. Areas this diff touches:",
        "",
    ]
    for area in owners["areas"]:
        extra = "".join(f"; {key.replace('_', ' ')} {area[key]}" for key in ("ui_qa", "note") if key in area)
        labels = [_path_label(path) for path in area["paths"]]
        lines.append(f"- **{area['area']}**: owner {area['owner']}{extra}; {_shown(labels)}")
    if owners["unmapped"]:
        labels = [_path_label(path) for path in owners["unmapped"]]
        lines.append(f"- no area (owner {owners['main_owner']}): {_shown(labels)}")
    if changed_schema is not None:
        lines += [
            "",
            f"The reply schema as the merge-base holds it (this diff changes `{_checkout_relative(_SCHEMA_RELATIVE)}`):",
            "",
            "```json",
            changed_schema.rstrip("\n"),
            "```",
        ]
    return "\n".join(lines) + "\n"


def _cmd_checklist(args: argparse.Namespace) -> int:
    target_resolution_error = _lazy("TargetResolutionError")
    try:
        # Like a local target, the checklist is bound to the named checkout.
        repo_root = _lazy("resolve_review_repository")(args.repo_root, args.repo, mode="local")
        report = reliability_checklist(repo_root, args.base, args.head)
    except CloseoutStateError:
        raise
    except target_resolution_error as exc:
        raise CloseoutStateError(str(exc)) from exc
    except Exception as exc:
        # Every input this command reads (Git objects, both YAML files, the diff) is parsed here;
        # whatever escapes a specific check still fails closed as a typed refusal, never a traceback.
        raise CloseoutStateError(f"checklist failed closed: {type(exc).__name__}: {exc}") from exc
    print(json.dumps(report, indent=2))
    return 0


def _cmd_approval_audit(args: argparse.Namespace) -> int:
    from lu_machinery.review.reviewer_resolver import approval_audit_sample

    try:
        report = approval_audit_sample(args.endpoint)
    except ValueError as exc:
        raise CloseoutStateError(str(exc)) from exc
    print(json.dumps(report, indent=2))
    return 0


def _read_pr_prev_reply(repo_root: Path, repository: str | None, pr_number: int, prev_head: str) -> list[str] | None:
    """All trusted verdict comments for *prev_head* on *pr_number*, or None when unavailable."""
    from lu_machinery.orchestration.integration_sweep import SweepError
    from lu_machinery.review import record_cf_verdict as recorder

    slug = repository or _lazy("_origin_github_repo")(repo_root)
    if not slug:
        return None
    adapter = recorder.GitHubAdapter(repo_root)
    try:
        login = adapter.identity()
        comments = adapter.comments(slug, pr_number)
        trusted = recorder._trusted_markers(comments, login, reject_malformed=True)
    except (SweepError, OSError, RuntimeError, recorder.RecordError):
        return None
    matches: list[str] = []
    for idx, marker in trusted:
        if marker.get("sha") != prev_head:
            continue
        body = comments[idx].get("body")
        if not isinstance(body, str):
            return None
        matches.append(body)
    return matches or None


def _cmd_repeat_packet(args: argparse.Namespace) -> int:
    from lu_machinery.review.repair_round import RepairRefused, build_repeat_review_packet

    target_resolution_error = _lazy("TargetResolutionError")
    try:
        repo_root = _lazy("resolve_review_repository")(args.repo_root, args.repo, mode="local")
        prev_reply: str | list[str] | None = None
        if args.prev_reply_file is not None:
            try:
                prev_reply = Path(args.prev_reply_file).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise CloseoutStateError(f"prev-reply-file unreadable: {exc}") from exc
        elif args.pr is not None:
            resolved_prev = _lazy("rev_parse")(repo_root, args.prev_head)
            prev_reply = _read_pr_prev_reply(repo_root, args.repository, args.pr, resolved_prev)

        dispositions: dict[str, dict[str, Any]] | None = None
        if args.dispositions_file is not None:
            try:
                raw_disp = _lazy("json_depth").loads(
                    Path(args.dispositions_file).read_text(encoding="utf-8"),
                    max_depth=128,  # not-a-parameter: JSON nesting safety bound
                )
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                raise CloseoutStateError(f"dispositions-file unreadable: {exc}") from exc
            if not isinstance(raw_disp, dict) or not all(
                isinstance(k, str) and isinstance(v, dict) for k, v in raw_disp.items()
            ):
                raise CloseoutStateError("dispositions-file must be a JSON object mapping finding IDs to objects")
            dispositions = raw_disp

        packet = build_repeat_review_packet(
            repo_root, base=args.base, prev_head=args.prev_head, head=args.head, prev_base=args.prev_base,
            prev_reply=prev_reply, dispositions=dispositions,
            protection_boundary_changed=bool(args.protection_boundary_changed),
        )
    except CloseoutStateError:
        raise
    except (RepairRefused, target_resolution_error) as exc:
        raise CloseoutStateError(str(exc)) from exc
    print(packet["brief_section"], end="") if args.brief_only else print(json.dumps(packet, indent=2))
    return 0


# The machinery package's directory name, which its files' checkout paths start with, from this module's
# unresolved location: a symlinked package keeps its checkout name, and a short import spelling
# (the package directory on ``sys.path``) cannot shorten it.
_MACHINERY = Path(os.path.abspath(__file__)).parents[1].name


def _checkout_relative(relative: str) -> str:
    """The checkout-relative name of machinery file ``relative``, as help text shows it."""
    return f"{_MACHINERY}/{relative}"


# Help-text names: this CLI as it was started (its import name under ``-m``, else its file),
# and machinery files by their checkout-relative paths.
_ENTRY = f"-m {__spec__.name}" if __spec__ is not None else os.fspath(__file__)
_EXAMPLE_OWNED_PATH = _checkout_relative("agent_runtime/adapters/grok_build.py")
_RESOLVER_FILE = _checkout_relative("review/reviewer_resolver.py")
_SUBJECT_SEAT_FILE = _checkout_relative("review/subject_seat.py")
_CATALOG_FILE = _checkout_relative("config/model_catalog.yaml")

_CLOSEOUT_EPILOG = f"""\
Examples:
  .venv/bin/python {_ENTRY} --state-file .agent/review.json \\
    target --mode pr --pr 8946 --repo-root .
  .venv/bin/python {_ENTRY} --state-file .agent/review.json \\
    resolve-reviewer --author-model codex:gpt-6.2-sol --risk high --domain infra \\
    --owned-path {_EXAMPLE_OWNED_PATH}
  .venv/bin/python {_ENTRY} --state-file .agent/review.json \\
    resolve-reviewer --author-model claude --subject-seat grok
  .venv/bin/python -P {_ENTRY} --state-file .agent/review.json \\
    checklist --base origin/main --head "$HEAD_SHA" --repo-root .
  .venv/bin/python -P {_ENTRY} --state-file .agent/review.json \\
    repeat-packet --base origin/main --prev-head "$PREV_SHA" --head "$HEAD_SHA" --repo-root .
  .venv/bin/python {_ENTRY} --state-file .agent/review.json approval-audit --endpoint grok

NOTE: --state-file is a global argument and must precede the subcommand.

Outputs:
  stdout JSON for the subcommand, and the same closeout state JSON file
  (--state-file). resolve-reviewer merges a resolved_reviewer receipt into
  that file; checklist, repeat-packet and approval-audit leave it untouched. Nothing here mutates the git tree.

Exit codes:
  0  the subcommand completed (resolve-reviewer: a reviewer was selected, or
     a dual-family quorum was planned)
  1  the subcommand failed closed (bad target, unsupported profile, no
     eligible reviewer, ambiguous subject-seat path, ledger error)

Related:
  agents_extensions/shared/skills/local-code-review/local-code-review-checklist.md
  {_RESOLVER_FILE}
  {_CATALOG_FILE}
  issue #8946 (subject-seat exclusion) under epic #8875
"""


class _AuthorModel(argparse.Action):
    """Keep a repeated flag from silently replacing the first author's family."""

    def __call__(self, parser, namespace, values, option_string=None):
        if namespace.author_model is not None:
            parser.error("pass --author-model only once. Use a verified commit range for multiple authors.")
        namespace.author_model = values


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f".venv/bin/python {_ENTRY}",
        description=(
            "Drive one local code-review closeout from a single state file.\n"
            "Use it for target, scope freeze, findings, and cross-family reviewer "
            "resolution. Do not use it for learner-content semantic review "
            "(track-completion / post-build-review) or to apply fixes."
        ),
        epilog=_CLOSEOUT_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--state-file",
        required=True,
        type=_write_path_arg,
        help=(
            "Path to the closeout state JSON file (global argument — must precede the "
            "subcommand). Created on first write; subcommands merge into any existing state. "
            "Example: .agent/review-closeout/impl-8946.json"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_target = sub.add_parser("target", help="Resolve the review target (local/commit/branch/pr)")
    p_target.add_argument(
        "--mode",
        required=True,
        choices=["local", "commit", "branch", "pr"],
        help=(
            "How to resolve the diff. local = staged+unstaged+untracked vs HEAD; "
            "commit = one SHA vs its parent; branch = --branch vs --base; "
            "pr = the PR's merge-base. Example: pr"
        ),
    )
    p_target.add_argument(
        "--repo-root",
        default=".",
        help="Checkout to review. With --repo, a matching origin is kept. Default: . Example: .",
    )
    p_target.add_argument(
        "--repo",
        help=(
            "Fleet repository key. A --repo-root whose origin matches that catalog "
            "repository is kept, including a linked worktree. Example: public"
        ),
    )
    p_target.add_argument("--commit", help="Commit SHA for --mode commit. Example: HEAD")
    p_target.add_argument("--branch", help="Branch name for --mode branch. Example: grok/impl-8946")
    p_target.add_argument("--base", help="Base ref for --mode branch. Example: origin/main")
    p_target.add_argument("--pr", type=_parse_positive_pr_arg, help="Pull request number for --mode pr. Example: 8946")
    p_target.set_defaults(func=_cmd_target)

    p_freeze = sub.add_parser("freeze", help="Freeze the scope baseline from the resolved target")
    p_freeze.add_argument(
        "--issue", required=True, help="Issue or request reference stored on the baseline. Example: #8946"
    )
    p_freeze.add_argument(
        "--intended-behavior",
        required=True,
        help="What the change is supposed to do. Example: exclude the seat the change governs",
    )
    p_freeze.add_argument(
        "--non-goals",
        required=True,
        help="What the change explicitly does not do. Example: no quality-ladder changes",
    )
    p_freeze.add_argument(
        "--owner-boundary",
        required=True,
        help=f"Paths or surfaces this change owns. Example: {_checkout_relative('review')}",
    )
    p_freeze.add_argument(
        "--review-profile",
        default="code",
        help=(
            "Closeout profile. Default: code. code and infra are review profiles. "
            "ukrainian freezes a behavior-proof carrier and does not select a reviewer."
        ),
    )
    p_freeze.add_argument(
        "--risk",
        default="medium",
        help="Review risk recorded on the baseline. Default: medium. Example: high",
    )
    p_freeze.set_defaults(func=_cmd_freeze)

    p_expansion = sub.add_parser("check-expansion", help="Check the 2x files/LOC scope-expansion breaker")
    p_expansion.add_argument(
        "--repo-root",
        default=".",
        help=(
            "Fallback repository root when the frozen target stored none. "
            "The stored target repository wins. Default: . Example: ."
        ),
    )
    p_expansion.add_argument(
        "--current-head",
        default=None,
        help=(
            "Required for commit/branch/pr-mode targets: the explicit reviewed head "
            "(e.g. HEAD, or a specific SHA) after committed fixes. Branch/pr measure "
            "from the merge base with the stored base branch; commit uses the frozen "
            "parent. Ignored for mode=local, which re-resolves from "
            "the working tree instead. Default: unset."
        ),
    )
    p_expansion.set_defaults(func=_cmd_check_expansion)

    p_cycle = sub.add_parser("record-cycle", help="Record one review/fix cycle's outstanding-finding count")
    p_cycle.add_argument(
        "--outstanding-count",
        required=True,
        type=int,
        help="Outstanding finding count after this cycle. Example: 0",
    )
    p_cycle.set_defaults(func=_cmd_record_cycle)

    p_reviewer = sub.add_parser(
        "resolve-reviewer",
        help="Resolve a cross-family reviewer or a scoped Anthropic/OpenAI pair",
        description=(
            "Resolve the formal reviewer or the two-seat mixed-family review plan.\n"
            "Resolve the target first in the same state file, or supply --owned-path. "
            "For a committed target (commit, branch, pr), independence checks use authors "
            "from X-Agent trailers, task records, and verified app-bot commits. "
            "--author-model adds a model to those checks. With a verified app-bot commit, "
            "use --author-family automation and omit --author-model. The bot excludes no "
            "reviewer family. Unresolved authorship returns AUTHOR_UNRESOLVED. "
            "Anthropic/OpenAI branches return two quorum seats, "
            "each scoped to the other family's commits with the whole diff as context. "
            "Both must approve the same exact head. Single-family routing is unchanged. "
            "Pass --subject-seat, "
            "--subject-family, or --owned-path when the change governs a seat's "
            "adapter or reviewer hooks. For a sampled Ukrainian second review, pass --first-seat-model."
        ),
        epilog=(
            "Examples:\n"
            f"  .venv/bin/python {_ENTRY} --state-file .agent/review.json \\\n"
            "    resolve-reviewer --author-model claude --risk high\n"
            f"  .venv/bin/python {_ENTRY} --state-file .agent/review.json \\\n"
            "    resolve-reviewer --author-model codex:gpt-6.2-sol --domain infra --risk high \\\n"
            f"    --owned-path {_EXAMPLE_OWNED_PATH} --claude-account b\n"
            f"  .venv/bin/python {_ENTRY} --state-file .agent/review.json \\\n"
            "    resolve-reviewer --author-family automation --risk high\n"
            "\n"
            "Outputs:\n"
            "  stdout JSON (selected, quorum, advisory, trace, fail_closed_reason) and the\n"
            "  same object stored at resolved_reviewer in --state-file. Code\n"
            "  and infra resolution require a target or owned path; security paths raise risk to critical.\n"
            "  A governed seat is excluded and the trace records why. Claude seats are judged\n"
            "  on --claude-account when it is set, otherwise on the account a claude dispatch\n"
            "  without that flag would run as (the default-account file, else a). Another\n"
            "  account than a is named in claude_account, including its source.\n"
            "\n"
            "Exit codes:\n"
            "  0  a reviewer was selected, or a dual-family quorum was planned\n"
            "  1  fail-closed (unknown author, ambiguous owned path, unknown subject\n"
            "     seat/family, an unreadable default-account file, or no eligible reviewer)\n"
            "     or local selection timed out after 30 seconds. Check stderr.\n"
            "\n"
            "Related:\n"
            f"  {_RESOLVER_FILE}\n"
            f"  {_SUBJECT_SEAT_FILE}\n"
            f"  {_CATALOG_FILE}\n"
            "  agents_extensions/shared/skills/local-code-review/local-code-review-checklist.md\n"
            "  issue #8946\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_reviewer.add_argument(
        "--author-model",
        action=_AuthorModel,
        help=(
            "Supply once. Concrete seat/model id, or '<ambiguous-harness>:<concrete-model>' "
            "(e.g. 'cursor:claude-opus-5-6') to disambiguate a multi-model harness session. "
            "Required unless --author-family automation is supplied."
        ),
    )
    p_reviewer.add_argument(
        "--author-family",
        default=None,
        help=(
            "Explicit author model family (e.g. from session logs). Use automation without "
            "--author-model for a committed target with a GitHub-verified app-bot commit. "
            "Default: unset. Required to disambiguate a bare ambiguous-harness "
            "--author-model; optional corroboration otherwise — a mismatch is a "
            "fail-closed conflict. Example: anthropic"
        ),
    )
    p_reviewer.add_argument(
        "--first-seat-model",
        help="Concrete first reviewer model for a sampled Ukrainian second seat. Excludes its family.",
    )
    p_reviewer.add_argument(
        "--review-profile",
        default="code",
        help="Review profile. Default: code. Supported: code, infra, ukrainian.",
    )
    p_reviewer.add_argument(
        "--risk",
        default="medium",
        choices=_CLI_RISKS,
        help="Risk ladder to walk. Default: medium. Example: high. One of low, medium, high, critical.",
    )
    p_reviewer.add_argument(
        "--domain",
        default="code",
        help="Domain carve-out checked against candidate exclusions. Default: code. Example: infra",
    )
    p_reviewer.add_argument(
        "--required-capability",
        action="append",
        help=(
            "Capability the reviewer must advertise (repeatable). Default: none. "
            "Example: --required-capability browser"
        ),
    )
    p_reviewer.add_argument(
        "--data-egress-policy",
        help=(
            "Egress policy for fail-closed candidate gates. Default: unset, which excludes "
            "any candidate that requires a specific policy. Example: local_interactive"
        ),
    )
    p_reviewer.add_argument(
        "--isolation-required",
        action="store_true",
        help="Require a candidate that supports process isolation. Default: false.",
    )
    p_reviewer.add_argument(
        "--routing-snapshot-file",
        help=(
            "JSON file of route health (flat map or /api/state/routing-budget). "
            "Default: one bounded live snapshot; a file overrides it. Example: routing-snapshot.json"
        ),
    )
    p_reviewer.add_argument(
        "--claude-account",
        default=None,
        help=(
            "Claude account for Claude review seats: metered subscription a or b, "
            "or spend-capped API key kk or szb. Default: the dispatch default account (the default-account "
            "file, else a), which is the account a claude dispatch without this flag runs as. "
            "Example: --claude-account b. An unknown or unbound label excludes Claude seats "
            "and is named on the receipt; it does not fall back to another account. Another "
            "account than a is recorded as claude_account."
        ),
    )
    p_reviewer.add_argument(
        "--subject-seat",
        action="append",
        default=None,
        help=(
            "Seat whose boundary this change governs (repeatable). Default: none. "
            "Matching reviewer candidates are excluded and the trace records why. "
            "Example: --subject-seat grok. Aliases such as grok-build and grok-4.7 "
            "normalize to the seat. Does not change the quality ladder."
        ),
    )
    p_reviewer.add_argument(
        "--subject-family",
        action="append",
        default=None,
        help=(
            "Model family whose seats this change governs (repeatable). Default: none. "
            "Every candidate of that family is excluded. Example: --subject-family xai. "
            "Unknown families fail closed."
        ),
    )
    p_reviewer.add_argument(
        "--owned-path",
        action="append",
        default=None,
        help=(
            "Repo path owned by the change (repeatable). Default: none, so nothing "
            "is inferred and selection is unchanged. Example: "
            f"--owned-path {_EXAMPLE_OWNED_PATH}. "
            "An unambiguous per-seat adapter or reviewer hook infers that seat. "
            "An ambiguous path (shared acpx.py, base.py, guard-reviewer-publish.py) "
            "fails closed unless --subject-seat or --subject-family is also set."
        ),
    )
    p_reviewer.add_argument(
        "--repository",
        default=None,
        help=(
            "GitHub owner/name of the reviewed repository: author task records must name it for a "
            "committed target's complete authorship, and it decides whether scripts/ paths are the "
            "machinery package's pre-extraction layout. Default: the target checkout's origin; "
            "without either, scripts/ paths keep that layout. Example: owner/repo"
        ),
    )
    p_reviewer.add_argument(
        "--task-root",
        default=None,
        help=(
            "Dispatch task-record directory (hot and archive/) that X-Agent task trailers resolve "
            "against. Default: the dispatcher's configured task store (LU_TASKS_DIR, otherwise "
            "batch_state/tasks under the configured primary state root). Example: batch_state/tasks"
        ),
    )
    p_reviewer.add_argument(
        "--language-lane",
        action="store_true",
        help=(
            "Mark Ukrainian language, culture, or heritage work outside known paths. "
            "Default: false. Example: use for an off-tree Ukrainian culture change."
        ),
    )
    p_reviewer.set_defaults(func=_cmd_resolve_reviewer)
    p_reviewer.add_argument(
        "--review-mode",
        choices=("cross_family", "red_team"),
        default="cross_family",
        help="Review mode (default: cross_family); red_team prefers outside-family reviewers and labels its limitation.",
    )

    p_finding = sub.add_parser("finding", help="Record/adjudicate/apply/skip/report findings")
    finding_sub = p_finding.add_subparsers(dest="finding_action", required=True)
    fr = finding_sub.add_parser("raise")
    fr.add_argument("--id", required=True, help="Finding id. Example: F1")
    fr.add_argument("--summary", required=True, help="One-line finding summary. Example: governed seat can self-review")
    fr.add_argument("--source", required=True, help="Who raised it. Example: reviewer:gpt-6.2-sol")
    fa = finding_sub.add_parser("adjudicate")
    fa.add_argument("--id", required=True, help="Finding id to adjudicate. Example: F1")
    fa.add_argument(
        "--disposition",
        required=True,
        choices=["in_scope_blocker", "follow_up", "stop_and_escalate"],
        help="Disposition. Example: in_scope_blocker",
    )
    fa.add_argument("--rationale", required=True, help="Why this disposition. Example: real bug inside the frozen diff")
    fap = finding_sub.add_parser("apply")
    fap.add_argument("--id", required=True, help="Finding id already adjudicated in_scope_blocker. Example: F1")
    fs = finding_sub.add_parser("skip")
    fs.add_argument("--id", required=True, help="Finding id to skip. Example: F1")
    fs.add_argument("--rationale", required=True, help="Why it is skipped. Example: out of frozen scope")
    frep = finding_sub.add_parser("report")
    frep.add_argument("--id", required=False, default=None, help="unused, present for CLI symmetry")
    p_finding.set_defaults(func=_cmd_finding)

    p_behavior = sub.add_parser(
        "behavior-proof",
        help="Record or emit behavior proof bound to the frozen target",
    )
    behavior_sub = p_behavior.add_subparsers(dest="behavior_action", required=True)
    behavior_record = behavior_sub.add_parser("record", help="Record one source-aware or source-blind proof surface")
    behavior_record.add_argument(
        "--surface",
        required=True,
        choices=["source_aware", "source_blind"],
        help="Which proof surface to record. Example: source_blind",
    )
    behavior_record.add_argument(
        "--status",
        required=True,
        choices=["pass", "fail", "n/a"],
        help="Proof status. Example: pass. n/a requires --reason.",
    )
    command_or_step = behavior_record.add_mutually_exclusive_group()
    command_or_step.add_argument("--command", help=f"Command that was run. Example: .venv/bin/python {_ENTRY} --help")
    command_or_step.add_argument(
        "--step", help="Non-command step that was exercised. Example: clicked the submit control"
    )
    behavior_record.add_argument("--cwd", help="Working directory for --command. Example: .")
    result = behavior_record.add_mutually_exclusive_group()
    result.add_argument("--exit-code", type=int, help="Exit code of --command. Example: 0")
    result.add_argument("--result", help="Non-exit result when there is no exit code. Example: rendered")
    behavior_record.add_argument("--observation", help="What was observed. Example: help text listed --subject-seat")
    behavior_record.add_argument(
        "--evidence-ref", help="Durable pointer to the evidence. Example: test:closeout-cli-help"
    )
    behavior_record.add_argument("--reason", help="Why status is n/a or fail. Example: no runtime surface")
    behavior_record.add_argument(
        "--blind-enforced",
        action="store_true",
        help="Record that source-blind proof was isolation-enforced. Default: false.",
    )
    behavior_record.set_defaults(func=_cmd_behavior_proof)
    behavior_emit = behavior_sub.add_parser("emit", help="Print recorded proof JSON for verify_review")
    behavior_emit.set_defaults(func=_cmd_behavior_proof)
    behavior_receipt = behavior_sub.add_parser(
        "receipt",
        help=(
            "Write the Ukrainian behavior-proof receipt from the frozen carrier and the live "
            "pull-request comments. Selects no reviewer."
        ),
    )
    behavior_receipt.set_defaults(func=_cmd_behavior_proof_receipt)

    p_checklist = sub.add_parser(
        "checklist",
        help="Print the reliability checklist items a diff triggers, read from its merge-base",
        allow_abbrev=False,
        description=(
            "Match merge-base(--base, --head)..--head against the reliability checklist and print the "
            "matching items plus a brief section to paste into the review brief. The checklist and the "
            "reply schema are read from the merge-base (git objects, not the checkout); a repository "
            "without them there (a consumer repository) uses the installed package's copy. A diff that "
            "touches the checklist, the schema, the review skills or the rules always gets the "
            "judge-change item. Read-only: --state-file is neither read nor written."
        ),
    )
    p_checklist.add_argument("--base", required=True, help="Base ref or merge-base SHA. Example: origin/main")
    p_checklist.add_argument("--head", required=True, help="Exact head SHA under review. Example: 9e86842")
    p_checklist.add_argument(
        "--repo-root", type=Path, default=Path("."), help="Repository holding the change. Default: current directory"
    )
    p_checklist.add_argument(
        "--repo",
        help="Optional fleet repository key whose active origin must match --repo-root. Example: machinery",
    )
    p_checklist.set_defaults(func=_cmd_checklist)

    p_audit = sub.add_parser(
        "approval-audit",
        help="List a review endpoint's approvals sampled for a second-review audit",
        allow_abbrev=False,
        description=(
            "Print the sampled second-review audit of one formal review endpoint (C-10094): its first "
            "approval_audit.sample_size APPROVED reviews of record published at or after approval_audit.since "
            f"(both in {_CATALOG_FILE} review_scheduler.endpoints), one per PR head, in publication order, read "
            "from the model-stats publication ledger. Each listed head needs a second review by another "
            "eligible seat; complete is true once the sample is full. Read-only: --state-file is neither read "
            "nor written. Exit 1 when the endpoint has no approval_audit setting."
        ),
    )
    p_audit.add_argument(
        "--endpoint", default="grok", help="review_scheduler endpoint to audit. Default: grok. Example: grok"
    )
    p_audit.set_defaults(func=_cmd_approval_audit)

    p_repeat = sub.add_parser(
        "repeat-packet",
        help="Build a round 2+ repeat-review packet from git range-diff, open findings, and callers/data sources",
        allow_abbrev=False,
        description=(
            "Build a repeat-review packet (machinery#3908) for round 2+: git range-diff, every open or contested "
            "finding in full with its enclosing function at HEAD, the full PR file manifest, and callers plus "
            "data sources of changed functions. Falls back to mode=full when the earlier round was incomplete, "
            "main touched a PR file or a conflict merge occurred, the repair added files or grew by more than "
            "half, or a protection boundary changed. Read-only: --state-file is neither read nor written."
        ),
    )
    p_repeat.add_argument("--base", required=True, help="Base ref or SHA. Example: origin/main")
    p_repeat.add_argument("--prev-head", required=True, help="Previously reviewed head SHA. Example: 03a9df03")
    p_repeat.add_argument("--head", required=True, help="Current head SHA under review. Example: 021d6432")
    p_repeat.add_argument("--prev-base", default=None, help="Optional previous merge-base SHA.")
    p_repeat.add_argument("--prev-reply-file", default=None, help="Path to prior findings JSON or PR verdict comment.")
    p_repeat.add_argument("--pr", type=_parse_positive_pr_arg, default=None, help="Optional PR number to read prior comment.")
    p_repeat.add_argument("--repository", default=None, help="Optional GitHub owner/name for --pr.")
    p_repeat.add_argument("--dispositions-file", default=None, help="Optional JSON mapping finding IDs to {label, evidence}.")
    p_repeat.add_argument("--protection-boundary-changed", action="store_true", help="Force full-diff fallback for boundary edit.")
    p_repeat.add_argument("--brief-only", action="store_true", help="Print only the rendered Markdown brief section.")
    p_repeat.add_argument("--repo-root", type=Path, default=Path("."), help="Repository holding the change. Default: .")
    p_repeat.add_argument("--repo", help="Optional fleet repository key matching --repo-root. Example: machinery")
    p_repeat.set_defaults(func=_cmd_repeat_packet)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    # Only local CLI selection owns the timer. A placed client has a transport
    # deadline, and the authority calls main(argv) inside an existing service.
    timed = argv is None and args.func is _cmd_resolve_reviewer and not os.environ.get("LU_PLACED_WORKTREE")
    if timed:
        previous = signal.signal(signal.SIGALRM, _reviewer_timeout)
    try:
        if timed:
            signal.alarm(30)  # not-a-parameter: local CLI stall guard, separate from the five-second target
        code: int = args.func(args)
        return code
    except _ReviewerTimeout:
        print(json.dumps({"error": "Reviewer selection timed out. Check routing and the model-stats ledgers, then retry."}),
              file=sys.stderr)
        return 1
    except CloseoutStateError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 1
    finally:
        if timed:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)


if __name__ == "__main__":
    raise SystemExit(main())
