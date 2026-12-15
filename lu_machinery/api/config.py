"""Machinery configuration for the Monitor API: roots, stores and the product entry.

Curriculum configuration (levels, seminar tracks, textbook roots) is product
code in ``scripts.project_api.config`` (Monitor split, C-4687).
"""

import os
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from lu_machinery import state_paths
from lu_machinery.common.repo_root import MachineryConfigError, StateRootError, machinery_path, product_root, state_root
from lu_machinery.orchestration import fleet_repos

# These two anchors predate Monitor project keys and already have public bookmarks.
_LEGACY_PROJECT_ANCHORS = {"public": "project-public", "kube-dojo": "project-kube-dojo"}


@dataclass(frozen=True)
class MonitorProjects:
    """Public presentation metadata, kept apart from the cached source observations."""

    named: dict[str, fleet_repos.MonitorProject]
    hidden: frozenset[str]
    hidden_slugs: frozenset[str]
    active_slugs: dict[str, str]
    aggregate_keys: dict[str, str]
    reason: str | None = None

    def catalog(self) -> dict[str, Any]:
        return {
            "status": "configuration_error" if self.reason else "ok",
            "reason": self.reason,
            "projects": [
                {"key": project.key, "name": project.name, "accent": project.accent, "sources": project.sources,
                 **({"legacy_anchor": legacy} if (legacy := _LEGACY_PROJECT_ANCHORS.get(key)) else {})}
                for key, project in self.named.items()
            ],
        }

    def public_key(self, registry_key: str, slug: str, source: str) -> str | None:
        project = self.named.get(registry_key)
        if project is not None and source in project.sources and self.active_slugs.get(registry_key) == slug.lower():
            return project.key
        return None

    def repository_rows(self, rows: list[dict[str, Any]], source: str) -> list[dict[str, Any]]:
        """Apply presentation after the source has made its own authorization decision."""
        if self.reason == "monitor_registry_unavailable":
            return []
        result = []
        for row in rows:
            key, slug = row.get("key"), row.get("repository")
            if key in self.hidden or (isinstance(slug, str) and slug.lower() in self.hidden_slugs):
                continue
            if key not in self.aggregate_keys:
                # The cached reading may still contain a removed registry entry.
                continue
            project = self.named.get(key)
            if project is not None:
                if row.get("private") is False and isinstance(slug, str) and self.active_slugs.get(key) == slug.lower():
                    row = {**row, "key": project.key, "name": project.name, "monitor_key": project.key,
                           "project_key": self.public_key(key, slug, source)}
                    result.append(row)
                    continue
                if row["status"] == "unknown" and source == "pull_requests":
                    result.append({**row, "key": project.key, "name": project.name, "repository": None,
                                   "private": False, "monitor_key": project.key, "project_key": None})
                    continue
                if row.get("private") is False:
                    # A different slug under the same key cannot carry evidence into the selected project.
                    continue
            if row.get("private") is True or key not in self.active_slugs or project is not None:
                # Source readers already redact private content. Hide its identifying row fields too.
                private_key = self.aggregate_keys[key]
                name = "Private infrastructure" if private_key == "infra-private" else "Private project"
                row = {**row, "key": private_key, "name": name, "repository": None, "private": True}
            result.append(row)
        return result


@cache
def _monitor_identities(path: Path) -> tuple[dict[str, fleet_repos.FleetRepo], dict[str, str]]:
    """Keep the registry and selector restart boundary separate from display settings."""
    repos = fleet_repos.load_fleet_repos(path)
    active = {}
    for key, repo in repos.items():
        if repo.authorized_visibility != "public":
            continue
        try:
            active[key] = fleet_repos.resolve_active_fleet_repo(key, repos=repos).active_github.lower()
        except fleet_repos.FleetRepoError:
            continue
    return repos, active


