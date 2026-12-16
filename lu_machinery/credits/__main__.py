"""CLI for per-page credits sync and check (``python -m lu_machinery.credits``)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from lu_machinery import state_paths
from lu_machinery.common.repo_root import state_root
from lu_machinery.credits.check import check_repo
from lu_machinery.credits.schema import CreditsError, is_valid_page_id
from lu_machinery.credits.sync import sync_repo
from lu_machinery.orchestration.fleet_repos import (
    FleetRepoError,
    resolve_fleet_repo,
    resolve_fleet_repo_by_slug,
)


def _parse_only_page(raw: str | None) -> tuple[str, str] | None:
    if raw is None:
        return None
    if "/" not in raw:
        raise CreditsError("invalid_page", f"--only-page must be <surface>/<page>, got {raw!r}")
    surface, page_id = raw.split("/", 1)
    if not surface or not is_valid_page_id(page_id):
        raise CreditsError("invalid_page", f"invalid --only-page {raw!r}")
    return surface, page_id


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m lu_machinery.credits",
        description="Write and verify append-only per-page credits records (page_credits.v1) and their summary.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -m lu_machinery.credits sync --repo kube-dojo --repo-root /path/to/worktree\n"
            "  .venv/bin/python -m lu_machinery.credits sync --repo kube-dojo --only-page daily-pack/ztt-module-0.1 --dry-run\n"
            "  .venv/bin/python -m lu_machinery.credits check --base origin/main --head HEAD\n"
            "\n"
            "Exit codes: 0 on success; 1 on validation/refusal error; 2 on argument error.\n"
            "Related: docs/design/page-credits-line.md, lu_machinery/api/credits_router.py"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sync_p = sub.add_parser(
        "sync",
        help="Derive and append new credits rows and regenerate credits/summary.json.",
    )
    sync_p.add_argument("--repo", required=True, help="Fleet repo key or owner/name slug (must declare credits_map).")
    sync_p.add_argument("--repo-root", type=Path, default=None, help="Target checkout or worktree path (default: fleet primary).")
    sync_p.add_argument("--credits-map", default=None, help="Override repo-relative surface map path (default: fleet_repos credits_map).")
    sync_p.add_argument("--since", default=None, help="Start walking first-parent commits strictly after this commit SHA.")
    sync_p.add_argument("--only-page", default=None, help="Limit sync to one <surface>/<page> target.")
    sync_p.add_argument("--dry-run", action="store_true", help="Compute rows and summary without writing any files.")
    sync_p.add_argument("--no-github", action="store_true", help="Disable GitHub PR comment and contents API lookups.")
    sync_p.add_argument("--task-root", type=Path, default=None, help="Override batch_state/tasks directory.")
    sync_p.add_argument("--batch-state", type=Path, default=None, help="Override batch_state directory.")
    sync_p.add_argument("--json", action="store_true", dest="as_json", help="Print JSON result (default output is JSON).")

    check_p = sub.add_parser(
        "check",
        help="Verify row schemas, append-only history (with --base/--head), orphan absence and summary freshness offline.",
    )
    check_p.add_argument("--repo", default=None, help="Optional fleet repo key or slug (resolves credits_map when given).")
    check_p.add_argument("--repo-root", type=Path, default=Path("."), help="Checkout root to verify (default: current directory).")
    check_p.add_argument("--credits-map", default=None, help="Repo-relative surface map path (default: credits/surfaces.v1.json).")
    check_p.add_argument("--base", default=None, help="Base Git ref/SHA for append-only diff check (requires --head).")
    check_p.add_argument("--head", default=None, help="Head Git ref/SHA for append-only diff check (requires --base).")
    check_p.add_argument("--json", action="store_true", dest="as_json", help="Print JSON result (default output is JSON).")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "sync":
            repo = resolve_fleet_repo_by_slug(args.repo)
            credits_map_rel = args.credits_map or repo.credits_map
            if not credits_map_rel:
                raise CreditsError("credits_not_configured", f"repository {repo.key!r} has no credits_map configured")
            checkout = (
                args.repo_root
                if args.repo_root is not None
                else resolve_fleet_repo(repo.key, primary_root=state_root())[1]
            )
            batch_state = args.batch_state
            if batch_state is None:
                try:
                    batch_state = state_paths.batch_state_dir()
                except Exception:
                    batch_state = None
            result = sync_repo(
                checkout,
                repo_slug=repo.github,
                repo_key=repo.key,
                credits_map_rel=credits_map_rel,
                since_commit=args.since,
                only_page=_parse_only_page(args.only_page),
                dry_run=args.dry_run,
                use_github=not args.no_github,
                task_root=args.task_root,
                batch_state_dir=batch_state,
            )
            print(json.dumps(result.to_dict(), sort_keys=True))
            return 0

        if args.command == "check":
            credits_map_rel = args.credits_map
            if credits_map_rel is None and args.repo is not None:
                repo = resolve_fleet_repo_by_slug(args.repo)
                if not repo.credits_map:
                    raise CreditsError("credits_not_configured", f"repository {repo.key!r} has no credits_map configured")
                credits_map_rel = repo.credits_map
            result_chk = check_repo(
                args.repo_root,
                credits_map_rel=credits_map_rel or "credits/surfaces.v1.json",
                base=args.base,
                head=args.head,
            )
            print(json.dumps(result_chk.to_dict(), sort_keys=True))
            return 0 if result_chk.ok else 1
    except (CreditsError, FleetRepoError) as exc:
        code = exc.code if isinstance(exc, CreditsError) else "fleet_repo_error"
        print(json.dumps({"ok": False, "error": code, "detail": str(exc)}, sort_keys=True), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
