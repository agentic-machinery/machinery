"""Per fleet repository git and GitHub counts for the existing Monitor Prometheus scrape.

One background read refreshes every repository at most once per :data:`REFRESH_S`: the leftovers report
(:func:`~lu_machinery.api.git_hygiene_router.compute_repo_leftovers`, the numbers ``/api/git/cleanup?repo=``
serves) and one GitHub GraphQL call for the open pull request, open issue and stale issue counts. The scrape
only reads the stored snapshot. A count that a failed read leaves unknown is not exported (never 0); its
``lu_fleet_git_collection_success`` is 0 and ``lu_fleet_git_last_error`` names the reason.

The public scrape carries a repository's rows only while its registry row is public and that same GitHub
read reported it public; the loopback-only scrape carries every repository (``scope="all"``).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from prometheus_client.core import GaugeMetricFamily, Metric

from lu_machinery.orchestration.fleet_repos import FleetRepoError, load_fleet_repos

from .git_hygiene_router import (
    CLASS_CLOSED,
    CLASS_MERGED,
    CLASS_NO_PR,
    CLASS_OPEN,
    CLASS_PROTECTED,
    CLASS_RUNNING,
    CLASS_UNKNOWN,
    _graphql,
    _ReadFailed,
    compute_repo_leftovers,
    registry_public,
)
from .monitor_context import MonitorContext
from .state_helpers import cache_get_stored, ctx_scoped_ttl_key, schedule_cache_refresh

# GitHub is read at most once per repository in this window (the shared API budget).
REFRESH_S = 900.0
STALE_ISSUE_DAYS = 14
KINDS = ("worktrees", "local_branches", "remote_branches")
# The leftovers report's classes as the metric names them. ``main`` is every protected entry (the default
# branch, the primary checkout's and interactive sessions'); ``unknown`` has no PR and no running task;
# ``undecided`` is a row a failed read left without a class.
CLASS_LABELS = {
    CLASS_PROTECTED: "main",
    CLASS_RUNNING: "running_task",
    CLASS_OPEN: "open_pr",
    CLASS_MERGED: "merged_pr_leftover",
    CLASS_CLOSED: "closed_pr_leftover",
    CLASS_NO_PR: "unknown",
    CLASS_UNKNOWN: "undecided",
}
_COUNTS_QUERY = (
    "query($owner: String!, $name: String!, $stale: String!) { repository(owner: $owner, name: $name) {"
    " nameWithOwner isPrivate pullRequests(states: [OPEN]) { totalCount } issues(states: [OPEN]) { totalCount } }"
    " search(type: ISSUE, query: $stale, first: 0) { issueCount } }"
)


def _github_counts(cwd: Path, slug: str, now: datetime) -> tuple[dict[str, int], bool]:
    """Open PRs, open issues and open issues not updated in :data:`STALE_ISSUE_DAYS`, and whether GitHub
    reported the repository private; ``_ReadFailed`` otherwise."""
    owner, _, name = slug.partition("/")
    cutoff = (now - timedelta(days=STALE_ISSUE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    data = _graphql(cwd, _COUNTS_QUERY, owner=owner, name=name, stale=f"repo:{slug} is:issue is:open updated:<{cutoff}")
    repository, search = data.get("repository"), data.get("search")
    try:
        counts = {
            "open_pull_requests": repository["pullRequests"]["totalCount"],  # type: ignore[index]
            "open_issues": repository["issues"]["totalCount"],  # type: ignore[index]
            "open_issues_stale": search["issueCount"],  # type: ignore[index]
        }
    except (KeyError, TypeError):
        raise _ReadFailed("github_invalid_response") from None
    private, name_with_owner = repository.get("isPrivate"), repository.get("nameWithOwner")  # type: ignore[union-attr]
    if type(private) is not bool or not all(type(value) is int and value >= 0 for value in counts.values()):
        raise _ReadFailed("github_invalid_response")
    # A renamed or transferred repository answers for its new name while the stale-issue search does not:
    # counts for any other repository than the one asked for are refused.
    if not isinstance(name_with_owner, str) or name_with_owner.lower() != slug.lower():
        raise _ReadFailed("repository_identity_mismatch")
    return counts, private


def compute_fleet_git_metrics(project_root: Path, tasks_dir: Path) -> dict[str, Any]:
    """One reading of every fleet repository: its leftovers counts and its GitHub counts, each with its error."""
    now = datetime.now(UTC)
    try:
        registry = load_fleet_repos()
    except FleetRepoError:
        return {"error": "registry_unavailable", "repositories": {}}
    repositories: dict[str, Any] = {}
    for key in registry:
        report = compute_repo_leftovers(project_root, key, tasks_dir=tasks_dir, repos=registry)
        slug = report.get("repository")
        github: dict[str, int] | None = None
        github_error: str | None = "repository_resolution_failed"
        github_private: bool | None = None
        if isinstance(slug, str):
            try:
                (github, github_private), github_error = _github_counts(project_root, slug, now), None
            except _ReadFailed as exc:
                github_error = exc.reason
        repositories[key] = {
            # Unknown visibility is private.
            "public": registry_public(registry[key]) and github_private is False,
            "git": report.get("counts"),
            "git_error": report.get("error"),
            "github": github,
            "github_error": github_error,
        }
    return {"error": None, "repositories": repositories}


class FleetGitCollector:
    """Export the stored fleet git snapshot; the reads run off the scrape path.

    ``scope="public"`` exports only the repositories confirmed public and schedules the refresh;
    ``scope="all"`` exports every repository, for the loopback scrape, and never schedules a read.
    """

    def __init__(self, context: MonitorContext, *, scope: str = "public") -> None:
        if scope not in ("public", "all"):
            raise ValueError(f"unknown fleet git metrics scope: {scope!r}")
        self.context = context
        self.scope = scope

    def _key(self) -> str:
        return ctx_scoped_ttl_key(self.context, "git", "fleet-metrics")

    def _refresh(self) -> dict[str, Any]:
        roots = self.context.roots
        return compute_fleet_git_metrics(roots.project_root, roots.batch_state_dir / "tasks")

    def collect(self) -> Iterator[Metric]:
        # The fleet registry, its host checkouts and GitHub are live state: a fixture context
        # (``root`` set) never reads them, as ``runtime_router._adapters_dir`` never lists real adapters.
        if self.context.root is not None:
            return
        key = self._key()
        stored = cache_get_stored(key)
        public = self.scope == "public"
        if public and (stored is None or stored[1] >= REFRESH_S):
            schedule_cache_refresh(
                key, REFRESH_S, self._refresh,
                should_refresh=lambda: (current := cache_get_stored(key)) is None or current[1] >= REFRESH_S,
            )
        if stored is None:
            return
        snapshot, age = stored
        if not isinstance(snapshot, dict):
            return
        yield GaugeMetricFamily("lu_fleet_git_snapshot_age_seconds", "Age of the stored fleet git reading.", value=age)
        success = GaugeMetricFamily(
            "lu_fleet_git_collection_success", "Whether the last reading of this source succeeded in full.",
            labels=["repo", "source"],
        )
        last_error = GaugeMetricFamily(
            "lu_fleet_git_last_error", "The failed sections of the last reading of this source.",
            labels=["repo", "source", "reason"],
        )
        entries = GaugeMetricFamily(
            "lu_fleet_git_entries", "Worktrees in the host checkout, local and remote branches, by class.",
            labels=["repo", "kind", "class"],
        )
        without_issue = GaugeMetricFamily(
            "lu_fleet_git_entries_without_issue", "Entries other than main with no linked issue, by kind.",
            labels=["repo", "kind"],
        )
        closed_heads = GaugeMetricFamily(
            "lu_fleet_git_branches_at_closed_pr_head", "Local and remote branches whose tip is a merged or closed PR's head.",
            labels=["repo"],
        )
        leftovers = GaugeMetricFamily(
            "lu_fleet_git_leftovers", "Branches beyond open PRs, protected and running tasks, plus orphaned worktrees.",
            labels=["repo"],
        )
        github_families = {
            "open_pull_requests": GaugeMetricFamily("lu_fleet_github_open_pull_requests", "Open pull requests.",
                                                    labels=["repo"]),
            "open_issues": GaugeMetricFamily("lu_fleet_github_open_issues", "Open issues.", labels=["repo"]),
            "open_issues_stale": GaugeMetricFamily(
                "lu_fleet_github_open_issues_stale", f"Open issues not updated in {STALE_ISSUE_DAYS} days.", labels=["repo"],
            ),
        }
        if snapshot.get("error"):
            last_error.add_metric(["", "registry", snapshot["error"]], 1)
        for repo, row in snapshot.get("repositories", {}).items():
            if public and row.get("public") is not True:
                continue
            counts, github = row.get("git") or {}, row.get("github")
            for source, error in (("git", row.get("git_error")), ("github", row.get("github_error"))):
                success.add_metric([repo, source], int(error is None))
                if error is not None:
                    last_error.add_metric([repo, source, error], 1)
            # Classes are decided only when every read they need succeeded (the report then has its
            # ``no_issue_link`` measure); otherwise the kind's whole count is ``undecided``, never a 0 per class.
            classified = counts.get("no_issue_link") is not None
            for kind in KINDS:
                by_class = counts.get(kind)
                if not isinstance(by_class, dict):
                    continue
                if not classified:
                    entries.add_metric([repo, kind, CLASS_LABELS[CLASS_UNKNOWN]], sum(by_class.values()))
                    continue
                for name, count in by_class.items():
                    if name in CLASS_LABELS:
                        entries.add_metric([repo, kind, CLASS_LABELS[name]], count)
                unlinked = (counts.get("no_issue_link") or {}).get(kind)
                if unlinked is not None:
                    without_issue.add_metric([repo, kind], unlinked)
            if counts.get("tip_at_merged_or_closed_pr_head") is not None:
                closed_heads.add_metric([repo], counts["tip_at_merged_or_closed_pr_head"])
            if counts.get("leftovers") is not None:
                leftovers.add_metric([repo], counts["leftovers"])
            for name, family in github_families.items():
                if github is not None:
                    family.add_metric([repo], github[name])
        yield from (success, last_error, entries, without_issue, closed_heads, leftovers, *github_families.values())