def _monitor_projects(path: Path) -> MonitorProjects:
    try:
        declared = fleet_repos.monitor_declarations(path)
        repos, active = _monitor_identities(path)
    except (ValueError, OSError, RuntimeError):
        return MonitorProjects({}, frozenset(), frozenset(), {}, {}, "monitor_registry_unavailable")
    named: dict[str, fleet_repos.MonitorProject] = {}
    hidden: set[str] = set()
    used: set[str] = set()
    reason = None
    for index, key in enumerate(repos):
        if key not in declared:
            continue
        try:
            project = fleet_repos.parse_monitor_project(declared[key], index)
            if project is None:
                hidden.add(key)
                continue
            if project.key in used:
                raise fleet_repos.MonitorProjectError("duplicate_monitor_key")
            used.add(project.key)
            if repos[key].authorized_visibility == "public":
                named[key] = project
        except fleet_repos.MonitorProjectError as exc:
            reason = reason or str(exc)
    if reason:
        # A bad declaration cannot accidentally reveal a project meant to be hidden.
        named.clear()
        hidden.update(declared)

    aggregate_keys = {key: ("infra-private" if key == "infra-private" else f"private-{index + 1}")
                      for index, key in enumerate(repos)}
    return MonitorProjects(
        dict(sorted(named.items(), key=lambda item: item[1].order)),
        frozenset(hidden),
        frozenset(slug.lower() for key in hidden for slug in repos[key].slugs),
        {key: slug for key, slug in active.items() if key not in hidden},
        aggregate_keys,
        reason,
    )


def monitor_projects() -> MonitorProjects:
    """Read live presentation settings over the active profile's pinned repositories."""
    try:
        path = fleet_repos.default_config_path()
    except MachineryConfigError:
        return MonitorProjects({}, frozenset(), frozenset(), {}, {}, "monitor_registry_unavailable")
    return _monitor_projects(path)


def _live_repo_root() -> Path:
    """Return the checkout Git operations and child tools must target."""
    configured = os.environ.get("LEARN_UK_REPO_ROOT")
    if not configured:
        return __getattr__("PRODUCT_ROOT")
    candidate = product_root(configured).resolve()
    if not (candidate / ".git").exists():
        raise RuntimeError(f"LEARN_UK_REPO_ROOT is not a Git checkout: {candidate}")
    return candidate


def batch_state_path(shared_root: Path) -> Path:
    """Resolve the Monitor store and validate its legacy environment assertion."""
    path = state_paths.batch_state_dir(shared_root)
    setting = "LEARN_UKRAINIAN_BATCH_STATE_DIR"
    if setting in os.environ and os.environ[setting] != str(path):
        raise StateRootError(f"{setting} disagrees with the durable state root")
    return path


def __getattr__(name: str) -> Path:
    """Resolve API paths on first use, without requiring roots at import.

    Product content belongs to the selected snapshot. Git operations and mutable
    stores belong to the configured live checkout and shared state respectively.
    """
    if name in {"PROJECT_ROOT", "PRODUCT_ROOT"}:
        # The two names are one root. _live_repo_root and the derived paths call
        # this directly, so a set alias is returned as is and never replaced; an
        # unset one takes the other's value before falling back to product_root().
        project, product = globals().get("PROJECT_ROOT"), globals().get("PRODUCT_ROOT")
        own = project if name == "PROJECT_ROOT" else product
        selected = own or product or project or product_root()
        globals().setdefault("PROJECT_ROOT", selected)
        globals().setdefault("PRODUCT_ROOT", selected)
    elif name == "LIVE_REPO_ROOT":
        selected = _live_repo_root()
    elif name == "CURRICULUM_ROOT":
        selected = __getattr__("PRODUCT_ROOT") / "curriculum" / "l2-uk-en"
    elif name == "DASHBOARDS_DIR":
        # The machinery pages ship in the release, never in the product checkout.
        selected = machinery_path("api/dashboards")
    elif name == "BATCH_STATE_DIR":
        return batch_state_path(state_root())
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = selected
    return selected


# Server settings
API_HOST = "127.0.0.1"  # nosec B104 — bind to localhost only
API_PORT = 8765
