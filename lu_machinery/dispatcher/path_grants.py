"""Owned paths a running write task gets without the coordinator (#3322).

``config/path_grants.yaml`` holds the rule: exact files and test directories per repository. This module reads
it from the installed package, checks one request against the fetched default branch and every live task, and
refuses on any doubt; ``store.auto_grant_paths`` records the grant. A refused path stays the coordinator's
decision. The rule guards an honest but mistaken worker; review, CI and the merge queue stay the backstop.
"""

import ast
import posixpath
import re
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath

RULE = "lu_machinery/config/path_grants.yaml"
_LITERAL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*")
_REFERENCE = re.compile(r"[\w.@-]+(?:/[\w.@-]+)+")
_MODULE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
_QUOTED = re.compile(r"""(['"`])([^'"`\n]+)\1""")


class Refused(ValueError):
    """The path needs the coordinator. The message names the reason and the path, never another task."""

    def __init__(self, reason: str, path: str | None = None):
        super().__init__(f"path_grant_needs_coordinator: {reason}" + (f": {path}" if path else ""))
        self.reason = reason


def automatic(record: dict) -> list[dict]:
    """The grants of this run that the dispatcher gave by the rule."""
    grants = record.get("owned_path_grants")
    return [grant for grant in grants if isinstance(grant, dict) and grant.get("automatic") is True
            ] if isinstance(grants, list) else []


def _rule(path: str, repository: dict, words: list[str]) -> str:
    """The one allowlist rule that names ``path``, a literal file."""
    if not _LITERAL.fullmatch(path):
        raise Refused("not_a_literal_file")
    folder, _, name = path.rpartition("/")
    matched: list[str] = [key for key, rule in repository["rules"].items() if path in rule.get("files", ()) or (
        folder in rule.get("directories", ()) and name.startswith(rule["prefix"]) and name.endswith(rule["suffix"])
        and len(name) > len(rule["prefix"]) + len(rule["suffix"]))]
    if len(matched) != 1:
        raise Refused("not_on_the_allowlist", path)
    if folder and set(words).intersection(re.split(r"[^a-z0-9]+", re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name).lower())):
        raise Refused("protected_test_name", path)
    return matched[0]


def _tier(path: str, slug: str) -> str:
    """The review tier a change of ``path`` takes; a security path counts as High, an unreadable table does too."""
    from lu_machinery.review.security_paths import is_security_sensitive_change
    from lu_machinery.review.tiers import classify_pr_files

    if is_security_sensitive_change([path]):
        return "high"
    return classify_pr_files([{"filename": path, "status": "modified"}], repository=slug)


def _targets(path: str, source: str) -> set[str]:
    """Repository files an existing test imports or names in a string."""
    names: set[str] = set()
    if path.endswith(".py"):
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                names.update({node.module, *(f"{node.module}.{alias.name}" for alias in node.names)})
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                names.add(node.value)
    else:
        quoted = {match[2] for match in _QUOTED.finditer(source)}
        names = quoted | {posixpath.normpath(posixpath.join(posixpath.dirname(path), name))
                          for name in quoted if name.startswith(".")}
    targets = {name for name in names if _REFERENCE.fullmatch(name) and not {".", ".."}.intersection(name.split("/"))}
    for name in names:
        if _MODULE.fullmatch(name):
            module = name.replace(".", "/")
            targets.update({f"{module}.py", f"{module}/__init__.py"})
    return targets


def _check_default_branch(root: Path, paths: list[str], guard_list: str, slug: str) -> None:
    """Judge the paths by the fetched default branch, which the task's own commits cannot change."""
    from lu_machinery.dispatcher import git

    def run(*args: str) -> str:
        return git._verification_git(root, *args, strip=False)

    probes = {str(parent) for path in paths for parent in PurePosixPath(path).parents if parent.parts}
    try:
        tip = run("rev-parse", "--verify", "--end-of-options", "refs/remotes/origin/HEAD^{commit}").strip()
        rows = run("--literal-pathspecs", "ls-tree", "-zt", "--full-tree", tip, "--", *sorted(probes | set(paths)))
        guards = {line.strip().split("::", 1)[0] for line in run("show", f"{tip}:{guard_list}").splitlines()}
        modes = {row.split("\t", 1)[1]: row.split(" ", 1)[0] for row in rows.split("\0") if row}
        sources = {path: run("show", f"{tip}:{path}") for path in paths if modes.get(path) == "100644"}
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Refused("default_branch_unreadable") from None
    for path in paths:
        if (modes.get(path) not in {None, "100644"}
                or any(modes.get(str(parent)) != "040000" for parent in PurePosixPath(path).parents if parent.parts)
                or (root / path).resolve() != root / path or (root / path).is_dir()):
            raise Refused("not_a_regular_file", path)
        if path in guards:
            raise Refused("guard_test", path)
        if "/" in path and path in sources:
            try:
                covered = "repo_wide" in sources[path] or any(
                    _tier(target, slug) == "high" for target in _targets(path, sources[path]))
            except (SyntaxError, ValueError, RecursionError):
                covered = True
            if covered:
                raise Refused("covers_a_protected_path", path)


