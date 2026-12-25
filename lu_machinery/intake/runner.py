"""CLI orchestrator for unified daily intake (`run` and `coverage`)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery.intake.advisories import collect_advisories, derive_installed_package_names
from lu_machinery.intake.cli_watch import collect_cli_releases
from lu_machinery.intake.drift import collect_drift
from lu_machinery.intake.kubedojo import collect_kubedojo
from lu_machinery.intake.models import COLLECTOR_NAMES, INTAKE_SCHEMA_VERSION, CollectorResult, IntakeItem
from lu_machinery.intake.persist import (
    NEWS_API_URL_ENV,
    NEWS_STORE_CLI_ENV,
    AlertStateError,
    CtoPublisher,
    DirectAddFn,
    NewsLookupError,
    PriorNewsState,
    alert_cto_if_high,
    default_state_dir,
    fetch_existing_event_keys,
    load_alert_state,
    persist_items,
)
from lu_machinery.intake.secnews import collect_secnews
from lu_machinery.intake.site_updates import file_site_updates
from lu_machinery.intake.stack_inventory import _default_repo_root, build_coverage_report
from lu_machinery.intake.triage import LlmRunner, triage_items

CollectorFn = Callable[[], CollectorResult]
SiteUpdatesFn = Callable[..., dict[str, Any]]


def _resolve_optional_repos(
    *,
    kubedojo_repo: Path | None = None,
    infra_repo: Path | None = None,
    product_repo: Path | None = None,
) -> tuple[Path | None, Path | None, Path | None, dict[str, Path] | None]:
    """Resolve optional sibling/fleet repo paths with auto-discovery when directories exist."""
    machinery_checkout = _default_repo_root()
    parent = machinery_checkout.parent

    resolved_product = product_repo
    if resolved_product is None:
        env_product = (os.environ.get("LU_PRODUCT_ROOT") or "").strip()
        if env_product and Path(env_product).is_dir():
            resolved_product = Path(env_product)
        elif (parent / "learn-ukrainian").is_dir():
            resolved_product = parent / "learn-ukrainian"

    resolved_kubedojo = kubedojo_repo
    if resolved_kubedojo is None and (parent / "kube-dojo").is_dir():
        resolved_kubedojo = parent / "kube-dojo"

    resolved_infra = infra_repo
    if resolved_infra is None and (parent / "machinery-infra").is_dir():
        resolved_infra = parent / "machinery-infra"

    repo_dirs: dict[str, Path] = {}
    if machinery_checkout.is_dir():
        repo_dirs["machinery"] = machinery_checkout
    if resolved_product is not None:
        repo_dirs["public"] = resolved_product
    if resolved_kubedojo is not None:
        repo_dirs["kube-dojo"] = resolved_kubedojo
    if resolved_infra is not None:
        repo_dirs["infra-private"] = resolved_infra

    return resolved_kubedojo, resolved_infra, resolved_product, (repo_dirs or None)


def _has_configured_news_backend(
    *,
    conn: Any | None,
    news_cli: str | None,
    news_api_url: str | None,
) -> bool:
    return (
        conn is not None
        or news_cli is not None
        or news_api_url is not None
        or os.environ.get(NEWS_STORE_CLI_ENV) is not None
        or bool((os.environ.get(NEWS_API_URL_ENV) or "").strip())
        or bool((os.environ.get("LU_DRIVER_STATE_DSN") or "").strip())
    )


def parse_collectors_arg(raw: str | None) -> tuple[str, ...]:
    """Parse comma-separated collector names and reject unknown names."""
    if raw is None or not raw.strip():
        return COLLECTOR_NAMES
    chosen: list[str] = []
    for part in raw.split(","):
        name = part.strip().lower()
        if not name:
            continue
        if name not in COLLECTOR_NAMES:
            raise ValueError(f"unknown collector {name!r}; expected one of: {', '.join(COLLECTOR_NAMES)}")
        if name not in chosen:
            chosen.append(name)
    if not chosen:
        raise ValueError("at least one collector must be specified")
    return tuple(chosen)


def run_intake(
    *,
    collectors: Sequence[str] = COLLECTOR_NAMES,
    dry_run: bool = False,
    no_llm: bool = False,
    baseline: bool = False,
    include_dpkg: bool = False,
    inventory_path: Path | None = None,
    kubedojo_repo: Path | None = None,
    infra_repo: Path | None = None,
    product_repo: Path | None = None,
    state_dir: Path | None = None,
    installed_packages: Sequence[str] = (),
    collector_overrides: Mapping[str, CollectorFn] | None = None,
    existing_keys: set[str] | None = None,
    llm_runner: LlmRunner | None = None,
    news_conn: Any | None = None,
    news_cli: str | None = None,
    news_api_url: str | None = None,
    direct_add_fn: DirectAddFn | None = None,
    cto_publisher: CtoPublisher | None = None,
    site_updates_fn: SiteUpdatesFn | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run selected collectors, triage only unseen items, persist idempotently, and alert CTO on HIGH.

    ``site_updates_fn`` files site update issues for all collected items. Without it nothing is filed.
    """
    current_now = (now or datetime.now(UTC)).astimezone(UTC)
    overrides = collector_overrides or {}

    resolved_kubedojo, _resolved_infra, _resolved_product, advisories_repo_dirs = _resolve_optional_repos(
        kubedojo_repo=kubedojo_repo,
        infra_repo=infra_repo,
        product_repo=product_repo,
    )

    def _run_secnews() -> CollectorResult:
        derived_pkgs = derive_installed_package_names(
            include_dpkg=include_dpkg,
            inventory_path=inventory_path,
            extra_names=installed_packages,
        )
        return collect_secnews(installed_packages=derived_pkgs, now=current_now)

    def _run_advisories() -> CollectorResult:
        return collect_advisories(
            repo_dirs=advisories_repo_dirs,
            inventory_path=inventory_path,
            include_dpkg=include_dpkg,
        )

    default_factories: dict[str, CollectorFn] = {
        "secnews": _run_secnews,
        "advisories": _run_advisories,
        "cli": lambda: collect_cli_releases(baseline=baseline, now=current_now),
        "kubedojo": lambda: collect_kubedojo(kubedojo_repo=resolved_kubedojo, now=current_now),
        "drift": lambda: collect_drift(now=current_now),
    }

    collector_results: list[CollectorResult] = []
    collected_by_key: dict[str, IntakeItem] = {}
    collector_errors: list[str] = []

    for name in collectors:
        fn = overrides.get(name) or default_factories[name]
        result = fn()
        collector_results.append(result)
        for err in result.errors:
            collector_errors.append(f"{name}:{err}")
        for item in result.items:
            if item.event_key not in collected_by_key:
                collected_by_key[item.event_key] = item

    all_items = list(collected_by_key.values())
    runtime_errors: list[str] = []

    prior_urgencies: dict[str, str] = {}
    prior_states: dict[str, PriorNewsState] = {}
    if existing_keys is not None:
        known_keys = existing_keys
    elif dry_run and not _has_configured_news_backend(conn=news_conn, news_cli=news_cli, news_api_url=news_api_url):
        known_keys = set()
    else:
        try:
            known_keys = fetch_existing_event_keys(
                candidate_keys=[item.event_key for item in all_items],
                prior_urgencies=prior_urgencies,
                prior_states=prior_states,
                conn=news_conn,
                news_cli=news_cli,
                news_api_url=news_api_url,
            )
        except NewsLookupError as exc:
            # Fail closed: do NOT treat all items as unseen, do NOT call LLM, and do NOT alert CTO.
            runtime_errors.append(f"news_lookup:{exc.reason}")
            return {
                "schema": INTAKE_SCHEMA_VERSION,
                "observed_at": current_now.isoformat().replace("+00:00", "Z"),
                "status": "error",
                "dry_run": dry_run,
                "no_llm": no_llm,
                "baseline": baseline,
                "collectors": [r.to_dict() for r in collector_results],
                "collected_total": len(all_items),
                "unseen_total": 0,
                "triage": {"mode": "skipped_lookup_error", "triaged": 0, "errors": [exc.reason]},
                "verdicts": {},
                "persistence": {
                    "dry_run": dry_run,
                    "backend": "skipped",
                    "created": 0,
                    "updated": 0,
                    "skipped": len(all_items),
                    "errors": [f"news_lookup:{exc.reason}"],
                    "items": [],
                },
                "cto_alert": {"sent": False, "reason": f"news_lookup_failed:{exc.reason}", "high_count": 0},
                "errors": collector_errors + runtime_errors,
            }

    unseen_items = [item for item in all_items if item.event_key not in known_keys]

    verdicts, triage_stats = triage_items(
        unseen_items,
        no_llm=no_llm,
        llm_runner=llm_runner,
    )

    # news_store merges the higher urgency on conflict. Re-adding a known item
    # without its original verdict would undo a LOW or MEDIUM classification.
    # Confirmed exposure can change after first sight, e.g. a later KEV listing,
    # while respecting prior human drop/daily judgments (F2 of #3560).
    prior_alerted_keys: Mapping[str, str] = {}
    alert_state_unreadable = False
    if state_dir is not None:
        try:
            prior_alerted_keys = load_alert_state(state_dir)["alerted_keys"]
        except AlertStateError:
            alert_state_unreadable = True

    exposures: list[IntakeItem] = []
    promotions: list[IntakeItem] = []
    for item in all_items:
        if item.event_key not in known_keys or not (item.in_kev or item.active_exposure):
            continue
        prior = prior_states.get(item.event_key)
        if prior is None:
            # A key-only legacy listing allows an idempotent upsert without proving a new alert is due.
            exposures.append(item)
            continue
        if prior.dropped:
            # Dropped entries stay dropped in storage. Only a new KEV listing alerts once.
            if item.in_kev:
                promotions.append(item)
            continue
        if prior.urgency == "urgent":
            continue
        if prior.judged and (
            not item.in_kev or alert_state_unreadable or f"kev:{item.event_key}" in prior_alerted_keys
        ):
            # An entry a person set to daily is not raised by exposure alone, and an
            # already-raised KEV listing must not overwrite a later daily judgment.
            continue
        exposures.append(item)
        promotions.append(item)

    persistence = persist_items(
        unseen_items + exposures,
        verdicts,
        dry_run=dry_run,
        conn=news_conn,
        news_cli=news_cli,
        direct_add_fn=direct_add_fn,
    )

    try:
        alert = alert_cto_if_high(
            unseen_items + promotions,
            verdicts,
            dry_run=dry_run,
            publisher=cto_publisher,
            state_dir=state_dir,
            now=current_now,
            prior_states=prior_states,
        )
    except AlertStateError as exc:
        runtime_errors.append(f"alert_state:{exc.reason}")
        alert = {"sent": False, "reason": f"alert_state_failed:{exc.reason}", "high_count": 0}

    site_updates = (
        site_updates_fn(
            all_items, checkouts=advisories_repo_dirs or {}, dry_run=dry_run, now=current_now, state_dir=state_dir,
        )
        if site_updates_fn is not None
        else {"issues": [], "undecided": [], "errors": []}
    )
    runtime_errors.extend(site_updates["errors"])

    has_error = (
        any(r.status == "error" for r in collector_results)
        or bool(persistence.get("errors"))
        or bool(runtime_errors)
        or (alert.get("high_count", 0) > 0 and not dry_run and not alert.get("sent", False))
    )
    status = "error" if has_error else ("degraded" if collector_errors else "ok")

    return {
        "schema": INTAKE_SCHEMA_VERSION,
        "observed_at": current_now.isoformat().replace("+00:00", "Z"),
        "status": status,
        "dry_run": dry_run,
        "no_llm": no_llm,
        "baseline": baseline,
        "collectors": [r.to_dict() for r in collector_results],
        "collected_total": len(all_items),
        "unseen_total": len(unseen_items),
        "triage": triage_stats,
        "verdicts": {k: v.to_dict() for k, v in verdicts.items()},
        "persistence": persistence,
        "cto_alert": alert,
        "site_updates": site_updates,
        "errors": collector_errors + list(persistence.get("errors") or ()) + runtime_errors,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lu_machinery.intake",
        description="Unified daily on-server intake job (secnews, advisories, cli, kubedojo, drift) and stack coverage guard.",
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -I -m lu_machinery.intake run --collectors secnews --no-llm --json\n"
            "  .venv/bin/python -I -m lu_machinery.intake coverage --json\n\n"
            "Outputs: JSON (with --json) or concise text summary on stdout; errors on stderr.\n"
            "Exit codes: 0 ok/degraded, 1 hard error or unmapped coverage, 2 invalid arguments."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    subs = parser.add_subparsers(dest="command", required=True)

    run_p = subs.add_parser("run", help="Run deterministic intake collectors, triage, persistence, and CTO alerting.")
    run_p.add_argument(
        "--collectors",
        default=",".join(COLLECTOR_NAMES),
        help=f"Comma-separated collectors to run (default: {','.join(COLLECTOR_NAMES)})",
    )
    run_p.add_argument("--dry-run", action="store_true", help="Validate and preview items without persisting or alerting")
    run_p.add_argument("--no-llm", action="store_true", help="Use deterministic rule-based impact triage (zero LLM spend)")
    run_p.add_argument("--baseline", action="store_true", help="Run CLI watch in baseline mode (installed->latest + 90d features)")
    run_p.add_argument(
        "--include-dpkg",
        action="store_true",
        help="Include installed dpkg OS packages for secnews USN filtering and advisories matching",
    )
    run_p.add_argument(
        "--inventory-path",
        type=Path,
        help="Optional OS/kernel inventory JSON file passed to advisories and secnews USN filtering",
    )
    run_p.add_argument(
        "--kubedojo-repo",
        type=Path,
        help="Path to kube-dojo checkout (auto-discovered from sibling directory when present)",
    )
    run_p.add_argument(
        "--infra-repo",
        type=Path,
        help="Path to machinery-infra checkout (auto-discovered from sibling directory when present)",
    )
    run_p.add_argument(
        "--product-repo",
        type=Path,
        help="Path to learn-ukrainian product checkout (auto-discovered from LU_PRODUCT_ROOT or sibling when present)",
    )
    run_p.add_argument(
        "--state-dir",
        type=Path,
        default=None,
        help="Directory for durable atomic alerted_keys.json state (defaults to /var/lib/machinery/batch_state/intake)",
    )
    run_p.add_argument("--json", action="store_true", help="Emit daily-intake.v1 JSON on stdout")

    cov_p = subs.add_parser("coverage", help="Emit programmatically derived stack inventory and feed coverage report.")
    cov_p.add_argument("--repo-root", type=Path, help="Repository root to inspect (defaults to machinery checkout)")
    cov_p.add_argument("--include-siblings", action="store_true", help="Also scan sibling fleet repos if present")
    cov_p.add_argument("--include-dpkg", action="store_true", help="Also include installed dpkg OS packages on Linux")
    cov_p.add_argument("--json", action="store_true", help="Emit intake-coverage.v1 JSON on stdout")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "coverage":
        report = build_coverage_report(
            repo_root=args.repo_root,
            include_siblings=args.include_siblings,
            include_dpkg=args.include_dpkg,
        )
        if args.json:
            print(json.dumps(report, sort_keys=True))
        else:
            print(
                f"Stack coverage: {report['mapped']}/{report['total']} mapped, "
                f"{report['unmapped']} unmapped."
            )
            for row in report["unmapped_components"]:
                print(f"  UNMAPPED: {row['component']} ({row['ecosystem']}) in {row['source_file']}")
        return 1 if report["unmapped"] > 0 else 0

    try:
        selected = parse_collectors_arg(args.collectors)
    except ValueError as exc:
        print(f"intake: {exc}", file=sys.stderr)
        return 2

    report = run_intake(
        collectors=selected,
        dry_run=args.dry_run,
        no_llm=args.no_llm,
        baseline=args.baseline,
        include_dpkg=args.include_dpkg,
        inventory_path=args.inventory_path,
        kubedojo_repo=args.kubedojo_repo,
        infra_repo=args.infra_repo,
        product_repo=args.product_repo,
        state_dir=args.state_dir if args.state_dir is not None else default_state_dir(),
        site_updates_fn=file_site_updates,
    )
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        pers = report["persistence"]
        print(
            f"Daily intake [{report['status']}]: collected={report['collected_total']} "
            f"unseen={report['unseen_total']} created={pers['created']} updated={pers['updated']} "
            f"high_alert_sent={report['cto_alert'].get('sent', False)}"
        )
    return 1 if report["status"] == "error" else 0
