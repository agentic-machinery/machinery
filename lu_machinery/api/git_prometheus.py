"""Fleet hygiene counts for the Monitor's Prometheus scrape, read from the leftovers report.

The series are the ``counts`` of ``GET /api/git/cleanup?repo=<key>``
(:func:`~lu_machinery.api.git_hygiene_router.compute_repo_leftovers`), taken from the value that route last
stored. The Monitor refreshes these reports in the background. A scrape never computes a report or reads
GitHub. The route stores only complete reports, and the scrape omits counts from expired reports.

The public scrape carries a repository only while it is confirmed public now
(:func:`~lu_machinery.api.git_hygiene_router.confirmed_public_by_key`, the rule the route applies); the
direct loopback scrape (``scope="all"``) carries every repository.
"""

from __future__ import annotations

from collections.abc import Iterator

from prometheus_client.core import GaugeMetricFamily, Metric

from lu_machinery.orchestration.fleet_repos import FleetRepoError, load_fleet_repos

from .git_hygiene_router import CLASSES, LEFTOVERS_TTL_S, confirmed_public_by_key, stored_repo_leftovers
from .monitor_context import MonitorContext

KINDS = ("worktrees", "local_branches", "remote_branches")
REPORT_MAX_AGE_S = 2 * LEFTOVERS_TTL_S
# The report's measures, each exported as ``lu_fleet_git_<name>{repo}``.
MEASURES = ("tip_at_merged_or_closed_pr_head", "remote_leftovers", "leftovers", "no_pr_local_older_than_7_days",
            "worktrees_idle_over_24_hours")
GITHUB_COUNTS = ("open_pull_requests", "open_issues", "open_issues_stale_14_days")


def _label(name: str) -> str:
    """A report class as a label value: ``running task`` -> ``running_task``, ``no-PR`` -> ``no_pr``."""
    return name.lower().replace(" ", "_").replace("-", "_")


def _count(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


class FleetGitCollector:
    """Export each fleet repository's stored leftovers counts; ``scope`` is ``public`` or ``all``."""

    def __init__(self, context: MonitorContext, *, scope: str = "public") -> None:
        if scope not in ("public", "all"):
            raise ValueError(f"unknown fleet git metrics scope: {scope!r}")
        self.context = context
        self.scope = scope

    def collect(self) -> Iterator[Metric]:
        try:
            registry = load_fleet_repos()
        except FleetRepoError:
            return
        confirmed = confirmed_public_by_key(self.context) if self.scope == "public" else None
        age = GaugeMetricFamily("lu_fleet_git_report_age_seconds",
                                "Age of the stored leftovers report the repository's series come from.", labels=["repo"])
        entries = GaugeMetricFamily("lu_fleet_git_entries",
                                    "Worktrees, local branches and remote branches by leftovers class.",
                                    labels=["repo", "kind", "class"])
        totals = GaugeMetricFamily("lu_fleet_git_entry_count",
                                   "Worktree, local branch and remote branch counts.", labels=["repo", "kind"])
        unlinked = GaugeMetricFamily("lu_fleet_git_entries_without_issue",
                                     "Entries an open, merged, closed or no PR holds that tie to no issue, by kind.",
                                     labels=["repo", "kind"])
        measures = {name: GaugeMetricFamily(f"lu_fleet_git_{name}", f"The leftovers report's {name} count.",
                                            labels=["repo"]) for name in MEASURES}
        github = {name: GaugeMetricFamily(f"lu_fleet_github_{name}", f"GitHub's count of {name.replace('_', ' ')}.",
                                          labels=["repo"]) for name in GITHUB_COUNTS}
        for key in registry:
            stored = stored_repo_leftovers(self.context, key)
            if stored is None:
                continue
            report, report_age = stored
            if not isinstance(report, dict) or report.get("repo") != key:
                continue
            slug = report.get("repository")
            if confirmed is not None and not (isinstance(slug, str) and (key, slug.lower()) in confirmed):
                continue
            counts = report.get("counts")
            if not isinstance(counts, dict):
                continue
            age.add_metric([key], report_age)
            if report_age >= REPORT_MAX_AGE_S:
                continue
            no_link = counts.get("no_issue_link")
            for kind in KINDS:
                by_class = counts.get(kind)
                if isinstance(by_class, dict):
                    values = {name: _count(by_class.get(name)) for name in CLASSES}
                    for name, value in values.items():
                        if value is not None:
                            entries.add_metric([key, kind, _label(name)], value)
                    if all(value is not None for value in values.values()):
                        totals.add_metric([key, kind], sum(value for value in values.values() if value is not None))
                if isinstance(no_link, dict) and (value := _count(no_link.get(kind))) is not None:
                    unlinked.add_metric([key, kind], value)
            for name, family in (*measures.items(), *github.items()):
                if (value := _count(counts.get(name))) is not None:
                    family.add_metric([key], value)
        yield from (age, entries, totals, unlinked, *measures.values(), *github.values())