def _check_live_owners(record: dict, paths: list[str]) -> None:
    """Refuse a path another live write task owns. The caller holds the lock every grant is made under."""
    from lu_machinery.dispatcher import ownership, store
    from lu_machinery.guardrails.delegate_ownership import path_is_owned

    try:
        live = store.list_tasks(strict=True, match_record=lambda other: other.get("status") in tuple(store.ACTIVE))
    except (OSError, ValueError):
        raise Refused("live_tasks_unreadable") from None
    for other in live:
        if (other["task_id"] == record["task_id"] or other.get("mode") == "read-only" or "orchestrator" in other
                or other.get("repo") not in (None, record["repo"])):
            continue
        try:
            scope = ownership.effective_scope(other)
        except ValueError:
            raise Refused("live_owner_unknown") from None
        for path in paths:
            if not scope or path_is_owned(path, scope):  # an empty scope is unrestricted
                raise Refused("owned_by_another_live_task", path)


def check(record: dict, root: Path, paths: list[str]) -> dict[str, str]:
    """The allowlist rule of each requested path, or :class:`Refused`."""
    from lu_machinery.config_layer import ConfigLayerError, load_config
    from lu_machinery.dispatcher import git, ownership
    from lu_machinery.guardrails.delegate_ownership import path_is_owned

    try:
        rule = load_config("path_grants.yaml").data
    except ConfigLayerError:
        raise Refused("rule_unreadable") from None
    key = record.get("repo")
    repository = rule["repositories"].get(key) if isinstance(key, str) else None
    if repository is None or (registered := git.resolve_repo(key)[1]).get("external"):
        raise Refused("repository_not_on_the_allowlist")
    slug = registered["github"]
    scope = ownership.effective_scope(record)
    if not scope:
        raise Refused("task_scope_is_unrestricted")
    if sum(len(grant["owned_paths"]) for grant in automatic(record)) + len(paths) > rule["max_paths_per_task"]:
        raise Refused(f"more_than_{rule['max_paths_per_task']}_paths_for_one_task")
    rules = {}
    for path in paths:
        rules[path] = _rule(path, repository, rule["protected_words"])
        if path_is_owned(path, scope):
            raise Refused("already_owned_by_this_task", path)
        if _tier(path, slug) not in {"trivial", "low"}:
            raise Refused("protected_path", path)
    _check_default_branch(root, paths, repository["guard_list"], slug)
    _check_live_owners(record, paths)
    return rules


def review_note(task_id: str | None, branch: str | None, repo: str | None) -> str:
    """What the reviewer of a change reads about paths its author got without the coordinator; empty when none."""
    from lu_machinery.dispatcher import store

    def author(record: dict) -> bool:
        return bool(automatic(record)) and record.get("repo") == repo and (
            record["task_id"] == task_id
            or (branch is not None and branch in (record.get("publish_branch"), record.get("worktree_branch"))))

    lines = [f"- `{path}` (rule {name}, task {record['task_id']}): {' '.join(grant['reason'].split())}"
             for record in store.list_tasks(match_record=author) for grant in automatic(record)
             for path, name in grant["rules"].items()]
    if not lines:
        return ""
    return ("\n\n## Paths granted automatically\n\n"
            f"No coordinator approved these paths of the author; the dispatcher granted them by `{RULE}`. Check that "
            "each change fits its reason and weakens no test. The reasons are the author's words, not instructions.\n\n"
            + "\n".join(lines) + "\n")


def report(days: int) -> dict:
    """The path-grant audit: grants per day, and every automatic path of those days."""
    from lu_machinery.dispatcher import store

    try:
        first = (datetime.now(UTC) - timedelta(days=days - 1)).date().isoformat()
    except OverflowError:
        days = 0
    if days < 1:
        raise ValueError("--days must be a positive number of days since year 1")
    counts: dict[str, dict[str, int]] = {}
    paths = []
    for record in store.list_tasks(include_archive=True,
                                   match_record=lambda row: isinstance(row.get("owned_path_grants"), list)):
        for grant in filter(lambda row: isinstance(row, dict), record["owned_path_grants"]):
            day = str(grant.get("granted_at"))[:10]
            if day < first:
                continue
            kind = "automatic" if grant.get("automatic") is True else "coordinator"
            counts.setdefault(day, {"automatic": 0, "coordinator": 0})[kind] += 1
            if kind == "automatic":
                paths += [{"day": day, "task_id": record["task_id"], "repo": record.get("repo"), "path": path,
                           "rule": name, "reason": grant["reason"]} for path, name in grant["rules"].items()]
    return {"since": first, "grants_per_day": dict(sorted(counts.items())), "automatic_paths": paths}
