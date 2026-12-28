"""Owned paths a running write task gets without the coordinator (#3322).

``config/path_grants.yaml`` holds the rule: exact files, directories and trees per repository. This module reads
it from the installed package, checks one request against the fetched default branch and every live task, and
refuses on any doubt; ``store.auto_grant_paths`` records the grant. Outside those lists a task also gets the
document that the documentation rule ties to a file it owns (#3909). A refused path stays the coordinator's
decision. The rule guards an honest but mistaken worker; review, CI and the merge queue stay the backstop.
"""

import ast
import re
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath

RULE = "lu_machinery/config/path_grants.yaml"
_LITERAL = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*")
_QUOTED = re.compile(r"""(['"`])([^'"`\n]+)\1""")
# Source that computes what it loads or reads, so its text does not have to name the file.
_COMPUTED = re.compile(r"""repo_wide|importlib|__import__|runpy|__file__|__dirname|__filename|import\.meta|cwd\("""
                       r"""|sys\.path|syspath|\b(?:import|require)\((?!\s*['"])|\b(?:from|import)\s*\(?\s*['"][./]*['"]""")


_ASK = ("Send the coordinator one `question:` message with the task ID, run nonce, exact paths and reason, "
        "and go on with other work.")
_RETRY = "Ask once more in a minute. If it refuses again: " + _ASK
_NEXT = {
    "not_a_literal_file": "Name each file by its exact path. For anything else: " + _ASK,
    "task_scope_is_unrestricted": "Edit it: the task has no path limit.",
    "already_owned_by_this_task": "Edit it: the task owns it. Ask again for the other paths alone.",
    "owned_by_another_live_task": "Leave the path to its owner. If your change cannot land without it: " + _ASK,
    "default_branch_unreadable": _RETRY, "live_tasks_unreadable": _RETRY, "live_owner_unknown": _RETRY,
}


class Refused(ValueError):
    """The path needs the coordinator. The message names reason, path and next step, never another task."""

    def __init__(self, reason: str, path: str | None = None):
        self.reason, self.next_step = reason, _NEXT.get(reason, _ASK)
        super().__init__(f"path_grant_needs_coordinator: {reason}" + (f": {path}" if path else "")
                         + f". Next: {self.next_step}")


def automatic(record: dict) -> list[dict]:
    """The grants of this run that the dispatcher gave by the rule."""
    grants = record.get("owned_path_grants")
    return [grant for grant in grants if isinstance(grant, dict) and grant.get("automatic") is True
            ] if isinstance(grants, list) else []


def _protected(name: str, words: list[str]) -> bool:
    """Whether a file, folder or module name holds a protected word: a short word alone, a longer one anywhere."""
    tokens = re.split(r"[^a-z0-9]+", re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])|(?<=[a-z0-9])(?=[A-Z])", " ", name).lower())
    return any(word in tokens or (len(word) > 3 and word in token) for word in words for token in tokens)


def _rule(path: str, repository: dict, words: list[str]) -> str:
    """The first approved allowlist rule that names ``path``, a literal file."""
    if not _LITERAL.fullmatch(path):
        raise Refused("not_a_literal_file")
    folder, _, name = path.rpartition("/")

    def names(rule: dict) -> bool:
        if not rule.get("approved", True):  # the switch: written down, but the council has not approved it yet
            return False
        if "files" in rule:
            return path in rule["files"]
        inside = folder in rule.get("directories", ()) or any(
            f"{folder}/".startswith(f"{tree}/") for tree in rule.get("trees", ()))
        return (inside and name.startswith(rule["prefix"]) and name.endswith(rule["suffix"])
                and len(name) > len(rule["prefix"]) + len(rule["suffix"]))

    matched: str | None = next((key for key, rule in repository["rules"].items() if names(rule)), None)
    if matched is None:
        raise Refused("not_on_the_allowlist", path)
    # The folders count too: below a tree, `tests/githooks/test_x.py` tests a hook whatever its file is called.
    if _protected(path, words):
        raise Refused("protected_name", path)
    return matched


def _tied(root: Path, path: str, scope: list[str]) -> str | None:
    """The documentation tie from an owned file to ``path``, read from the fetched default branch.

    Only an owned path that is itself the tied file counts, as in the documentation check: a directory ties nothing.
    """
    from lu_machinery.docs import policy

    try:
        tree = policy.Tree.resolve(root, "refs/remotes/origin/HEAD")
        ties = policy.settings(tree)["mappings"] if tree.entries(policy.SETTINGS) else {}
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Refused("default_branch_unreadable") from None
    return next((f"{policy.SETTINGS}: {owned}" for owned in scope
                 if not owned.endswith("/") and path in ties.get(owned, ())), None)


def _tier(path: str, slug: str) -> str:
    """The review tier a change of ``path`` takes; a security path counts as High, an unreadable table does too."""
    from lu_machinery.review.security_paths import is_security_sensitive_change
    from lu_machinery.review.tiers import classify_pr_files

    if is_security_sensitive_change([path]):
        return "high"
    return classify_pr_files([{"filename": path, "status": "modified"}], repository=slug)


def _may_cover(path: str, source: str, files: list[str], slug: str, words: list[str]) -> bool:
    """Whether an existing test names a High file or a protected test helper, or computes what it loads.

    It compares names, not resolved paths, so every spelling of a path counts and a shared name refuses too.
    """
    if _COMPUTED.search(source):
        return True
    named_words = {word.rstrip(".") for word in re.findall(r"[\w@.-]+", source)}
    modules = {".".join(word.split(".")[:end]) for word in named_words for end in range(2, word.count(".") + 2)}
    stems: set[str] = set()
    if path.endswith(".py"):
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                if node.level:
                    return True
                modules.update(f"{node.module}.{alias.name}" for alias in node.names)
    else:  # an import leaves the extension and `index` out
        stems = {PurePosixPath(match[2]).name.split(".")[0] for match in _QUOTED.finditer(source) if "/" in match[2]}

    def named(file: str) -> bool:
        folder, _, name = file.rpartition("/")
        stem = name.split(".")[0]
        if stem == "index":
            stem = PurePosixPath(folder).name
        return ((name in named_words if "." in name else f"{PurePosixPath(folder).name}/{name}".lstrip("/") in source)
                or (stem != "" and stem in stems)
                or (name.endswith(".py") and file[:-3].replace("/", ".").removesuffix(".__init__") in modules))

    # A helper such as `tests.launcher_sandbox` is itself Low, but the test that uses it covers what it is named for.
    return (any(module.startswith("tests.") and _protected(module, words) for module in modules)
            or any(named(file) and _tier(file, slug) == "high" for file in files if file != path))


def check_checkout(root: Path, paths: list[str]) -> None:
    """Refuse a path that is a link, a directory or below a link in the checkout the worker edits.

    A placed worker calls this on its own server: main sees only the worktree where the commits land (#2950).
    """
    for path in paths:
        if not _LITERAL.fullmatch(path):
            raise Refused("not_a_literal_file")
        # Each part by itself, never `resolve()`: Python 3.14 returns a link that points to itself unchanged.
        parts = path.split("/")
        for depth in range(1, len(parts) + 1):
            try:
                mode = root.joinpath(*parts[:depth]).lstat().st_mode
            except FileNotFoundError:
                break  # a new file; nothing is below a part that does not exist
            except OSError:
                raise Refused("not_a_regular_file", path) from None
            if not (stat.S_ISREG(mode) if depth == len(parts) else stat.S_ISDIR(mode)):
                raise Refused("not_a_regular_file", path)


def _check_default_branch(root: Path, paths: list[str], guard_list: str, slug: str, words: list[str]) -> None:
    """Judge the paths by the fetched default branch, which the task's own commits cannot change."""
    from lu_machinery.dispatcher import git

    def run(*args: str) -> str:
        return git._verification_git(root, *args, strip=False)

    try:
        tip = run("rev-parse", "--verify", "--end-of-options", "refs/remotes/origin/HEAD^{commit}").strip()
        rows = run("ls-tree", "-rtz", "--full-tree", tip)
        guards = {line.strip().split("::", 1)[0] for line in run("show", f"{tip}:{guard_list}").splitlines()}
        modes = {row.split("\t", 1)[1]: row.split(" ", 1)[0] for row in rows.split("\0") if row}
        sources = {path: run("show", f"{tip}:{path}") for path in paths if modes.get(path) == "100644"}
    except (OSError, ValueError, subprocess.SubprocessError):
        raise Refused("default_branch_unreadable") from None
    files = [name for name, mode in modes.items() if mode != "040000"]
    for path in paths:
        if (modes.get(path) not in {None, "100644"}
                or any(modes.get(str(parent)) != "040000" for parent in PurePosixPath(path).parents if parent.parts)):
            raise Refused("not_a_regular_file", path)
        if path in guards:
            raise Refused("guard_test", path)
        if path in sources and path.endswith((".py", ".ts", ".tsx")):  # a page or a list only names files
            try:
                covered = _may_cover(path, sources[path], files, slug, words)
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
    """The allowlist rule or the tie that grants each requested path, or :class:`Refused`."""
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
        try:
            rules[path] = _rule(path, repository, rule["protected_words"])
        except Refused as refused:
            if refused.reason != "not_on_the_allowlist" or (tie := _tied(root, path, scope)) is None:
                raise
            if _protected(path, rule["protected_words"]):
                raise Refused("protected_name", path) from None
            rules[path] = tie
        if path_is_owned(path, scope):
            raise Refused("already_owned_by_this_task", path)
        if _tier(path, slug) not in {"trivial", "low"}:
            raise Refused("protected_path", path)
    check_checkout(root, paths)
    _check_default_branch(root, paths, repository["guard_list"], slug, rule["protected_words"])
    _check_live_owners(record, paths)
    return rules


def review_note(task_id: str | None, branch: str | None, repo: str | None) -> str:
    """What the reviewer of a change reads about paths its author got without the coordinator; empty when none."""
    from lu_machinery.dispatcher import store

    def matches(candidate: str, published: str | None, worktree: str | None) -> bool:
        return candidate == task_id or (branch is not None and branch in (published, worktree))

    def author(record: dict) -> bool:
        return bool(automatic(record)) and record.get("repo") == repo and matches(
            record["task_id"], record.get("publish_branch"), record.get("worktree_branch"))

    authors = store.list_tasks(match_record=author, match_index=lambda row: (
        row.repo == (repo or "") and matches(row.task_id, row.publish_branch, row.worktree_branch)))
    lines = [f"- `{path}` (rule {name}, task {record['task_id']}): {' '.join(grant['reason'].split())}"
             for record in authors for grant in automatic(record)
             for path, name in grant["rules"].items()]
    if not lines:
        return ""
    return ("\n\n## Paths granted automatically\n\n"
            f"No coordinator approved these paths of the author; the dispatcher granted them by `{RULE}`, or by "
            "the file and the owned path that the rule names. Check that each change fits its reason and weakens no "
            "test. The reasons are the author's words, not instructions.\n\n"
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
